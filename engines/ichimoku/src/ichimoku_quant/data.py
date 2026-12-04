import datetime
import logging
import math
import os
import sys
import time
from typing import Any, List, Optional

import pandas as pd
import requests

logger = logging.getLogger(__name__)

BITVIEW_PRICE_OHLC_URL = "https://bitview.space/api/series/price_ohlc/day1/data"
BITVIEW_ANCHOR_DATE = datetime.date(2009, 1, 1)
BITVIEW_MAX_ATTEMPTS = 3
BITVIEW_BACKOFF_SECONDS = 1.0
BITVIEW_TIMEOUT = (10, 30)  # (connect, read) seconds

MASTER_OHLCV_DB_ENV = "MAFTIA_QUANT_DB"
BITVIEW_FIRST_BAR = "2010-08-16"
MASTER_OHLCV_FIRST_BAR = "2014-03-10"


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _default_master_db_path() -> str:
    """Resolves data/maftia_quant.db at the repository root (env override: MAFTIA_QUANT_DB)."""
    override = os.environ.get(MASTER_OHLCV_DB_ENV)
    if override:
        return override
    return os.path.join(_repo_root(), "data", "maftia_quant.db")


def _to_finite_float(value: Any) -> Optional[float]:
    """Returns a finite float, or None if value is None / non-numeric / NaN / inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


def parse_bitview_price_ohlc(data: Any, start_date: str = '2009-01-01') -> pd.DataFrame:
    """
    Parses a bitview.space price_ohlc/day1 payload (list of [open, high, low, close] in USD floats).

    - Row i is dated 2009-01-01 (UTC) + i days.
    - Rows that are None, malformed, contain None/NaN entries, or have zero close
      (genesis period with no market price) are skipped.
    - Only strictly positive OHLC rows dated on or before today (UTC) are kept.
    """
    if not data or not isinstance(data, list):
        raise ValueError("bitview.space returned empty or invalid response for price_ohlc/day1.")

    today_utc = datetime.datetime.now(datetime.timezone.utc).date()
    rows = []
    for i, row in enumerate(data):
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            continue
        o, h, l, c = (_to_finite_float(v) for v in row)
        if o is None or h is None or l is None or c is None:
            continue
        if c == 0:
            continue
        current_date = BITVIEW_ANCHOR_DATE + datetime.timedelta(days=i)
        if current_date > today_utc:
            continue  # CausalFilter: never emit future-dated bars
        rows.append({
            'time': pd.Timestamp(current_date, tz='UTC'),
            'Open': o,
            'High': h,
            'Low': l,
            'Close': c,
        })

    if not rows:
        raise ValueError("bitview.space price_ohlc/day1 returned no usable price rows.")

    df = pd.DataFrame(rows)
    df.set_index('time', inplace=True)

    start_ts = pd.Timestamp(start_date, tz='UTC')
    df = df[df.index >= start_ts]
    df = df[(df['Open'] > 0) & (df['High'] > 0) & (df['Low'] > 0) & (df['Close'] > 0)]

    if df.empty:
        raise ValueError("bitview.space price_ohlc/day1 returned no usable rows after filtering.")
    return df


def _request_bitview_json(url: str, max_attempts: int = BITVIEW_MAX_ATTEMPTS,
                          backoff: float = BITVIEW_BACKOFF_SECONDS, timeout=BITVIEW_TIMEOUT) -> List[Any]:
    """GET + JSON decode with bounded retries and exponential backoff."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            logger.warning("bitview.space fetch attempt %d/%d failed: %s", attempt, max_attempts, exc)
            if attempt < max_attempts:
                time.sleep(backoff * (2 ** (attempt - 1)))
    raise RuntimeError(f"bitview.space unreachable after {max_attempts} attempts: {last_exc}") from last_exc


def fetch_btc_ohlcv_from_master_ohlcv(start_date: str = '2009-01-01', db_path: Optional[str] = None) -> pd.DataFrame:
    """
    Loads daily BTC OHLC (USD) from the canonical master_ohlcv table in maftia_quant.db.

    Uses WAL connection + parameterized SQL. Rows dated after today (UTC) are excluded (CausalFilter).
    """
    root = _repo_root()
    if root not in sys.path:
        sys.path.insert(0, root)
    from db_connector import get_wal_connection

    path = db_path or _default_master_db_path()
    if not os.path.exists(path):
        raise FileNotFoundError(f"master_ohlcv fallback database not found: {path}")

    today_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    start_str = pd.Timestamp(start_date).strftime("%Y-%m-%d")
    conn = get_wal_connection(path)
    try:
        rows = conn.execute(
            "SELECT date, open, high, low, close FROM master_ohlcv "
            "WHERE date >= ? AND date <= ? AND open > 0 AND high > 0 AND low > 0 AND close > 0 "
            "ORDER BY date ASC",
            (start_str, today_str),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        raise ValueError(f"master_ohlcv in {path} returned no usable rows.")

    df = pd.DataFrame(rows, columns=['time', 'Open', 'High', 'Low', 'Close'])
    df['time'] = pd.to_datetime(df['time'], utc=True)
    df.set_index('time', inplace=True)
    return df.astype(float)


def fetch_btc_ohlcv_from_bitview(start_date: str = '2009-01-01',
                                 allow_master_fallback: bool = True,
                                 master_db_path: Optional[str] = None) -> pd.DataFrame:
    """
    Fetches daily BTC OHLCV data from bitview.space using the price_ohlc/day1 series.

    The series is already denominated in USD floats (NOT cents). Returns a DataFrame with
    columns Open, High, Low, Close indexed by UTC date. Zero-close rows (early Bitcoin genesis
    period with no market price) are skipped; data is anchored at 2009-01-01 + index offset.

    If bitview.space fails after retries, optionally falls back to local master_ohlcv
    (data/maftia_quant.db), whose coverage starts 2014-03-10 instead of 2010-08-16.
    """
    url = BITVIEW_PRICE_OHLC_URL
    print(f"Fetching BTC OHLCV data from bitview.space ({url})...")

    try:
        data = _request_bitview_json(url)
        return parse_bitview_price_ohlc(data, start_date=start_date)
    except (RuntimeError, ValueError) as exc:
        if not allow_master_fallback:
            raise
        msg = (
            f"bitview.space failed ({exc}); falling back to local master_ohlcv. "
            f"master_ohlcv coverage starts {MASTER_OHLCV_FIRST_BAR} vs bitview {BITVIEW_FIRST_BAR}: "
            f"pre-{MASTER_OHLCV_FIRST_BAR} history is MISSING, so IS metrics and walk-forward folds will shift."
        )
        logger.warning(msg)
        print(f"WARNING: {msg}", file=sys.stderr)
        try:
            return fetch_btc_ohlcv_from_master_ohlcv(start_date=start_date, db_path=master_db_path)
        except Exception as fb_exc:
            raise RuntimeError(
                f"bitview.space failed ({exc}) and master_ohlcv fallback failed ({fb_exc})."
            ) from fb_exc
