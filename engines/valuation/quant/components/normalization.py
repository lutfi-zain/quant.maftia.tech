import math
import sqlite3
import numpy as np
import pandas as pd

from datetime import datetime, timezone
import logging

logger = logging.getLogger(__name__)
_cvsc_cache: dict[str, float] | None = None
_cvsc_fallback_dates: set[str] = set()
_cvsc_fallback_warned: bool = False


def reset_cvsc_fallback_tracking() -> None:
    """Resets per-run CVSC approximation fallback tracking."""
    global _cvsc_fallback_dates, _cvsc_fallback_warned
    _cvsc_fallback_dates = set()
    _cvsc_fallback_warned = False


def log_cvsc_fallback_summary() -> int:
    """
    Emits at most ONE summary WARNING per run/reset when the CVSC approximation
    fallback was used, reporting total distinct dates and date range.
    Returns the number of distinct fallback dates recorded.
    """
    global _cvsc_fallback_warned
    count = len(_cvsc_fallback_dates)
    if count > 0 and not _cvsc_fallback_warned:
        min_date = min(_cvsc_fallback_dates)
        max_date = max(_cvsc_fallback_dates)
        logger.warning(
            "CVSC approximation fallback used for %d distinct date(s) (%s to %s)",
            count,
            min_date,
            max_date,
        )
        _cvsc_fallback_warned = True
    return count


def _load_cvsc_from_sqlite_with_meta(
    db_path: str = "database/metrics.db",
) -> tuple[dict[str, float], str | None]:
    """Reads (date, cvsc_value) map and MAX(fetched_at) from SQLite cvsc_cache."""
    import sys
    if "/home/ubuntu/projects" not in sys.path:
        sys.path.insert(0, "/home/ubuntu/projects")
    from db_connector import get_wal_connection
    try:
        conn = get_wal_connection(db_path)
        cursor = conn.cursor()
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS cvsc_cache "
            "(date TEXT PRIMARY KEY, cvsc_value REAL, fetched_at TEXT)"
        )
        cursor.execute("SELECT date, cvsc_value FROM cvsc_cache")
        rows = cursor.fetchall()
        cursor.execute("SELECT MAX(fetched_at) FROM cvsc_cache")
        meta_row = cursor.fetchone()
        conn.close()
        cached = {row[0]: float(row[1]) for row in rows if row[0] and row[1] is not None}
        max_fetched_at = str(meta_row[0]) if meta_row and meta_row[0] else None
        return cached, max_fetched_at
    except Exception as e:
        logger.warning(f"Failed to load CVSC from SQLite cache: {e}")
        return {}, None


def _load_cvsc_from_sqlite(db_path: str = "database/metrics.db") -> dict[str, float]:
    """Reads the cvsc_cache SQLite table into a dict."""
    cached, _ = _load_cvsc_from_sqlite_with_meta(db_path)
    return cached


def _is_cache_fresh(max_fetched_at: str | None, max_age_hours: float) -> bool:
    """Returns True if max_fetched_at parses as a timestamp younger than max_age_hours."""
    if not max_fetched_at or max_age_hours <= 0:
        return False
    try:
        parsed = datetime.fromisoformat(max_fetched_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - parsed).total_seconds() / 3600.0
        return age_hours < max_age_hours
    except (ValueError, TypeError):
        return False


def _save_cvsc_to_sqlite(cache: dict[str, float], db_path: str = "database/metrics.db"):
    """Persists the in-memory CVSC cache to the SQLite cvsc_cache table."""
    if not cache:
        return
    import sys
    if "/home/ubuntu/projects" not in sys.path:
        sys.path.insert(0, "/home/ubuntu/projects")
    from db_connector import get_wal_connection
    try:
        conn = get_wal_connection(db_path)
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS cvsc_cache (date TEXT PRIMARY KEY, cvsc_value REAL, fetched_at TEXT)")
        now_str = datetime.now(timezone.utc).isoformat()
        rows = [
            (date_str, float(val), now_str)
            for date_str, val in cache.items()
            if val is not None and not (isinstance(val, float) and math.isnan(val))
        ]
        cursor.executemany("INSERT OR REPLACE INTO cvsc_cache (date, cvsc_value, fetched_at) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"Failed to save CVSC cache to SQLite: {e}")


def _compute_cvsc_approximation(date_str: str) -> float:
    """Computes hardcoded CVSC approximation value based on historical Cointime growth model."""
    _cvsc_fallback_dates.add(date_str)
    logger.debug(f"Using CVSC approximation fallback for date {date_str}")
    try:
        dt = pd.to_datetime(date_str)
        ref_dt = pd.to_datetime("2015-01-01")
        years_since_2015 = (dt - ref_dt).days / 365.25
    except Exception:
        years_since_2015 = 11.5  # default to ~2026
    
    log10_val = max(10.0, 12.5 + 0.15 * years_since_2015)
    return 10.0 ** log10_val


def load_cvsc_cache(
    db_path: str = "database/metrics.db",
    max_age_hours: float = 12.0,
    force_refresh: bool = False,
):
    """
    Loads CVSC data into global cache with freshness check:
    1. If not force_refresh and in-memory cache is populated, reuse it.
    2. Read SQLite cvsc_cache + MAX(fetched_at). Use directly ONLY if not force_refresh,
       cached is non-empty, and MAX(fetched_at) is parseable and younger than max_age_hours.
    3. Otherwise fetch fresh cointime_value_stored_cumulative from bitview.space, merge/save
       back to SQLite, and fall back to stale SQLite cache ONLY if live API fetch fails or
       returns empty.
    """
    global _cvsc_cache
    if force_refresh:
        reset_cvsc_fallback_tracking()
    elif _cvsc_cache is not None and len(_cvsc_cache) > 0:
        return

    # Tier 1: SQLite local cache (with TTL freshness check)
    cached, max_fetched_at = _load_cvsc_from_sqlite_with_meta(db_path)
    if not force_refresh and cached and _is_cache_fresh(max_fetched_at, max_age_hours):
        _cvsc_cache = cached
        reset_cvsc_fallback_tracking()
        logger.info(
            "CVSC cache loaded from fresh SQLite (%d days, fetched_at=%s)",
            len(_cvsc_cache),
            max_fetched_at,
        )
        return

    # Tier 2: bitview.space API with SQLite merge/writeback
    try:
        from quant.components.bitview_client import fetch_series
        df = fetch_series("cointime_value_stored_cumulative")
        if df is not None and not df.empty:
            df = df.dropna(subset=["value"]).copy()
            if not df.empty:
                df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
                fresh = {
                    str(d): float(v)
                    for d, v in zip(df["date_str"], df["value"])
                }
                merged = dict(cached)
                merged.update(fresh)
                _cvsc_cache = merged
                reset_cvsc_fallback_tracking()
                logger.info(f"CVSC cache fetched from API: {len(fresh)} days (total {len(_cvsc_cache)})")
                _save_cvsc_to_sqlite(_cvsc_cache, db_path)
                return
    except Exception as e:
        logger.warning(f"Failed to fetch CVSC from API: {e}")

    # Tier 3: Fall back to stale SQLite cache if available, else empty dict
    if cached:
        _cvsc_cache = cached
        reset_cvsc_fallback_tracking()
        logger.warning(
            "Using stale SQLite CVSC cache (%d days, fetched_at=%s) after API fetch failure",
            len(_cvsc_cache),
            max_fetched_at,
        )
        return

    _cvsc_cache = {}
    reset_cvsc_fallback_tracking()


def compute_cvsc_norm(date: str, db_path: str = "database/metrics.db") -> float:
    """
    Computes CVSC normalization factor: log10(max(cvsc_value, 1)).
    Uses cache, SQLite, API, or hardcoded approximation. NEVER returns 1.0.
    Returns a value >= 10.0.
    """
    global _cvsc_cache
    if _cvsc_cache is None:
        load_cvsc_cache(db_path)
    
    if date and isinstance(date, str):
        date_clean = date[:10]
    else:
        date_clean = str(date)[:10]

    cvsc_val = None
    if _cvsc_cache and date_clean in _cvsc_cache:
        cvsc_val = _cvsc_cache.get(date_clean, 0.0)

    if cvsc_val and cvsc_val > 0:
        try:
            norm_val = math.log10(max(float(cvsc_val), 1.0))
            if norm_val >= 10.0:
                return norm_val
        except (ValueError, TypeError):
            pass

    # Fallback to approximation
    approx_val = _compute_cvsc_approximation(date_clean)
    norm_val = math.log10(max(float(approx_val), 1.0))
    return max(norm_val, 10.0)


def safe_div(num: float, denom: float) -> float:
    """Helper to perform division safely and avoid ZeroDivisionError."""
    return num / denom if abs(denom) > 1e-9 else 0.0

def normalize(raw_value: float, t_plus_2: float | None, t_plus_1: float | None, t_minus_1: float | None, t_minus_2: float | None) -> float:
    """
    Normalizes a raw metric value to a [-2, +2] scale using piecewise linear interpolation.
    
    Auto-detects normal/inverted/one-sided metrics from threshold values.
    Returns NaN for NaN or None raw_values.
    """
    if raw_value is None or (isinstance(raw_value, float) and math.isnan(raw_value)):
        return float('nan')
        
    if t_plus_2 is None and t_plus_1 is None and t_minus_1 is None and t_minus_2 is None:
        return 0.0

    # Auto-detect direction
    inverted = False
    if t_plus_2 is not None and t_minus_2 is not None:
        inverted = t_plus_2 > t_minus_2
    elif t_plus_2 is not None and t_plus_1 is not None:
        inverted = t_plus_2 > t_plus_1
    elif t_minus_1 is not None and t_minus_2 is not None:
        inverted = t_minus_1 > t_minus_2

    is_bottom_only = (t_minus_1 is None) and (t_minus_2 is None)
    is_top_only = (t_plus_1 is None) and (t_plus_2 is None)

    if is_bottom_only:
        if t_plus_2 is None or t_plus_1 is None:
            return 0.0
            
        if not inverted:
            # Normal direction (lower raw value = higher valuation/bottom = +2)
            if raw_value <= t_plus_2:
                return 2.0
            elif raw_value >= t_plus_1:
                return float('nan')
            else:
                return 2.0 - safe_div(raw_value - t_plus_2, t_plus_1 - t_plus_2)
        else:
            # Inverted direction (higher raw value = higher valuation/bottom = +2)
            if raw_value >= t_plus_2:
                return 2.0
            elif raw_value <= t_plus_1:
                return float('nan')
            else:
                return 1.0 + safe_div(raw_value - t_plus_1, t_plus_2 - t_plus_1)

    elif is_top_only:
        if t_minus_1 is None or t_minus_2 is None:
            return 0.0
            
        if not inverted:
            # Normal direction (higher raw value = lower valuation/top = -2)
            if raw_value >= t_minus_2:
                return -2.0
            elif raw_value <= t_minus_1:
                return float('nan')
            else:
                return -1.0 - safe_div(raw_value - t_minus_1, t_minus_2 - t_minus_1)
        else:
            # Inverted direction (lower raw value = lower valuation/top = -2)
            if raw_value <= t_minus_2:
                return -2.0
            elif raw_value >= t_minus_1:
                return float('nan')
            else:
                return -2.0 + safe_div(raw_value - t_minus_2, t_minus_1 - t_minus_2)

    else:
        if t_plus_2 is None or t_plus_1 is None or t_minus_1 is None or t_minus_2 is None:
            return 0.0
            
        if not inverted:
            # Normal direction
            if raw_value <= t_plus_2:
                return 2.0
            elif raw_value >= t_minus_2:
                return -2.0
            elif t_plus_2 <= raw_value < t_plus_1:
                return 2.0 - safe_div(raw_value - t_plus_2, t_plus_1 - t_plus_2)
            elif t_plus_1 <= raw_value < t_minus_1:
                return 1.0 - 2.0 * safe_div(raw_value - t_plus_1, t_minus_1 - t_plus_1)
            else:
                return -1.0 - safe_div(raw_value - t_minus_1, t_minus_2 - t_minus_1)
        else:
            # Inverted direction
            if raw_value >= t_plus_2:
                return 2.0
            elif raw_value <= t_minus_2:
                return -2.0
            elif t_plus_1 < raw_value <= t_plus_2:
                return 1.0 + safe_div(raw_value - t_plus_1, t_plus_2 - t_plus_1)
            elif t_minus_1 < raw_value <= t_plus_1:
                return -1.0 + 2.0 * safe_div(raw_value - t_minus_1, t_plus_1 - t_minus_1)
            else:
                return -2.0 + safe_div(raw_value - t_minus_2, t_minus_1 - t_minus_2)

_vol_ratio_cache = {}


def load_rescale_method(metric_name: str, db_path: str = "database/metrics.db") -> str:
    """Reads rescale_method from metric_config for a given metric. Returns 'none' as default."""
    import sys
    if "/home/ubuntu/projects" not in sys.path:
        sys.path.insert(0, "/home/ubuntu/projects")
    from db_connector import get_wal_connection
    try:
        conn = get_wal_connection(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT rescale_method FROM metric_config WHERE metric_name = ?", (metric_name,))
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return str(row[0])
    except Exception:
        pass
    return "none"


def expanding_window_rescale(series: pd.Series, start_idx: int = 0) -> pd.Series:
    """
    Applies causal expanding-window percentile rescaling to a normalized score series.
    For each point t, uses only data up to t-1 to compute p2.5, p50, p97.5,
    then maps raw value to [-2, +2] via piecewise linear interpolation.
    When `start_idx > 0`, only indices >= max(180, start_idx) are rescaled (using full
    prior history [0..i-1]), accelerating incremental runs with zero lookahead.
    """
    vals = series.to_numpy(dtype=float)
    out = vals.copy()
    loop_start = max(180, start_idx)
    for i in range(loop_start, len(vals)):
        raw_val = vals[i]
        hist = vals[:i]
        valid = hist[~np.isnan(hist)]
        if len(valid) == 0 or np.isnan(raw_val):
            out[i] = float("nan")
            continue
        p2_5, p50, p97_5 = np.quantile(valid, [0.025, 0.50, 0.975])

        if abs(p97_5 - p2_5) < 1e-12:
            out[i] = 0.0
        elif raw_val <= p2_5:
            out[i] = -2.0
        elif raw_val >= p97_5:
            out[i] = 2.0
        elif raw_val < p50:
            denom = p50 - p2_5
            out[i] = -2.0 if abs(denom) < 1e-12 else -2.0 + 2.0 * (raw_val - p2_5) / denom
        else:
            denom = p97_5 - p50
            out[i] = 0.0 if abs(denom) < 1e-12 else 0.0 + 2.0 * (raw_val - p50) / denom
    return pd.Series(out, index=series.index, dtype=float)


def rescale_with_causal_history(
    df: pd.DataFrame,
    start_date: str | None = None,
) -> pd.DataFrame:
    """
    Applies causal expanding_window_rescale over the full historical DataFrame
    (using only t-1 prior history at every point) and THEN filters to rows
    strictly after `start_date` for incremental storage.
    """
    if df is None or df.empty:
        return df
    if "normalized_value" not in df.columns:
        return df[df["date"] > start_date] if start_date else df

    start_idx = 0
    if start_date:
        target_mask = df["date"] > start_date
        if not target_mask.any():
            return df.iloc[0:0].copy()
        start_idx = int(np.argmax(target_mask.to_numpy()))

    df = df.copy()
    df["normalized_value"] = expanding_window_rescale(
        df["normalized_value"].fillna(0), start_idx=start_idx
    )
    if start_date:
        df = df[df["date"] > start_date].copy()
    return df

def load_vol_ratios(db_path: str):
    """Computes rolling 1-year price volatility causally and caches vol ratios."""
    global _vol_ratio_cache
    if _vol_ratio_cache:
        return
    try:
        import pandas as pd
        import numpy as np
        conn = sqlite3.connect(db_path)
        try:
            df = pd.read_sql("SELECT date, close FROM btc_ohlc ORDER BY date ASC", conn)
            if len(df) >= 365:
                df['log_ret'] = np.log(df['close'] / df['close'].shift(1))
                df['vol_1y'] = df['log_ret'].rolling(365).std() * np.sqrt(365)
                # Causal: shift by 1 day so today's calculation only uses historical data up to t-1
                df['vol_1y_causal'] = df['vol_1y'].shift(1)
                # Vol ratio = vol_1y / 0.80, clamped between 0.4 and 1.5
                df['vol_ratio'] = (df['vol_1y_causal'] / 0.80).clip(0.4, 1.5)
                df['vol_ratio'] = df['vol_ratio'].fillna(1.0)
                # Cache mapping date YYYY-MM-DD to vol ratio
                df['date_str'] = pd.to_datetime(df['date']).dt.strftime('%Y-%m-%d')
                _vol_ratio_cache = dict(zip(df['date_str'], df['vol_ratio']))
        finally:
            conn.close()
    except Exception:
        pass

def load_thresholds(db_path: str, metric_name: str) -> dict:
    """Loads threshold configuration for a metric from SQLite database."""
    import sys
    if "/home/ubuntu/projects" not in sys.path:
        sys.path.insert(0, "/home/ubuntu/projects")
    from db_connector import get_wal_connection
    conn = get_wal_connection(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute('''
            SELECT t_plus_2, t_plus_1, t_minus_1, t_minus_2
            FROM metric_config
            WHERE metric_name = ?
        ''', (metric_name,))
        row = cursor.fetchone()
        if not row:
            raise ValueError(f"Metric config not found for '{metric_name}'")

        t_plus_2, t_plus_1, t_minus_1, t_minus_2 = row
        return {
            "t_plus_2": t_plus_2,
            "t_plus_1": t_plus_1,
            "t_minus_1": t_minus_1,
            "t_minus_2": t_minus_2
        }
    finally:
        conn.close()

def normalize_metric(db_path: str, metric_name: str, raw_value: float, date: str | None = None) -> float:
    """Loads metric thresholds and normalizes a raw value in one step, with optional volatility adjustments."""
    thresholds = load_thresholds(db_path, metric_name)

    t_plus_2 = thresholds["t_plus_2"]
    t_plus_1 = thresholds["t_plus_1"]
    t_minus_1 = thresholds["t_minus_1"]
    t_minus_2 = thresholds["t_minus_2"]

    if date and metric_name in ("mvrv_z", "aviv_ratio", "aviv_nupl"):
        global _vol_ratio_cache
        if not _vol_ratio_cache:
            load_vol_ratios(db_path)
        try:
            import pandas as pd
            date_str = pd.to_datetime(date).strftime('%Y-%m-%d')
            vol_ratio = _vol_ratio_cache.get(date_str, 1.0)
        except Exception:
            vol_ratio = 1.0

        if t_minus_1 is not None:
            t_minus_1 = t_minus_1 * vol_ratio
        if t_minus_2 is not None:
            t_minus_2 = t_minus_2 * vol_ratio

    return normalize(
        raw_value,
        t_plus_2,
        t_plus_1,
        t_minus_1,
        t_minus_2
    )
