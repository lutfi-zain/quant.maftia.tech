"""
Resilience & causal-integrity unit tests for run_report_pipeline.py.
Uses temporary SQLite databases and isolated filesystems — never touches live production DBs.
"""
import json
import os
import sqlite3
import sys
import types

import pandas as pd
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import run_report_pipeline as pipeline
from db_connector import execute_parameterized, get_wal_connection


def _seed_master_ohlcv(conn: sqlite3.Connection, rows: list[tuple[str, float]]) -> None:
    for dt, close in rows:
        execute_parameterized(
            conn,
            "INSERT OR REPLACE INTO master_ohlcv (date, open, high, low, close, volume, source, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, 100.0, 'lttd_sync', datetime('now'))",
            (dt, close * 0.99, close * 1.01, close * 0.98, close),
            commit=False,
        )
    conn.commit()


def _make_val_data(dates: list[str], score: float = 0.25) -> tuple[dict, dict]:
    val_data = {dt: score for dt in dates}
    sdca_map = {
        dt: {
            "date": dt,
            "multiplier": 1.25,
            "phase": "accumulate",
            "action": "BUY",
            "confidence": "HIGH",
            "price_ma200_ratio": 0.92,
            "ath_drawdown": 18.5,
        }
        for dt in dates
    }
    return val_data, sdca_map


def _make_lttd_data(
    dates: list[str],
    regime: str = "BULL",
    score: float = 0.65,
    p_bull: float = 0.80,
    p_bear: float = 0.10,
    p_side: float = 0.10,
    exposure: float = 0.90,
) -> dict:
    return {
        dt: {
            "regime": regime,
            "score": score,
            "p_bull": p_bull,
            "p_bear": p_bear,
            "p_side": p_side,
            "target_exposure": exposure,
        }
        for dt in dates
    }


def _make_mttd_data(dates: list[str], imo: float = 0.42, pos: float = 1.0) -> dict:
    return {
        dt: {
            "imo": imo,
            "er": 0.38,
            "entropy": 1.85,
            "pos": pos,
            "immunity": 0,
        }
        for dt in dates
    }


def _make_ich_data(dates: list[str], imo: float = 0.51, pos: float = 1.0, active_pos: float = 1.0, net_ret: float = 0.014) -> dict:
    return {
        dt: {
            "imo": imo,
            "regime": "BULL",
            "pos": pos,
            "ref_pos": pos,
            "cum_strat": 1.45,
            "cum_market": 1.12,
            "s_tk": 0.62,
            "s_cloud": 0.55,
            "s_future": 0.48,
            "s_chikou": 0.59,
            "tenkan": 94500.0,
            "kijun": 91200.0,
            "senkou_a": 92850.0,
            "senkou_b": 89400.0,
            "chikou": 96100.0,
            "entropy": 1.91,
            "er": 0.34,
            "imo_std": 0.27,
            "active_pos": active_pos,
            "strat_net_ret": net_ret,
            "wave_type": "N",
            "target_v": 102000.0,
            "target_n": 104000.0,
            "target_e": 106000.0,
            "target_nt": 101000.0,
            "kairitsu": 3.4,
            "cloud_thickness": 3450.0,
            "kihon_score": 0.75,
            "kumo_twist_flag": 1.0,
        }
        for dt in dates
    }


def _create_temp_subsystem_dbs(tmp_path, dates: list[str], future_date: str | None = None):
    val_db = str(tmp_path / "metrics.db")
    vconn = get_wal_connection(val_db)
    execute_parameterized(
        vconn,
        "CREATE TABLE IF NOT EXISTS timeseries_metrics (date TEXT, metric_name TEXT, raw_value REAL, normalized_value REAL, btc_price REAL, PRIMARY KEY (date, metric_name))",
    )
    execute_parameterized(
        vconn,
        "CREATE TABLE IF NOT EXISTS btc_ohlc (date TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL)",
    )
    all_val_dates = dates + ([future_date] if future_date else [])
    for dt in all_val_dates:
        for m_idx in range(6):
            execute_parameterized(
                vconn,
                "INSERT OR REPLACE INTO timeseries_metrics VALUES (?, ?, ?, ?, ?)",
                (f"{dt}T00:00:00Z", f"metric_{m_idx}", 10.0 + m_idx, 0.25, 95000.0),
                commit=False,
            )
    vconn.commit()
    vconn.close()

    lttd_db = str(tmp_path / "lttd.db")
    lconn = get_wal_connection(lttd_db)
    execute_parameterized(
        lconn,
        "CREATE TABLE IF NOT EXISTS daily_lttd (data_as_of TEXT PRIMARY KEY, date TEXT, regime TEXT, final_score REAL, target_exposure REAL, posterior_prob REAL)",
    )
    execute_parameterized(
        lconn,
        "CREATE TABLE IF NOT EXISTS indicator_scores (date TEXT, indicator_name TEXT, score REAL, PRIMARY KEY (date, indicator_name))",
    )
    execute_parameterized(
        lconn,
        "CREATE TABLE IF NOT EXISTS ohlcv (timestamp TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL)",
    )
    all_lttd_dates = dates + ([future_date] if future_date else [])
    for dt in all_lttd_dates:
        execute_parameterized(
            lconn,
            "INSERT OR REPLACE INTO daily_lttd VALUES (?, ?, 'BULL', 0.65, 0.9, 0.8)",
            (dt, dt),
            commit=False,
        )
        execute_parameterized(
            lconn,
            "INSERT OR REPLACE INTO indicator_scores VALUES (?, 'trend_250d', 0.72)",
            (dt,),
            commit=False,
        )
        execute_parameterized(
            lconn,
            "INSERT OR REPLACE INTO ohlcv VALUES (?, 94000.0, 96000.0, 93500.0, 95000.0, 1234.0)",
            (f"{dt} 00:00:00",),
            commit=False,
        )
    lconn.commit()
    lconn.close()

    mttd_rows = []
    for dt in dates + ([future_date] if future_date else []):
        mttd_rows.append({"time": dt, "IMO": 0.42, "ER": 0.38, "Entropy": 1.85, "Pos": 1.0, "immunity_active": 0})
    df_mttd = pd.DataFrame(mttd_rows)
    return val_db, lttd_db, df_mttd


def test_wal_mode_enabled_on_temp_db(tmp_path):
    db_path = str(tmp_path / "wal_check.db")
    conn = get_wal_connection(db_path)
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"
        pipeline.ensure_master_schema(conn)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"master_ohlcv", "unified_daily_analytics", "unified_component_signals"} <= tables
    finally:
        conn.close()


def test_successful_four_system_sync_writes_all_columns(tmp_path):
    master_db = str(tmp_path / "maftia_quant.db")
    dates = ["2026-12-01", "2026-12-02"]
    cutoff = "2026-12-02"
    val_db, lttd_db, df_mttd = _create_temp_subsystem_dbs(tmp_path, dates)

    val_data, sdca_map = _make_val_data(dates, score=0.35)
    lttd_data = _make_lttd_data(dates)
    mttd_data = _make_mttd_data(dates)
    ich_data = _make_ich_data(dates)

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(conn)
        _seed_master_ohlcv(conn, [("2026-12-01", 94000.0), ("2026-12-02", 95500.0)])

        upserted = pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_data, sdca_map, lttd_data, mttd_data, ich_data
        )
        assert upserted == 2

        comp_counts = pipeline.persist_unified_component_signals(
            conn,
            cutoff,
            val_data_all=val_data,
            lttd_data_all=lttd_data,
            mttd_data_all=mttd_data,
            ich_data_all=ich_data,
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )
        assert comp_counts["valuation"] == 12
        assert comp_counts["lttd"] == 2
        assert comp_counts["mttd"] == 6
        assert comp_counts["ichimoku"] == 16

        row = dict(conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-02",)).fetchone())
        assert row["btc_price"] == 95500.0
        assert row["valuation_composite"] == 0.35
        assert row["sdca_action"] == "BUY"
        assert row["lttd_regime"] == "BULL"
        assert row["lttd_exposure"] == 0.90
        assert row["mttd_imo"] == 0.42
        assert row["mttd_position"] == 1.0
        assert row["ichimoku_imo"] == 0.51
        assert row["ichimoku_regime"] == "BULL"
        assert row["ichimoku_position"] == 1.0
        assert row["ichi_active_pos"] == 1.0
        assert row["ichi_strat_net_ret"] == 0.014
        assert row["ichi_s_tk"] == 0.62
        assert row["ichi_tenkan"] == 94500.0
        assert row["ichi_wave_type"] == "N"
        assert row["ichi_kumo_twist_flag"] == 1.0
    finally:
        conn.close()


def test_ichimoku_failure_preserves_existing_columns_and_signals(tmp_path):
    master_db = str(tmp_path / "maftia_quant.db")
    dates = ["2026-12-01", "2026-12-02"]
    cutoff = "2026-12-03"
    val_db, lttd_db, df_mttd = _create_temp_subsystem_dbs(tmp_path, dates)

    val_data, sdca_map = _make_val_data(dates, score=0.25)
    lttd_data = _make_lttd_data(dates)
    mttd_data = _make_mttd_data(dates)
    ich_data = _make_ich_data(dates, imo=0.58, pos=1.0, active_pos=1.0, net_ret=0.021)

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(conn)
        _seed_master_ohlcv(
            conn,
            [("2026-12-01", 94000.0), ("2026-12-02", 95500.0), ("2026-12-03", 97000.0)],
        )
        pipeline.persist_unified_daily_analytics(
            conn, "2026-12-02", val_data, sdca_map, lttd_data, mttd_data, ich_data
        )
        pipeline.persist_unified_component_signals(
            conn,
            "2026-12-02",
            val_data_all=val_data,
            lttd_data_all=lttd_data,
            mttd_data_all=mttd_data,
            ich_data_all=ich_data,
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )

        # Capture pre-failure Ichimoku snapshot
        before_row = dict(
            conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-02",)).fetchone()
        )
        before_ich_sigs = conn.execute(
            "SELECT date, component_name, raw_value, normalized_score, signal_direction "
            "FROM unified_component_signals WHERE system_source = 'ICHIMOKU' ORDER BY date, component_name"
        ).fetchall()
        assert len(before_ich_sigs) == 16

        # Simulate Ichimoku failure (ich_data_all = {}) while other 3 systems advance to 2026-12-03
        next_dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
        val_new, sdca_new = _make_val_data(next_dates, score=0.45)
        lttd_new = _make_lttd_data(next_dates, score=0.77)
        mttd_new = _make_mttd_data(next_dates, imo=0.61)

        pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_new, sdca_new, lttd_new, mttd_new, ich_data_all={}
        )
        pipeline.persist_unified_component_signals(
            conn,
            cutoff,
            val_data_all=val_new,
            lttd_data_all=lttd_new,
            mttd_data_all=mttd_new,
            ich_data_all={},
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )

        after_row = dict(
            conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-02",)).fetchone()
        )
        # Healthy systems updated
        assert after_row["valuation_composite"] == 0.45
        assert after_row["lttd_score"] == 0.77
        assert after_row["mttd_imo"] == 0.61

        # ALL 29 Ichimoku columns preserved verbatim
        for col in pipeline.ICHIMOKU_ANALYTICS_COLS:
            assert after_row[col] == before_row[col], f"{col} mutated during Ichimoku outage"

        after_ich_sigs = conn.execute(
            "SELECT date, component_name, raw_value, normalized_score, signal_direction "
            "FROM unified_component_signals WHERE system_source = 'ICHIMOKU' ORDER BY date, component_name"
        ).fetchall()
        assert [tuple(r) for r in after_ich_sigs] == [tuple(r) for r in before_ich_sigs]

        # Brand-new date added during Ichimoku outage leaves Ichimoku columns NULL
        new_row = dict(
            conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-03",)).fetchone()
        )
        assert new_row["btc_price"] == 97000.0
        assert new_row["valuation_composite"] == 0.45
        assert new_row["ichimoku_imo"] is None
        assert new_row["ichi_active_pos"] is None
    finally:
        conn.close()


@pytest.mark.parametrize("failed_system", ["valuation", "lttd", "mttd"])
def test_partial_failure_preserves_other_failed_systems(tmp_path, failed_system):
    master_db = str(tmp_path / "maftia_quant.db")
    dates = ["2026-12-01", "2026-12-02"]
    cutoff = "2026-12-02"
    val_db, lttd_db, df_mttd = _create_temp_subsystem_dbs(tmp_path, dates)

    val_data, sdca_map = _make_val_data(dates, score=0.30)
    lttd_data = _make_lttd_data(dates, score=0.60, exposure=0.85)
    mttd_data = _make_mttd_data(dates, imo=0.40, pos=1.0)
    ich_data = _make_ich_data(dates, imo=0.50, pos=1.0)

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(conn)
        _seed_master_ohlcv(conn, [("2026-12-01", 94000.0), ("2026-12-02", 95500.0)])
        pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_data, sdca_map, lttd_data, mttd_data, ich_data
        )
        pipeline.persist_unified_component_signals(
            conn,
            cutoff,
            val_data_all=val_data,
            lttd_data_all=lttd_data,
            mttd_data_all=mttd_data,
            ich_data_all=ich_data,
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )

        before_row = dict(
            conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-02",)).fetchone()
        )
        src_name = failed_system.upper()
        before_sigs = [
            tuple(r)
            for r in conn.execute(
                "SELECT date, component_name, raw_value, normalized_score, signal_direction "
                "FROM unified_component_signals WHERE system_source = ? ORDER BY date, component_name",
                (src_name,),
            ).fetchall()
        ]
        assert len(before_sigs) > 0

        # Next sync updates healthy systems while failing target subsystem
        val_new, sdca_new = _make_val_data(dates, score=0.88)
        lttd_new = _make_lttd_data(dates, score=0.91, exposure=1.0)
        mttd_new = _make_mttd_data(dates, imo=0.72, pos=1.0)
        ich_new = _make_ich_data(dates, imo=0.69, pos=1.0)

        if failed_system == "valuation":
            val_new, sdca_new = {}, {}
            preserved_cols = pipeline.VALUATION_ANALYTICS_COLS
        elif failed_system == "lttd":
            lttd_new = {}
            preserved_cols = pipeline.LTTD_ANALYTICS_COLS
        else:
            mttd_new = {}
            preserved_cols = pipeline.MTTD_ANALYTICS_COLS

        pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_new, sdca_new, lttd_new, mttd_new, ich_new
        )
        pipeline.persist_unified_component_signals(
            conn,
            cutoff,
            val_data_all=val_new,
            lttd_data_all=lttd_new,
            mttd_data_all=mttd_new,
            ich_data_all=ich_new,
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )

        after_row = dict(
            conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-02",)).fetchone()
        )
        for col in preserved_cols:
            assert after_row[col] == before_row[col], f"{col} mutated during {failed_system} outage"

        # Healthy Ichimoku still updated
        assert after_row["ichimoku_imo"] == 0.69

        after_sigs = [
            tuple(r)
            for r in conn.execute(
                "SELECT date, component_name, raw_value, normalized_score, signal_direction "
                "FROM unified_component_signals WHERE system_source = ? ORDER BY date, component_name",
                (src_name,),
            ).fetchall()
        ]
        assert after_sigs == before_sigs
    finally:
        conn.close()


def test_macro_overrides_and_strict_causal_cutoff(tmp_path):
    master_db = str(tmp_path / "maftia_quant.db")
    cutoff = "2026-12-03"
    future_date = "2099-01-01"
    dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
    all_dates = dates + [future_date]

    val_db, lttd_db, df_mttd = _create_temp_subsystem_dbs(tmp_path, dates, future_date=future_date)

    # 2026-12-01: Normal BULL, val < 1.50 -> positions stay 1.0
    # 2026-12-02: LTTD SIDEWAYS with p_side = 0.75 (> 0.60) -> positions forced 0.0
    # 2026-12-03: Valuation bubble >= 1.50 -> positions forced 0.0
    # 2099-01-01: Future date -> strictly excluded by causal cutoff
    val_data = {"2026-12-01": 0.50, "2026-12-02": 0.40, "2026-12-03": 1.55, future_date: 0.10}
    _, sdca_map = _make_val_data(all_dates, score=0.50)
    lttd_data = {
        "2026-12-01": {"regime": "BULL", "score": 0.70, "p_bull": 0.80, "p_bear": 0.10, "p_side": 0.10, "target_exposure": 1.0},
        "2026-12-02": {"regime": "SIDEWAYS", "score": 0.05, "p_bull": 0.15, "p_bear": 0.10, "p_side": 0.75, "target_exposure": 0.0},
        "2026-12-03": {"regime": "BULL", "score": 0.70, "p_bull": 0.80, "p_bear": 0.10, "p_side": 0.10, "target_exposure": 1.0},
        future_date: {"regime": "BULL", "score": 0.90, "p_bull": 0.90, "p_bear": 0.05, "p_side": 0.05, "target_exposure": 1.0},
    }
    mttd_data = _make_mttd_data(all_dates, imo=0.55, pos=1.0)
    ich_data = _make_ich_data(all_dates, imo=0.55, pos=1.0)

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(conn)
        _seed_master_ohlcv(conn, [(dt, 95000.0) for dt in dates])

        upserted = pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_data, sdca_map, lttd_data, mttd_data, ich_data
        )
        assert upserted == 3

        pipeline.persist_unified_component_signals(
            conn,
            cutoff,
            val_data_all=val_data,
            lttd_data_all=lttd_data,
            mttd_data_all=mttd_data,
            ich_data_all=ich_data,
            valuation_db_path=val_db,
            lttd_db_path=lttd_db,
            df_mttd_all=df_mttd,
        )

        rows = {
            r["date"]: dict(r)
            for r in conn.execute("SELECT * FROM unified_daily_analytics").fetchall()
        }
        assert future_date not in rows
        assert rows["2026-12-01"]["mttd_position"] == 1.0
        assert rows["2026-12-01"]["ichimoku_position"] == 1.0
        assert rows["2026-12-02"]["mttd_position"] == 0.0
        assert rows["2026-12-02"]["ichimoku_position"] == 0.0
        assert rows["2026-12-03"]["mttd_position"] == 0.0
        assert rows["2026-12-03"]["ichimoku_position"] == 0.0

        future_comp_count = conn.execute(
            "SELECT COUNT(*) FROM unified_component_signals WHERE substr(date, 1, 10) > ?",
            (cutoff,),
        ).fetchone()[0]
        assert future_comp_count == 0

        # Also verify fetch_valuation_composite_data enforces max_date cutoff
        v_data, *_ = pipeline.fetch_valuation_composite_data(val_db, max_date=cutoff)
        assert future_date not in v_data
        assert set(v_data.keys()) == set(dates)
    finally:
        conn.close()


def test_master_ohlcv_pre_2014_backfill_preserves_lttd_authoritative(tmp_path):
    master_db = str(tmp_path / "maftia_quant.db")
    val_db = str(tmp_path / "metrics.db")

    vconn = get_wal_connection(val_db)
    execute_parameterized(
        vconn,
        "CREATE TABLE IF NOT EXISTS btc_ohlc (date TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL)",
    )
    ohlc_seed = [
        ("2010-08-16T00:00:00Z", 0.07, 0.07, 0.06, 0.07),
        ("2014-03-09T00:00:00Z", 617.81, 652.00, 614.64, 640.00),
        ("2014-03-10T00:00:00Z", 999.00, 999.00, 999.00, 999.00),  # Must NOT override lttd_sync
        ("2099-01-01T00:00:00Z", 123456.0, 123456.0, 123456.0, 123456.0),  # Future bar
    ]
    for row in ohlc_seed:
        execute_parameterized(
            vconn,
            "INSERT INTO btc_ohlc VALUES (?, ?, ?, ?, ?)",
            row,
            commit=False,
        )
    vconn.commit()
    vconn.close()

    mconn = get_wal_connection(master_db)
    mconn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(mconn)
        _seed_master_ohlcv(mconn, [("2014-03-10", 628.10)])

        backfilled = pipeline.backfill_master_ohlcv_from_btc_ohlc(mconn, val_db, "2026-12-04")
        assert backfilled == 2

        rows = {r["date"]: dict(r) for r in mconn.execute("SELECT * FROM master_ohlcv").fetchall()}
        assert rows["2010-08-16"]["close"] == pytest.approx(0.07)
        assert rows["2010-08-16"]["source"] == "valuation_btc_ohlc"
        assert rows["2014-03-09"]["close"] == pytest.approx(640.00)
        assert rows["2014-03-10"]["close"] == pytest.approx(628.10)
        assert rows["2014-03-10"]["source"] == "lttd_sync"
        assert "2099-01-01" not in rows

        # Verify unified_daily_analytics gets non-NULL btc_price for 2010-08-16
        val_data, sdca_map = _make_val_data(["2010-08-16"], score=0.10)
        pipeline.persist_unified_daily_analytics(
            mconn, "2026-12-04", val_data, sdca_map, {}, {}, {}
        )
        uda_row = dict(mconn.execute("SELECT btc_price FROM unified_daily_analytics WHERE date = ?", ("2010-08-16",)).fetchone())
        assert uda_row["btc_price"] == pytest.approx(0.07)
    finally:
        mconn.close()


def _setup_isolated_pipeline_env(tmp_path, monkeypatch, ichimoku_should_fail: bool):
    today = pd.Timestamp.now("UTC").strftime("%Y-%m-%d")
    yesterday = (pd.Timestamp(today) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    dates = [yesterday, today]

    val_db, lttd_db, df_mttd = _create_temp_subsystem_dbs(tmp_path, dates)
    master_db = str(tmp_path / "maftia_quant.db")
    report_path = str(tmp_path / "latest_week_scores_report.md")

    mttd_dir = tmp_path / "mttd"
    (mttd_dir / "data").mkdir(parents=True)
    (mttd_dir / "mttd" / "multi_principle").mkdir(parents=True)
    with open(mttd_dir / "data" / "btc_daily.json", "w") as f:
        json.dump(
            {"metadata": {"records": 1}, "aligned_data": [{"time": yesterday, "open": 94000.0, "high": 96000.0, "low": 93500.0, "close": 95000.0, "volume": 1000.0}]},
            f,
        )
    df_mttd.to_csv(mttd_dir / "mttd" / "multi_principle" / "signals.csv", index=False)

    ich_dir = tmp_path / "ichimoku"
    (ich_dir / "tmp").mkdir(parents=True)

    # Seed pre-existing Ichimoku row in master_db to verify preservation on failure
    mconn = get_wal_connection(master_db)
    pipeline.ensure_master_schema(mconn)
    _seed_master_ohlcv(mconn, [(dt, 95000.0) for dt in dates])
    pipeline.persist_unified_daily_analytics(
        mconn,
        today,
        *_make_val_data([yesterday], score=0.20),
        _make_lttd_data([yesterday]),
        _make_mttd_data([yesterday]),
        _make_ich_data([yesterday], imo=0.64, pos=1.0, active_pos=1.0, net_ret=0.019),
    )
    mconn.close()

    monkeypatch.setattr(pipeline, "MASTER_DB_PATH", master_db)
    monkeypatch.setattr(pipeline, "VALUATION_DB_PATH", val_db)
    monkeypatch.setattr(pipeline, "LTTD_DB_PATH", lttd_db)
    monkeypatch.setattr(pipeline, "MTTD_DIR", str(mttd_dir))
    monkeypatch.setattr(pipeline, "ICHIMOKU_DIR", str(ich_dir))
    monkeypatch.setattr(pipeline, "REPORT_PATH", report_path)
    monkeypatch.setattr(pipeline, "SDCA_SCRIPT_PATH", str(tmp_path / "missing_sdca.py"))

    recorded_cmds = []

    def fake_run_cmd(cmd, cwd, env=None):
        recorded_cmds.append((cmd, cwd, env))
        rc = 1 if (ichimoku_should_fail and cwd == str(ich_dir)) else 0
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="")

    monkeypatch.setattr(pipeline, "run_cmd", fake_run_cmd)

    # Provide stubbed src.ichimoku_quant modules so main() uses our deterministic fixture
    fake_pkg = types.ModuleType("src")
    fake_sub = types.ModuleType("src.ichimoku_quant")
    fake_data = types.ModuleType("src.ichimoku_quant.data")
    fake_features = types.ModuleType("src.ichimoku_quant.features")
    fake_strategy = types.ModuleType("src.ichimoku_quant.strategy")
    fake_backtest = types.ModuleType("src.ichimoku_quant.backtest")

    def fake_fetch():
        if ichimoku_should_fail:
            raise RuntimeError("simulated bitview 404")
        idx = pd.to_datetime(dates)
        return pd.DataFrame(
            {"Open": [94000.0, 95000.0], "High": [96000.0, 96500.0], "Low": [93500.0, 94500.0], "Close": [95000.0, 96000.0]},
            index=idx,
        )

    def fake_transform(df):
        out = df.copy()
        out["IMO"] = 0.55
        out["Regime"] = "BULL"
        out["Pos"] = 1.0
        out["Cum_Strat"] = 0.42
        out["Cum_Market"] = 0.30
        out["S_TK"] = 0.50
        out["S_Cloud"] = 0.40
        out["S_Future"] = 0.35
        out["S_Chikou"] = 0.45
        out["tenkan_sen"] = 94500.0
        out["kijun_sen"] = 92000.0
        out["senkou_span_a"] = 93250.0
        out["senkou_span_b"] = 91000.0
        out["Entropy"] = 1.80
        out["ER"] = 0.35
        out["IMO_Std"] = 0.25
        out["Active_Pos"] = 1.0
        out["Strat_Net_Ret"] = 0.011
        out["wave_type"] = "N"
        out["target_V"] = 100000.0
        out["target_N"] = 101000.0
        out["target_E"] = 102000.0
        out["target_NT"] = 99000.0
        out["kairitsu"] = 2.1
        out["cloud_thickness"] = 2250.0
        out["kihon_suchi_score"] = 0.70
        out["kumo_twist_flag"] = 0.0
        return out

    fake_data.fetch_btc_ohlcv_from_bitview = fake_fetch
    fake_features.generate_ichimoku_features = fake_transform
    fake_strategy.generate_signals = fake_transform
    fake_backtest.run_backtest = lambda df, transaction_cost=0.001: fake_transform(df)

    monkeypatch.setitem(sys.modules, "src", fake_pkg)
    monkeypatch.setitem(sys.modules, "src.ichimoku_quant", fake_sub)
    monkeypatch.setitem(sys.modules, "src.ichimoku_quant.data", fake_data)
    monkeypatch.setitem(sys.modules, "src.ichimoku_quant.features", fake_features)
    monkeypatch.setitem(sys.modules, "src.ichimoku_quant.strategy", fake_strategy)
    monkeypatch.setitem(sys.modules, "src.ichimoku_quant.backtest", fake_backtest)

    return master_db, yesterday, today, str(ich_dir), recorded_cmds


def test_main_handles_df_ich_failure_without_unbound_error_and_passes_no_browser_env(
    tmp_path, monkeypatch, capsys
):
    master_db, yesterday, _, ich_dir, recorded_cmds = _setup_isolated_pipeline_env(
        tmp_path, monkeypatch, ichimoku_should_fail=True
    )

    rc = pipeline.main()
    captured = capsys.readouterr().out

    assert rc == 1
    assert "DEGRADED" in captured
    assert "PIPELINE SUBSYSTEM HEALTH SUMMARY" in captured

    ich_cmds = [c for c in recorded_cmds if c[1] == ich_dir]
    assert len(ich_cmds) == 1
    assert ich_cmds[0][2] is not None
    assert ich_cmds[0][2].get("ICHIMOKU_NO_BROWSER") == "1"

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", (yesterday,)).fetchone())
        assert row["ichimoku_imo"] == pytest.approx(0.64)
        assert row["ichi_active_pos"] == pytest.approx(1.0)
        assert row["ichi_strat_net_ret"] == pytest.approx(0.019)
    finally:
        conn.close()


def test_all_empty_and_extra_column_preservation(tmp_path):
    """Verify all-empty sync is a no-op and ON CONFLICT preserves unowned DB columns and ICHIMOKU_REFERENCE signals."""
    master_db = str(tmp_path / "maftia_quant.db")
    dates = ["2026-12-01"]
    cutoff = "2026-12-01"

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        pipeline.ensure_master_schema(conn)
        conn.execute("ALTER TABLE unified_daily_analytics ADD COLUMN consensus_score REAL")
        _seed_master_ohlcv(conn, [("2026-12-01", 95000.0)])

        val_data, sdca_map = _make_val_data(dates, score=0.30)
        lttd_data = _make_lttd_data(dates, regime="SIDEWAYS", p_bull=0.10, p_bear=0.15, p_side=0.75, exposure=0.0)
        mttd_data = _make_mttd_data(dates, imo=0.40, pos=1.0)
        ich_data = _make_ich_data(dates, imo=0.50, pos=1.0)

        pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_data, sdca_map, lttd_data, mttd_data, ich_data
        )
        execute_parameterized(
            conn,
            "UPDATE unified_daily_analytics SET consensus_score = ? WHERE date = ?",
            (0.88, "2026-12-01"),
        )
        execute_parameterized(
            conn,
            "INSERT OR REPLACE INTO unified_component_signals VALUES (?, 'ICHIMOKU_REFERENCE', 'IMO', 0.44, 0.44, 1)",
            ("2026-12-01",),
        )

        # All-empty sync must be a strict no-op
        assert pipeline.persist_unified_daily_analytics(conn, cutoff, {}, {}, {}, {}, {}) == 0

        # Partial outage of LTTD still preserves consensus_score, ICHIMOKU_REFERENCE, AND SIDEWAYS override on MTTD
        pipeline.persist_unified_daily_analytics(
            conn, cutoff, val_data, sdca_map, {}, mttd_data, ich_data
        )
        row = dict(conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", ("2026-12-01",)).fetchone())
        assert row["consensus_score"] == pytest.approx(0.88)
        assert row["lttd_regime"] == "SIDEWAYS"
        assert row["mttd_position"] == 0.0
        assert row["ichimoku_position"] == 0.0

        ref_row = conn.execute(
            "SELECT normalized_score FROM unified_component_signals WHERE system_source = 'ICHIMOKU_REFERENCE' AND date = ?",
            ("2026-12-01",),
        ).fetchone()
        assert ref_row is not None and ref_row[0] == pytest.approx(0.44)
    finally:
        conn.close()


def test_main_returns_zero_when_all_four_systems_healthy(tmp_path, monkeypatch, capsys):
    master_db, _, today, ich_dir, recorded_cmds = _setup_isolated_pipeline_env(
        tmp_path, monkeypatch, ichimoku_should_fail=False
    )

    rc = pipeline.main()
    captured = capsys.readouterr().out

    assert rc == 0
    assert "PIPELINE HEALTH: OK" in captured

    ich_cmds = [c for c in recorded_cmds if c[1] == ich_dir]
    assert len(ich_cmds) == 1
    assert ich_cmds[0][2].get("ICHIMOKU_NO_BROWSER") == "1"

    conn = get_wal_connection(master_db)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute("SELECT * FROM unified_daily_analytics WHERE date = ?", (today,)).fetchone())
        assert row["ichimoku_imo"] == pytest.approx(0.55)
        assert row["ichi_active_pos"] == pytest.approx(1.0)
        assert row["valuation_composite"] == pytest.approx(0.25)
        assert row["lttd_regime"] == "BULL"
        assert row["mttd_imo"] == pytest.approx(0.42)
    finally:
        conn.close()
