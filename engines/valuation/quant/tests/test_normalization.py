import pytest
import math
import sqlite3
import os
from quant.components.normalization import normalize, load_thresholds, normalize_metric

def test_normalization_normal_metric():
    # AVIV Ratio-Z thresholds: t_plus_2=-2, t_plus_1=-1, t_minus_1=1, t_minus_2=2
    # +2 region (extreme undervaluation)
    assert normalize(-2.5, -2, -1, 1, 2) == pytest.approx(2.0)
    # between +2SD and +1SD
    assert normalize(-1.5, -2, -1, 1, 2) == pytest.approx(1.5)
    # exact +1SD threshold
    assert normalize(-1.0, -2, -1, 1, 2) == pytest.approx(1.0)
    # neutral zone midpoint
    assert normalize(0.0, -2, -1, 1, 2) == pytest.approx(0.0)
    # between -1SD and -2SD
    assert normalize(1.5, -2, -1, 1, 2) == pytest.approx(-1.5)
    # extreme overvaluation
    assert normalize(3.0, -2, -1, 1, 2) == pytest.approx(-2.0)

def test_normalization_mvrv_z():
    # MVRV-Z thresholds: t_plus_2=0.15, t_plus_1=0.17, t_minus_1=4.6, t_minus_2=6.65
    # Note that 0.16 is the midpoint between 0.15 and 0.17
    assert normalize(0.16, 0.15, 0.17, 4.6, 6.65) == pytest.approx(1.5)
    # 5.625 is the midpoint between 4.6 and 6.65
    assert normalize(5.625, 0.15, 0.17, 4.6, 6.65) == pytest.approx(-1.5)

def test_normalization_inverted_metric():
    # Terminal Price Ratio thresholds (inverted): t_plus_2=1, t_plus_1=0.75, t_minus_1=0.25, t_minus_2=0.17
    # above +2SD threshold, clamped
    assert normalize(1.2, 1, 0.75, 0.25, 0.17) == pytest.approx(2.0)
    # midpoint between +2SD and +1SD
    assert normalize(0.875, 1, 0.75, 0.25, 0.17) == pytest.approx(1.5)
    # midpoint between -1SD and -2SD
    assert normalize(0.21, 1, 0.75, 0.25, 0.17) == pytest.approx(-1.5)
    # below -2SD threshold, clamped
    assert normalize(0.10, 1, 0.75, 0.25, 0.17) == pytest.approx(-2.0)

def test_normalization_one_sided_bottom_only():
    # CVDD Ratio: t_plus_2=1.3, t_plus_1=1.6, t_minus_1=None, t_minus_2=None
    # below +2SD
    assert normalize(1.1, 1.3, 1.6, None, None) == pytest.approx(2.0)
    # between +2SD and +1SD
    assert normalize(1.45, 1.3, 1.6, None, None) == pytest.approx(1.5)
    # outside bottom zone
    assert math.isnan(normalize(2.5, 1.3, 1.6, None, None))

def test_normalization_one_sided_top_only():
    # Unrealized Sell Risk: t_plus_2=None, t_plus_1=None, t_minus_1=1.8, t_minus_2=2.2
    # above -2SD
    assert normalize(2.5, None, None, 1.8, 2.2) == pytest.approx(-2.0)
    # between -1SD and -2SD
    assert normalize(2.0, None, None, 1.8, 2.2) == pytest.approx(-1.5)
    # outside top zone
    assert math.isnan(normalize(1.0, None, None, 1.8, 2.2))

def test_normalization_edge_cases():
    # NaN raw value
    assert math.isnan(normalize(float('nan'), -2, -1, 1, 2))
    # None raw value
    assert math.isnan(normalize(None, -2, -1, 1, 2))
    # All thresholds None
    assert normalize(5.0, None, None, None, None) == pytest.approx(0.0)

def test_db_threshold_loading(tmp_path):
    db_file = str(tmp_path / "test_config.db")
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE metric_config (
            metric_name TEXT PRIMARY KEY,
            t_minus_2 REAL,
            t_minus_1 REAL,
            t_zero REAL,
            t_plus_1 REAL,
            t_plus_2 REAL
        )
    ''')
    # Full metric
    cursor.execute('''
        INSERT INTO metric_config (metric_name, t_minus_2, t_minus_1, t_zero, t_plus_1, t_plus_2)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ("mvrv_z", 6.65, 4.6, None, 0.17, 0.15))
    # One-sided bottom-only metric
    cursor.execute('''
        INSERT INTO metric_config (metric_name, t_minus_2, t_minus_1, t_zero, t_plus_1, t_plus_2)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ("cvdd_ratio", None, None, None, 1.6, 1.3))
    conn.commit()
    conn.close()

    # Test load_thresholds for full metric
    mvrv_thresholds = load_thresholds(db_file, "mvrv_z")
    assert mvrv_thresholds == {
        "t_plus_2": 0.15,
        "t_plus_1": 0.17,
        "t_minus_1": 4.6,
        "t_minus_2": 6.65
    }

    # Test load_thresholds for bottom-only metric
    cvdd_thresholds = load_thresholds(db_file, "cvdd_ratio")
    assert cvdd_thresholds == {
        "t_plus_2": 1.3,
        "t_plus_1": 1.6,
        "t_minus_1": None,
        "t_minus_2": None
    }

    # Test nonexistent metric raises ValueError
    with pytest.raises(ValueError, match="Metric config not found for 'nonexistent_metric'"):
        load_thresholds(db_file, "nonexistent_metric")

    # Test normalize_metric end-to-end lookup and normalization
    # ahr999 (t_minus_2=5.47, t_minus_1=2.9, t_plus_1=0.7, t_plus_2=0.45)
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO metric_config (metric_name, t_minus_2, t_minus_1, t_zero, t_plus_1, t_plus_2)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ("ahr999", 5.47, 2.9, None, 0.7, 0.45))
    conn.commit()
    conn.close()

    val = normalize_metric(db_file, "ahr999", 0.575)
    assert val == pytest.approx(1.5)

def test_volatility_adjusted_normalization(tmp_path):
    # Set up temp db with metric config and btc price data
    db_file = str(tmp_path / "test_vol.db")
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE metric_config (
            metric_name TEXT PRIMARY KEY,
            t_minus_2 REAL,
            t_minus_1 REAL,
            t_zero REAL,
            t_plus_1 REAL,
            t_plus_2 REAL
        )
    ''')
    cursor.execute('''
        CREATE TABLE btc_ohlc (
            date TEXT PRIMARY KEY,
            open REAL,
            high REAL,
            low REAL,
            close REAL
        )
    ''')
    # Insert config
    cursor.execute('''
        INSERT INTO metric_config (metric_name, t_minus_2, t_minus_1, t_zero, t_plus_1, t_plus_2)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ("mvrv_z", 6.65, 4.6, None, 0.17, 0.15))

    # Insert 370 days of mock prices with high volatility to test scaling
    # Let's write prices that are constant then drop, or simply random, to get a non-zero std
    import numpy as np
    np.random.seed(42)
    prices = 100.0 * np.cumprod(1.0 + np.random.normal(0, 0.05, 380))
    import datetime
    start_date = datetime.date(2020, 1, 1)
    for i, p in enumerate(prices):
        d_str = (start_date + datetime.timedelta(days=i)).strftime('%Y-%m-%d')
        cursor.execute("INSERT INTO btc_ohlc (date, open, high, low, close) VALUES (?, ?, ?, ?, ?)", (d_str, p, p, p, p))
    conn.commit()
    conn.close()

    # Clear global cache
    import quant.components.normalization as norm_mod
    norm_mod._vol_ratio_cache = {}

    # Call normalize_metric with a date
    target_date = (start_date + datetime.timedelta(days=375)).strftime('%Y-%m-%d')

    # Test that loading vol ratios works
    norm_mod.load_vol_ratios(db_file)
    assert target_date in norm_mod._vol_ratio_cache
    vol_ratio = norm_mod._vol_ratio_cache[target_date]
    assert 0.4 <= vol_ratio <= 1.5

    # Run normalisation and verify the output is adjusted
    # Without vol adjustment:
    # mvrv_z = 2.5 on date target_date
    val_unadjusted = normalize(2.5, 0.15, 0.17, 4.6, 6.65)
    # With vol adjustment:
    val_adjusted = normalize_metric(db_file, "mvrv_z", 2.5, target_date)
    assert val_adjusted != val_unadjusted


def test_cvsc_cache_fallback(tmp_path):
    import quant.components.normalization as norm_mod
    import pandas as pd
    
    # Test (b): approximation formula returns values in [12.0, 15.0] range for dates 2015-2026
    for year in range(2015, 2027):
        date_str = f"{year}-06-15"
        approx_val = norm_mod._compute_cvsc_approximation(date_str)
        norm_factor = math.log10(approx_val)
        assert 12.0 <= norm_factor <= 15.0, f"Year {year} norm_factor {norm_factor} out of range"

    # Test (a): cache loads from SQLite when API unavailable
    db_file = str(tmp_path / "test_cvsc.db")
    norm_mod._save_cvsc_to_sqlite({"2025-01-01": 1e14, "2025-01-02": 1.1e14}, db_file)
    
    norm_mod._cvsc_cache = None
    norm_mod.load_cvsc_cache(db_file)
    assert norm_mod._cvsc_cache is not None
    assert norm_mod._cvsc_cache.get("2025-01-01") == pytest.approx(1e14)

    # Test (c): compute_cvsc_norm() never returns 1.0
    norm_1 = norm_mod.compute_cvsc_norm("2025-01-01", db_file)
    assert norm_1 == pytest.approx(14.0)

    # Test date not in cache uses approximation fallback and is >= 10.0, never 1.0
    norm_uncached = norm_mod.compute_cvsc_norm("1999-01-01", db_file)
    assert norm_uncached >= 10.0
    assert norm_uncached != 1.0


def test_rescale_degenerate_series():
    import pandas as pd
    import quant.components.normalization as norm_mod

    # All -2.0 input series
    series_all_neg2 = pd.Series([-2.0] * 300)
    rescaled = norm_mod.expanding_window_rescale(series_all_neg2)
    # Warmup period (< 180) keeps original values
    assert rescaled.iloc[50] == -2.0
    # After 180 days, zero variance returns 0.0
    assert rescaled.iloc[200] == 0.0

    # Mixed series: constant then varied
    mixed = pd.Series([-2.0] * 200 + [float(i) for i in range(100)])
    rescaled_mixed = norm_mod.expanding_window_rescale(mixed)
    # At index 250, window has variance, so it calculates non-zero rescaled score
    assert rescaled_mixed.iloc[250] != 0.0


def test_cvsc_stale_cache_refresh_and_fallback(tmp_path):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    import pandas as pd
    import quant.components.normalization as norm_mod

    db_file = str(tmp_path / "test_cvsc_ttl.db")
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE cvsc_cache (date TEXT PRIMARY KEY, cvsc_value REAL, fetched_at TEXT)")
    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    conn.execute(
        "INSERT INTO cvsc_cache (date, cvsc_value, fetched_at) VALUES (?, ?, ?)",
        ("2026-07-29", 9.26e16, stale_ts),
    )
    conn.commit()
    conn.close()

    # 1. Stale cache (>12h) triggers live API fetch and merges back to SQLite
    norm_mod._cvsc_cache = None
    fresh_df = pd.DataFrame([
        {"date": "2026-07-29T00:00:00Z", "value": 9.26e16},
        {"date": "2026-12-04T00:00:00Z", "value": 1.004e17},
    ])
    with patch("quant.components.bitview_client.fetch_series", return_value=fresh_df) as mock_fetch:
        norm_mod.load_cvsc_cache(db_path=db_file, max_age_hours=12.0)
        assert mock_fetch.call_count == 1
        assert norm_mod._cvsc_cache["2026-12-04"] == pytest.approx(1.004e17)
        assert norm_mod._cvsc_cache["2026-07-29"] == pytest.approx(9.26e16)

    # 2. Fresh cache (<12h) reuses SQLite without hitting API
    norm_mod._cvsc_cache = None
    with patch("quant.components.bitview_client.fetch_series") as mock_fetch:
        norm_mod.load_cvsc_cache(db_path=db_file, max_age_hours=12.0)
        mock_fetch.assert_not_called()

    # 3. force_refresh=True bypasses fresh cache and hits API
    with patch("quant.components.bitview_client.fetch_series", return_value=fresh_df) as mock_fetch:
        norm_mod.load_cvsc_cache(db_path=db_file, max_age_hours=12.0, force_refresh=True)
        assert mock_fetch.call_count == 1

    # 4. Stale cache + API failure falls back to stale SQLite cache
    conn = sqlite3.connect(db_file)
    conn.execute("UPDATE cvsc_cache SET fetched_at = ?", (stale_ts,))
    conn.commit()
    conn.close()
    norm_mod._cvsc_cache = None
    with patch("quant.components.bitview_client.fetch_series", side_effect=RuntimeError("API down")):
        norm_mod.load_cvsc_cache(db_path=db_file, max_age_hours=12.0)
        assert norm_mod._cvsc_cache["2026-07-29"] == pytest.approx(9.26e16)
        assert norm_mod._cvsc_cache["2026-12-04"] == pytest.approx(1.004e17)


def test_cvsc_fallback_logging_throttled(caplog):
    import logging
    import quant.components.normalization as norm_mod

    norm_mod._cvsc_cache = {}
    norm_mod.reset_cvsc_fallback_tracking()

    with caplog.at_level(logging.DEBUG, logger="quant.components.normalization"):
        for d in ["2017-11-13", "2017-11-14", "2017-11-15", "2017-11-13"]:
            val = norm_mod.compute_cvsc_norm(d)
            assert val >= 10.0

        # Per-date logs must be DEBUG, not WARNING
        warn_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warn_records) == 0

        count = norm_mod.log_cvsc_fallback_summary()
        assert count == 3
        # Second call in same run emits nothing
        assert norm_mod.log_cvsc_fallback_summary() == 3

        warn_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warn_records) == 1
        assert "3 distinct date(s)" in warn_records[0].message
        assert "2017-11-13 to 2017-11-15" in warn_records[0].message


def test_incremental_vs_full_rebuild_rescaling_parity(tmp_path):
    from datetime import date, timedelta
    from unittest.mock import patch
    import numpy as np
    import pandas as pd
    import quant.components.normalization as norm_mod
    from quant.components.mvrv_z_cvsc import MvrvZCvscComponent
    from quant.components.two_year_ma_rcap import TwoYearMaRcapComponent

    n_days = 420
    start = date(2024, 1, 1)
    dates = [(start + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00Z") for i in range(n_days)]
    rng = np.random.default_rng(7)
    prices = 40000.0 * np.cumprod(1.0 + rng.normal(0.001, 0.02, n_days))
    mc = prices * 19_500_000.0
    rc = mc * (0.65 + 0.15 * np.sin(np.linspace(0, 6, n_days)))

    norm_mod._cvsc_cache = {d[:10]: 9.0e16 for d in dates}

    def setup_db(path: str):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE metric_config (metric_name TEXT PRIMARY KEY, "
            "t_minus_2 REAL, t_minus_1 REAL, t_zero REAL, t_plus_1 REAL, t_plus_2 REAL)"
        )
        conn.execute(
            "CREATE TABLE timeseries_metrics (date TEXT, metric_name TEXT, "
            "raw_value REAL, normalized_value REAL, btc_price REAL, PRIMARY KEY (metric_name, date))"
        )
        conn.execute(
            "INSERT INTO metric_config VALUES ('mvrv_z_cvsc', 0.44, 0.14, NULL, 0.01, -0.02)"
        )
        conn.execute(
            "INSERT INTO metric_config VALUES ('two_year_ma_rcap', 15.0, 1.39, NULL, 0.05, -0.45)"
        )
        conn.commit()
        conn.close()

    db_full = str(tmp_path / "full.db")
    db_inc = str(tmp_path / "inc.db")
    setup_db(db_full)
    setup_db(db_inc)

    df_mc = pd.DataFrame({"date": dates, "value": mc})
    df_rc = pd.DataFrame({"date": dates, "value": rc})
    df_p = pd.DataFrame({"date": dates, "value": prices})

    # Test MvrvZCvscComponent: full rebuild vs initial 415d + incremental 5d
    with patch("quant.components.mvrv_z_cvsc.fetch_series", side_effect=[df_mc, df_rc, df_p]):
        MvrvZCvscComponent(db_path=db_full).run_pipeline(full_rebuild=True)

    with patch(
        "quant.components.mvrv_z_cvsc.fetch_series",
        side_effect=[df_mc.iloc[:415], df_rc.iloc[:415], df_p.iloc[:415]],
    ):
        MvrvZCvscComponent(db_path=db_inc).run_pipeline(full_rebuild=True)

    with patch("quant.components.mvrv_z_cvsc.fetch_series", side_effect=[df_mc, df_rc, df_p]):
        res_inc = MvrvZCvscComponent(db_path=db_inc).run_pipeline(full_rebuild=False)
        assert res_inc["rows_stored"] == 5

    c1 = sqlite3.connect(db_full)
    c2 = sqlite3.connect(db_inc)
    r_full = c1.execute("SELECT date, normalized_value FROM timeseries_metrics WHERE metric_name='mvrv_z_cvsc' ORDER BY date").fetchall()
    r_inc = c2.execute("SELECT date, normalized_value FROM timeseries_metrics WHERE metric_name='mvrv_z_cvsc' ORDER BY date").fetchall()
    c1.close()
    c2.close()
    assert len(r_full) == len(r_inc) == n_days
    for (d1, v1), (d2, v2) in zip(r_full, r_inc):
        assert d1 == d2
        assert v2 == pytest.approx(v1, abs=1e-12)

    # Test TwoYearMaRcapComponent: full rebuild vs initial 415d + incremental 5d + zero-lookahead
    with patch("quant.components.two_year_ma_rcap.fetch_series", return_value=df_p):
        TwoYearMaRcapComponent(db_path=db_full).run_pipeline(full_rebuild=True)

    with patch("quant.components.two_year_ma_rcap.fetch_series", return_value=df_p.iloc[:415]):
        TwoYearMaRcapComponent(db_path=db_inc).run_pipeline(full_rebuild=True)

    with patch("quant.components.two_year_ma_rcap.fetch_series", return_value=df_p):
        res_2y = TwoYearMaRcapComponent(db_path=db_inc).run_pipeline(full_rebuild=False)
        assert res_2y["rows_stored"] == 5

    c1 = sqlite3.connect(db_full)
    c2 = sqlite3.connect(db_inc)
    y_full = c1.execute("SELECT date, normalized_value FROM timeseries_metrics WHERE metric_name='two_year_ma_rcap' ORDER BY date").fetchall()
    y_inc = c2.execute("SELECT date, normalized_value FROM timeseries_metrics WHERE metric_name='two_year_ma_rcap' ORDER BY date").fetchall()
    c1.close()
    c2.close()
    assert len(y_full) == len(y_inc) == n_days - 364
    for (d1, v1), (d2, v2) in zip(y_full, y_inc):
        assert d1 == d2
        assert v2 == pytest.approx(v1, abs=1e-12)

    # Zero-lookahead check: mutating future prices on last 3 days must NOT change day -4
    df_p_future = df_p.copy()
    df_p_future.loc[df_p_future.index[-3:], "value"] = 999999.0
    comp_caus = TwoYearMaRcapComponent(db_path=db_full)
    with patch("quant.components.two_year_ma_rcap.fetch_series", return_value=df_p_future):
        df_mut = comp_caus.rescale(comp_caus.normalize(comp_caus.fetch_data(full_rebuild=True)))
    assert df_mut.iloc[-4]["normalized_value"] == pytest.approx(y_full[-4][1], abs=1e-12)


