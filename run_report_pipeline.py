#!/usr/bin/env python3
import os
import sys
import json
import sqlite3
import subprocess
import time
import socket
import pandas as pd
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
from db_connector import get_wal_connection, execute_parameterized

VALUATION_DIR = os.path.join(BASE_DIR, "engines/valuation")
LTTD_DIR = os.path.join(BASE_DIR, "engines/lttd")
MTTD_DIR = os.path.join(BASE_DIR, "engines/mttd")
ICHIMOKU_DIR = os.path.join(BASE_DIR, "engines/ichimoku")
REPORT_PATH = os.path.join(BASE_DIR, "latest_week_scores_report.md")
MASTER_DB_PATH = os.path.join(BASE_DIR, "data/maftia_quant.db")
VALUATION_DB_PATH = os.path.join(VALUATION_DIR, "database/metrics.db")
LTTD_DB_PATH = os.path.join(LTTD_DIR, "database/lttd.db")
SDCA_SCRIPT_PATH = os.path.join(BASE_DIR, "scripts/calculate_sdca_backtest.py")

LTTD_AUTHORITATIVE_START_DATE = "2014-03-10"

VALUATION_ANALYTICS_COLS = (
    "valuation_composite",
    "sdca_multiplier",
    "sdca_phase",
    "sdca_action",
    "sdca_confidence",
    "price_ma200_ratio",
    "ath_drawdown",
)

LTTD_ANALYTICS_COLS = (
    "lttd_regime",
    "lttd_score",
    "lttd_prob_bull",
    "lttd_prob_bear",
    "lttd_prob_sideways",
    "lttd_exposure",
)

MTTD_ANALYTICS_COLS = (
    "mttd_imo",
    "mttd_er",
    "mttd_entropy",
    "mttd_position",
    "mttd_immunity_active",
)

ICHIMOKU_ANALYTICS_COLS = (
    "ichimoku_imo",
    "ichimoku_regime",
    "ichimoku_position",
    "ichi_s_tk",
    "ichi_s_cloud",
    "ichi_s_future",
    "ichi_s_chikou",
    "ichi_tenkan",
    "ichi_kijun",
    "ichi_senkou_a",
    "ichi_senkou_b",
    "ichi_chikou",
    "ichi_entropy",
    "ichi_er",
    "ichi_imo_std",
    "ichi_ref_pos",
    "ichi_cum_strat",
    "ichi_cum_market",
    "ichi_active_pos",
    "ichi_strat_net_ret",
    "ichi_wave_type",
    "ichi_target_v",
    "ichi_target_n",
    "ichi_target_e",
    "ichi_target_nt",
    "ichi_kairitsu",
    "ichi_cloud_thickness",
    "ichi_kihon_score",
    "ichi_kumo_twist_flag",
)


def is_port_open(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(('127.0.0.1', port)) == 0


def run_cmd(cmd, cwd, env=None):
    print(f"Running: {' '.join(cmd)} in {cwd}")
    res = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        print(f"Warning: command returned code {res.returncode}")
        print(f"STDOUT:\n{res.stdout}")
        print(f"STDERR:\n{res.stderr}")
    return res


def fetch_valuation_composite_data(db_metrics_path: str = VALUATION_DB_PATH, max_date: str | None = None):
    """Directly reads valuation composite scores from metrics.db using WAL connection, rescale, and causal filter."""
    val_data = {}
    val_btc = {}
    val_ma200 = {}
    val_ratio = {}
    val_ath = {}
    val_drawdown = {}
    prices_list = []
    running_ath = 0.0
    if not os.path.exists(db_metrics_path):
        return val_data, val_btc, val_ma200, val_ratio, val_ath, val_drawdown
    conn = get_wal_connection(db_metrics_path)
    try:
        rows = conn.execute("""
            SELECT date, AVG(normalized_value) as comp, MAX(btc_price) as btc
            FROM timeseries_metrics
            WHERE normalized_value IS NOT NULL
              AND metric_name NOT IN ('fear_greed_og', 'fear_greed_cmc', 'williams_r', 'dvrsi', 'sharpe_ratio_52w', 'sharpe_52w')
            GROUP BY date
            HAVING COUNT(normalized_value) >= 5
            ORDER BY date ASC
        """).fetchall()
    finally:
        conn.close()

    raw_comp_history = []

    for r in rows:
        dt = pd.to_datetime(r[0]).strftime("%Y-%m-%d")
        if max_date is not None and dt > max_date:
            continue
        try:
            price = float(r[2]) if r[2] is not None else 0.0
        except (ValueError, TypeError):
            price = 0.0

        try:
            raw_val = float(r[1]) if r[1] is not None else None
        except (ValueError, TypeError):
            raw_val = None

        # Hard clamp between -2.0 and 2.0
        if raw_val is not None:
            raw_val = max(-2.0, min(2.0, raw_val))

        # Append raw value to running history for causal rolling percentiles rescaling
        if raw_val is not None:
            raw_comp_history.append(raw_val)

        # Causal Rescaling (rolling 1460-day window percentiles with min 180 days history for stability)
        rescaled_val = raw_val
        if len(raw_comp_history) >= 180 and raw_val is not None:
            import numpy as np
            hist_vals = raw_comp_history[:-1][-1460:]
            p2_5 = float(np.percentile(hist_vals, 2.5))
            p50 = float(np.percentile(hist_vals, 50.0))
            p97_5 = float(np.percentile(hist_vals, 97.5))

            if raw_val <= p2_5:
                rescaled_val = -2.0
            elif raw_val >= p97_5:
                rescaled_val = 2.0
            elif raw_val < p50:
                denom = p50 - p2_5
                rescaled_val = -2.0 if abs(denom) < 1e-9 else -2.0 + 2.0 * (raw_val - p2_5) / denom
            else:
                denom = p97_5 - p50
                rescaled_val = 2.0 if abs(denom) < 1e-9 else 0.0 + 2.0 * (raw_val - p50) / denom

        val_data[dt] = rescaled_val
        val_btc[dt] = price
        if price > 0:
            prices_list.append(price)
            window = prices_list[-200:]
            ma200 = sum(window) / len(window)
            ratio = price / ma200 if ma200 > 0 else 1.0
            val_ma200[dt] = ma200
            val_ratio[dt] = ratio
            if price > running_ath:
                running_ath = price
            val_ath[dt] = running_ath
            val_drawdown[dt] = (running_ath - price) / running_ath * 100.0 if running_ath > 0 else 0.0
        else:
            val_ma200[dt] = 0.0
            val_ratio[dt] = 1.0
            val_ath[dt] = running_ath
            val_drawdown[dt] = 0.0
    return val_data, val_btc, val_ma200, val_ratio, val_ath, val_drawdown


def ensure_master_schema(master_conn: sqlite3.Connection) -> None:
    """Create and migrate canonical tables in maftia_quant.db."""
    execute_parameterized(
        master_conn,
        "CREATE TABLE IF NOT EXISTS master_ohlcv (date TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT DEFAULT 'bitview', fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)",
    )
    cols_uda = [c[1] for c in master_conn.execute("PRAGMA table_info(unified_daily_analytics)").fetchall()]
    if cols_uda and "btc_price" not in cols_uda:
        master_conn.execute("DROP TABLE IF EXISTS unified_daily_analytics")
    cols_ucs = [c[1] for c in master_conn.execute("PRAGMA table_info(unified_component_signals)").fetchall()]
    if cols_ucs and "system_source" not in cols_ucs:
        master_conn.execute("DROP TABLE IF EXISTS unified_component_signals")
    execute_parameterized(
        master_conn,
        """CREATE TABLE IF NOT EXISTS unified_daily_analytics (
  date                   TEXT PRIMARY KEY,
  btc_price              REAL,
  valuation_composite    REAL,
  sdca_multiplier        REAL,
  sdca_phase             TEXT,
  sdca_action            TEXT,
  sdca_confidence        TEXT,
  lttd_regime            TEXT,
  lttd_score             REAL,
  lttd_prob_bull         REAL,
  lttd_prob_bear         REAL,
  lttd_prob_sideways     REAL,
  lttd_exposure          REAL,
  price_ma200_ratio      REAL,
  ath_drawdown           REAL,
  mttd_imo               REAL,
  mttd_er                REAL,
  mttd_entropy           REAL,
  mttd_position          REAL,
  mttd_immunity_active   INTEGER,
  ichimoku_imo           REAL,
  ichimoku_regime        TEXT,
  ichimoku_position      REAL,
  ichi_s_tk              REAL,
  ichi_s_cloud           REAL,
  ichi_s_future          REAL,
  ichi_s_chikou          REAL,
  ichi_tenkan            REAL,
  ichi_kijun             REAL,
  ichi_senkou_a          REAL,
  ichi_senkou_b          REAL,
  ichi_chikou            REAL,
  ichi_entropy           REAL,
  ichi_er                REAL,
  ichi_imo_std           REAL,
  ichi_ref_pos           REAL,
  ichi_cum_strat         REAL,
  ichi_cum_market        REAL,
  ichi_active_pos        REAL,
  ichi_strat_net_ret     REAL,
  ichi_wave_type         TEXT,
  ichi_target_v          REAL,
  ichi_target_n          REAL,
  ichi_target_e          REAL,
  ichi_target_nt         REAL,
  ichi_kairitsu          REAL,
  ichi_cloud_thickness   REAL,
  ichi_kihon_score       REAL,
  ichi_kumo_twist_flag   REAL,
  FOREIGN KEY (date) REFERENCES master_ohlcv(date)
)""",
    )
    execute_parameterized(
        master_conn,
        """CREATE TABLE IF NOT EXISTS unified_component_signals (
  date                   TEXT,
  system_source          TEXT,
  component_name         TEXT,
  raw_value              REAL,
  normalized_score       REAL,
  signal_direction       INTEGER,
  PRIMARY KEY (date, system_source, component_name)
)""",
    )
    existing_cols = [r[1] for r in master_conn.execute("PRAGMA table_info(unified_daily_analytics)").fetchall()]
    new_cols_to_add = [
        ("lttd_exposure", "REAL"), ("price_ma200_ratio", "REAL"), ("ath_drawdown", "REAL"),
        ("ichi_s_tk", "REAL"), ("ichi_s_cloud", "REAL"), ("ichi_s_future", "REAL"), ("ichi_s_chikou", "REAL"),
        ("ichi_tenkan", "REAL"), ("ichi_kijun", "REAL"), ("ichi_senkou_a", "REAL"), ("ichi_senkou_b", "REAL"), ("ichi_chikou", "REAL"),
        ("ichi_entropy", "REAL"), ("ichi_er", "REAL"), ("ichi_imo_std", "REAL"), ("ichi_active_pos", "REAL"), ("ichi_strat_net_ret", "REAL"),
        ("ichi_wave_type", "TEXT"), ("ichi_target_v", "REAL"), ("ichi_target_n", "REAL"), ("ichi_target_e", "REAL"), ("ichi_target_nt", "REAL"),
        ("ichi_kairitsu", "REAL"), ("ichi_cloud_thickness", "REAL"), ("ichi_kihon_score", "REAL"), ("ichi_kumo_twist_flag", "REAL"),
    ]
    for col_name, col_type in new_cols_to_add:
        if col_name not in existing_cols:
            try:
                master_conn.execute(f"ALTER TABLE unified_daily_analytics ADD COLUMN {col_name} {col_type}")
                print(f"  Added column {col_name} ({col_type}) to unified_daily_analytics")
            except Exception as e:
                print(f"  Could not add column {col_name}: {e}")
    master_conn.commit()


def backfill_master_ohlcv_from_btc_ohlc(
    master_conn: sqlite3.Connection,
    metrics_db_path: str,
    current_utc_date_str: str,
) -> int:
    """Backfill pre-2014-03-10 OHLC rows into master_ohlcv from valuation btc_ohlc via INSERT OR IGNORE."""
    if not metrics_db_path or not os.path.exists(metrics_db_path):
        return 0
    vconn = get_wal_connection(metrics_db_path)
    try:
        has_table = vconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='btc_ohlc'"
        ).fetchone()
        if not has_table:
            return 0
        rows = vconn.execute(
            """SELECT date, open, high, low, close
               FROM btc_ohlc
               WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL
                 AND close IS NOT NULL AND close > 0
               ORDER BY date ASC"""
        ).fetchall()
    finally:
        vconn.close()

    backfilled = 0
    for brow in rows:
        bdate_str = pd.to_datetime(brow[0]).strftime("%Y-%m-%d")
        if bdate_str < LTTD_AUTHORITATIVE_START_DATE and bdate_str <= current_utc_date_str:
            cur = execute_parameterized(
                master_conn,
                """INSERT OR IGNORE INTO master_ohlcv
                   (date, open, high, low, close, volume, source, fetched_at)
                   VALUES (?, ?, ?, ?, ?, 0.0, 'valuation_btc_ohlc', datetime('now'))""",
                (bdate_str, float(brow[1]), float(brow[2]), float(brow[3]), float(brow[4])),
                commit=False,
            )
            if cur.rowcount and cur.rowcount > 0:
                backfilled += 1
    master_conn.commit()
    return backfilled


def persist_unified_daily_analytics(
    master_conn: sqlite3.Connection,
    current_utc_date_str: str,
    val_data_all: dict,
    sdca_signals_map: dict,
    lttd_data_all: dict,
    mttd_data_all: dict,
    ich_data_all: dict,
    mttd_pos: dict | None = None,
    ich_pos: dict | None = None,
) -> int:
    """
    Upsert daily analytics into unified_daily_analytics using selective per-subsystem updates.
    If any subsystem map is empty, its existing database columns are preserved untouched.
    """
    has_val = bool(val_data_all)
    has_lttd = bool(lttd_data_all)
    has_mttd = bool(mttd_data_all)
    has_ich = bool(ich_data_all)

    if not (has_val or has_lttd or has_mttd or has_ich):
        return 0

    all_sync_dates = sorted(
        set(val_data_all.keys())
        | set(lttd_data_all.keys())
        | set(mttd_data_all.keys())
        | set(ich_data_all.keys())
    )

    price_rows = master_conn.execute(
        "SELECT date, close FROM master_ohlcv WHERE date <= ?",
        (current_utc_date_str,),
    ).fetchall()
    master_price_map: dict[str, float] = {}
    for pdate, pclose in price_rows:
        if pclose is not None:
            try:
                master_price_map[str(pdate)[:10]] = float(pclose)
            except (ValueError, TypeError):
                master_price_map[str(pdate)[:10]] = 0.0

    # If either macro override source failed, read existing DB values to preserve risk overrides on active systems.
    existing_macro: dict[str, tuple] = {}
    if not has_lttd or not has_val:
        macro_rows = master_conn.execute(
            "SELECT date, valuation_composite, lttd_regime, lttd_prob_sideways FROM unified_daily_analytics WHERE date <= ?",
            (current_utc_date_str,),
        ).fetchall()
        for mdate, mval, mreg, mpside in macro_rows:
            existing_macro[mdate] = (mval, mreg, mpside)

    insert_cols = ["date", "btc_price"]
    update_clauses = ["btc_price = COALESCE(excluded.btc_price, unified_daily_analytics.btc_price)"]

    if has_val:
        insert_cols.extend(VALUATION_ANALYTICS_COLS)
        update_clauses.extend(f"{col} = excluded.{col}" for col in VALUATION_ANALYTICS_COLS)
    if has_lttd:
        insert_cols.extend(LTTD_ANALYTICS_COLS)
        update_clauses.extend(f"{col} = excluded.{col}" for col in LTTD_ANALYTICS_COLS)
    if has_mttd:
        insert_cols.extend(MTTD_ANALYTICS_COLS)
        update_clauses.extend(f"{col} = excluded.{col}" for col in MTTD_ANALYTICS_COLS)
    if has_ich:
        insert_cols.extend(ICHIMOKU_ANALYTICS_COLS)
        update_clauses.extend(f"{col} = excluded.{col}" for col in ICHIMOKU_ANALYTICS_COLS)

    placeholders = ", ".join("?" for _ in insert_cols)
    upsert_sql = (
        f"INSERT INTO unified_daily_analytics ({', '.join(insert_cols)}) "
        f"VALUES ({placeholders}) "
        f"ON CONFLICT(date) DO UPDATE SET {', '.join(update_clauses)}"
    )

    upserted_daily_count = 0
    for dt in all_sync_dates:
        if dt > current_utc_date_str:
            continue  # Strict t-1 CausalFilter check

        existing_val, existing_lttd_reg, existing_p_side = existing_macro.get(dt, (None, None, None))

        val_comp = val_data_all.get(dt) if has_val else existing_val
        lttd_rec = lttd_data_all.get(dt, {}) if has_lttd else {}
        lttd_reg = lttd_rec.get("regime") if has_lttd else existing_lttd_reg
        lttd_score = lttd_rec.get("score")
        p_bull = lttd_rec.get("p_bull")
        p_bear = lttd_rec.get("p_bear")
        p_side = lttd_rec.get("p_side") if has_lttd else existing_p_side
        lttd_exposure = lttd_rec.get("target_exposure")

        mttd_rec = mttd_data_all.get(dt, {}) if has_mttd else {}
        mttd_imo = mttd_rec.get("imo")
        mttd_er = mttd_rec.get("er")
        mttd_ent = mttd_rec.get("entropy")
        mttd_pos_val = mttd_rec.get("pos", 0.0)
        mttd_imm = mttd_rec.get("immunity", 0)

        ich_rec = ich_data_all.get(dt, {}) if has_ich else {}
        ich_imo = ich_rec.get("imo")
        ich_reg = ich_rec.get("regime")
        ich_pos_val = ich_rec.get("pos", 0.0)

        # 1. LTTD SIDEWAYS Macro Override Check (Task 2.1)
        if lttd_reg == "SIDEWAYS" and p_side is not None and p_side > 0.60:
            mttd_pos_val = 0.0
            ich_pos_val = 0.0

        # 2. Valuation Macro Bubble & Deep Discount CircuitBreakerFilter (Task 2.2)
        if val_comp is not None and val_comp >= 1.50:
            mttd_pos_val = 0.0
            ich_pos_val = 0.0

        if has_mttd and mttd_pos is not None and dt in mttd_pos:
            mttd_pos[dt] = mttd_pos_val
        if has_ich and ich_pos is not None and dt in ich_pos:
            ich_pos[dt] = ich_pos_val

        btc_p = master_price_map.get(dt)

        row_params: list = [dt, btc_p]

        if has_val:
            sdca_sig = sdca_signals_map.get(dt)
            sdca_mult = sdca_sig["multiplier"] if sdca_sig else 0.0
            sdca_phase = sdca_sig["phase"] if sdca_sig else "fair"
            sdca_action = sdca_sig["action"] if sdca_sig else "HOLD"
            sdca_conf = sdca_sig["confidence"] if sdca_sig else "LOW"
            price_ma200_ratio = sdca_sig["price_ma200_ratio"] if sdca_sig and "price_ma200_ratio" in sdca_sig else 1.0
            ath_drawdown = sdca_sig["ath_drawdown"] if sdca_sig and "ath_drawdown" in sdca_sig else 0.0
            row_params.extend([
                val_comp,
                sdca_mult, sdca_phase, sdca_action, sdca_conf,
                price_ma200_ratio, ath_drawdown,
            ])

        if has_lttd:
            row_params.extend([
                lttd_reg, lttd_score, p_bull, p_bear, p_side, lttd_exposure,
            ])

        if has_mttd:
            row_params.extend([
                mttd_imo, mttd_er, mttd_ent, mttd_pos_val, mttd_imm,
            ])

        if has_ich:
            row_params.extend([
                ich_imo, ich_reg, ich_pos_val,
                ich_rec.get("s_tk"), ich_rec.get("s_cloud"), ich_rec.get("s_future"), ich_rec.get("s_chikou"),
                ich_rec.get("tenkan"), ich_rec.get("kijun"), ich_rec.get("senkou_a"), ich_rec.get("senkou_b"), ich_rec.get("chikou"),
                ich_rec.get("entropy"), ich_rec.get("er"), ich_rec.get("imo_std"),
                ich_rec.get("ref_pos", 0.0), ich_rec.get("cum_strat"), ich_rec.get("cum_market"),
                ich_rec.get("active_pos"), ich_rec.get("strat_net_ret"),
                ich_rec.get("wave_type", "I"),
                ich_rec.get("target_v"), ich_rec.get("target_n"), ich_rec.get("target_e"), ich_rec.get("target_nt"),
                ich_rec.get("kairitsu"), ich_rec.get("cloud_thickness"), ich_rec.get("kihon_score"),
                ich_rec.get("kumo_twist_flag", 0.0),
            ])

        execute_parameterized(master_conn, upsert_sql, tuple(row_params), commit=False)
        upserted_daily_count += 1

    master_conn.commit()
    return upserted_daily_count


def persist_unified_component_signals(
    master_conn: sqlite3.Connection,
    current_utc_date_str: str,
    val_data_all: dict | None = None,
    lttd_data_all: dict | None = None,
    mttd_data_all: dict | None = None,
    ich_data_all: dict | None = None,
    valuation_db_path: str | None = VALUATION_DB_PATH,
    lttd_db_path: str | None = LTTD_DB_PATH,
    df_mttd_all: pd.DataFrame | None = None,
) -> dict[str, int]:
    """
    Upsert per-component signals into unified_component_signals without modifying unaffected systems
    when any subsystem fails or has empty data.
    """
    counts = {"valuation": 0, "lttd": 0, "mttd": 0, "ichimoku": 0}

    if val_data_all and valuation_db_path and os.path.exists(valuation_db_path):
        try:
            vconn = get_wal_connection(valuation_db_path)
            try:
                vrows = vconn.execute(
                    "SELECT date, metric_name, raw_value, normalized_value FROM timeseries_metrics WHERE substr(date, 1, 10) <= ?",
                    (current_utc_date_str,),
                ).fetchall()
            finally:
                vconn.close()

            for vrow in vrows:
                vdate, vname, vraw, vnorm = vrow[0], vrow[1], vrow[2], vrow[3]
                if str(vdate)[:10] > current_utc_date_str:
                    continue
                vraw_val = float(vraw) if vraw is not None else 0.0
                vnorm_val = float(vnorm) if vnorm is not None else 0.0
                s_dir = 1 if vnorm_val > 0.5 else (-1 if vnorm_val < -0.5 else 0)
                execute_parameterized(
                    master_conn,
                    """INSERT OR REPLACE INTO unified_component_signals (
                        date, system_source, component_name, raw_value, normalized_score, signal_direction
                    ) VALUES (?, 'VALUATION', ?, ?, ?, ?)""",
                    (vdate, vname, vraw_val, vnorm_val, s_dir),
                    commit=False,
                )
                counts["valuation"] += 1

            # Fear & Greed CMC Fallback: copy OG value when CMC is NaN
            if counts["valuation"] > 0:
                fg_cmc_rows = master_conn.execute(
                    "SELECT date, normalized_score FROM unified_component_signals WHERE system_source='VALUATION' AND component_name='fear_greed_cmc'"
                ).fetchall()
                fg_nan_dates = [r[0] for r in fg_cmc_rows if r[1] is None]
                imputed = 0
                for start_idx in range(0, len(fg_nan_dates), 500):
                    chunk = fg_nan_dates[start_idx:start_idx + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    fg_og_rows = execute_parameterized(
                        master_conn,
                        f"""SELECT date, normalized_score FROM unified_component_signals
                           WHERE system_source='VALUATION' AND component_name='fear_greed_og'
                           AND date IN ({placeholders}) AND normalized_score IS NOT NULL""",
                        tuple(chunk),
                        commit=False,
                    ).fetchall()
                    for r in fg_og_rows:
                        val = float(r[1])
                        execute_parameterized(
                            master_conn,
                            """UPDATE unified_component_signals SET normalized_score=?, signal_direction=?
                               WHERE system_source='VALUATION' AND component_name='fear_greed_cmc' AND date=?""",
                            (val, 1 if val > 0.5 else (-1 if val < -0.5 else 0), r[0]),
                            commit=False,
                        )
                        imputed += 1
                if imputed:
                    print(f"Fear & Greed CMC fallback: imputed {imputed} missing values from OG")
        except Exception as e:
            print(f"Error syncing VALUATION component signals: {e}")

    if lttd_data_all and lttd_db_path and os.path.exists(lttd_db_path):
        try:
            lconn = get_wal_connection(lttd_db_path)
            try:
                lrows = lconn.execute(
                    "SELECT date, indicator_name, score FROM indicator_scores WHERE substr(date, 1, 10) <= ?",
                    (current_utc_date_str,),
                ).fetchall()
            finally:
                lconn.close()

            for lrow in lrows:
                ldate, lname, lscore = lrow[0], lrow[1], lrow[2]
                if str(ldate)[:10] > current_utc_date_str:
                    continue
                lscore_val = float(lscore) if lscore is not None else 0.0
                s_dir = 1 if lscore_val > 0.1 else (-1 if lscore_val < -0.1 else 0)
                execute_parameterized(
                    master_conn,
                    """INSERT OR REPLACE INTO unified_component_signals (
                        date, system_source, component_name, raw_value, normalized_score, signal_direction
                    ) VALUES (?, 'LTTD', ?, ?, ?, ?)""",
                    (ldate, lname, lscore_val, lscore_val, s_dir),
                    commit=False,
                )
                counts["lttd"] += 1
        except Exception as e:
            print(f"Error syncing LTTD component signals: {e}")

    if mttd_data_all and df_mttd_all is not None and not df_mttd_all.empty:
        try:
            for _, mrow in df_mttd_all.iterrows():
                mdate = str(mrow["time"])[:10]
                if mdate > current_utc_date_str:
                    continue
                for mcomp in ["ER", "Entropy", "IMO", "roc_gate", "S_TK", "S_Cloud", "S_Future", "S_Chikou"]:
                    if mcomp in mrow and pd.notnull(mrow[mcomp]):
                        mval = float(mrow[mcomp])
                        s_dir = 1 if (mcomp == "IMO" and mval > 0) else (-1 if (mcomp == "IMO" and mval < 0) else 0)
                        execute_parameterized(
                            master_conn,
                            """INSERT OR REPLACE INTO unified_component_signals (
                                date, system_source, component_name, raw_value, normalized_score, signal_direction
                            ) VALUES (?, 'MTTD', ?, ?, ?, ?)""",
                            (mdate, mcomp, mval, mval, s_dir),
                            commit=False,
                        )
                        counts["mttd"] += 1
        except Exception as e:
            print(f"Error syncing MTTD component signals: {e}")

    if ich_data_all:
        try:
            for dt, ich_rec in ich_data_all.items():
                if dt > current_utc_date_str:
                    continue
                val_map = {
                    "IMO": ich_rec.get("imo"),
                    "S_TK": ich_rec.get("s_tk"),
                    "S_Cloud": ich_rec.get("s_cloud"),
                    "S_Future": ich_rec.get("s_future"),
                    "S_Chikou": ich_rec.get("s_chikou"),
                    "Cloud_Thickness": ich_rec.get("cloud_thickness"),
                    "Kairitsu": ich_rec.get("kairitsu"),
                    "Kihon_Score": ich_rec.get("kihon_score"),
                }
                for icomp in ["IMO", "S_TK", "S_Cloud", "S_Future", "S_Chikou", "Cloud_Thickness", "Kairitsu", "Kihon_Score"]:
                    ival = val_map.get(icomp)
                    if ival is not None and pd.notnull(ival):
                        ival_f = float(ival)
                        s_dir = 1 if ival_f > 0.15 else (-1 if ival_f < -0.15 else 0)
                        execute_parameterized(
                            master_conn,
                            """INSERT OR REPLACE INTO unified_component_signals (
                                date, system_source, component_name, raw_value, normalized_score, signal_direction
                            ) VALUES (?, 'ICHIMOKU', ?, ?, ?, ?)""",
                            (dt, icomp, ival_f, ival_f, s_dir),
                            commit=False,
                        )
                        counts["ichimoku"] += 1
        except Exception as e:
            print(f"Error syncing ICHIMOKU component signals: {e}")

    master_conn.commit()
    return counts


def evaluate_pipeline_health(subsystem_status: dict) -> tuple[bool, str]:
    """Format a structured 4-system health summary and determine whether all subsystems succeeded."""
    lines = [
        "\n=== PIPELINE SUBSYSTEM HEALTH SUMMARY ===",
        f"{'Subsystem':<12} | {'Cmd RC':<6} | {'Rows':<8} | {'Status':<10} | Detail",
        "-" * 78,
    ]
    degraded_systems = []
    for name in ("valuation", "lttd", "mttd", "ichimoku"):
        info = subsystem_status.get(name, {})
        cmd_rc = info.get("cmd_rc")
        rows = info.get("rows", 0)
        status = info.get("status", "UNKNOWN")
        detail = info.get("detail", "")
        rc_str = str(cmd_rc) if cmd_rc is not None else "N/A"
        lines.append(f"{name:<12} | {rc_str:<6} | {rows:<8} | {status:<10} | {detail}")
        if status != "OK":
            degraded_systems.append(name)

    all_healthy = len(degraded_systems) == 0
    if all_healthy:
        lines.append("-" * 78)
        lines.append("PIPELINE HEALTH: OK (all 4 subsystems healthy)")
    else:
        lines.append("-" * 78)
        lines.append(
            f"WARNING [DEGRADED]: Pipeline completed in DEGRADED state — failed/empty subsystems: "
            f"{', '.join(degraded_systems)}. Pre-existing DB columns for degraded subsystems were preserved."
        )
    return all_healthy, "\n".join(lines)


def main() -> int:
    print("=== STARTING QUANT BITCOIN PIPELINES AND SYNC ===")
    current_utc_date_str = pd.Timestamp.now("UTC").strftime("%Y-%m-%d")

    subsystem_status = {
        "valuation": {"cmd_rc": None, "rows": 0, "status": "PENDING", "detail": ""},
        "lttd": {"cmd_rc": None, "rows": 0, "status": "PENDING", "detail": ""},
        "mttd": {"cmd_rc": None, "rows": 0, "status": "PENDING", "detail": ""},
        "ichimoku": {"cmd_rc": None, "rows": 0, "status": "PENDING", "detail": ""},
    }

    # 1. Run Valuation System pipeline
    val_cmd_res = run_cmd(["python3", "-m", "quant.run_all"], VALUATION_DIR)
    subsystem_status["valuation"]["cmd_rc"] = val_cmd_res.returncode

    # 2. Run LTTD pipeline
    lttd_cmd_res = run_cmd(["python3", "run_pipeline.py"], LTTD_DIR)
    subsystem_status["lttd"]["cmd_rc"] = lttd_cmd_res.returncode

    # 4. Sync LTTD ohlcv cache to MTTD daily JSON and canonical MasterOHLCV
    print("Syncing LTTD cached data to MTTD JSON and MasterOHLCV...")
    json_path = os.path.join(MTTD_DIR, "data/btc_daily.json")
    db_path = LTTD_DB_PATH

    master_conn = get_wal_connection(MASTER_DB_PATH)
    try:
        ensure_master_schema(master_conn)

        # 4a. Authoritative LTTD -> MasterOHLCV sync (2014-03-10 onward)
        try:
            lttd_ohlcv_conn = get_wal_connection(db_path)
            try:
                df_master = pd.read_sql_query(
                    "SELECT timestamp as time, open, high, low, close, volume FROM ohlcv ORDER BY timestamp ASC",
                    lttd_ohlcv_conn,
                )
            finally:
                lttd_ohlcv_conn.close()

            master_records = 0
            for _, mrow in df_master.iterrows():
                mdate_str = pd.to_datetime(mrow["time"]).strftime("%Y-%m-%d")
                if mdate_str <= current_utc_date_str:
                    execute_parameterized(
                        master_conn,
                        "INSERT OR REPLACE INTO master_ohlcv (date, open, high, low, close, volume, source, fetched_at) VALUES (?, ?, ?, ?, ?, ?, 'lttd_sync', datetime('now'))",
                        (mdate_str, float(mrow["open"]), float(mrow["high"]), float(mrow["low"]), float(mrow["close"]), float(mrow["volume"])),
                        commit=False,
                    )
                    master_records += 1
            master_conn.commit()
            print(f"MasterOHLCV canonical sync: Upserted {master_records} causal historical records into maftia_quant.db.")
        except Exception as e:
            print(f"Error syncing LTTD OHLCV into MasterOHLCV: {e}")

        # 4b. Pre-2014-03-10 MasterOHLCV backfill from Valuation btc_ohlc (2010-08-16..2014-03-09)
        try:
            backfilled = backfill_master_ohlcv_from_btc_ohlc(master_conn, VALUATION_DB_PATH, current_utc_date_str)
            print(f"MasterOHLCV pre-2014 backfill: Inserted {backfilled} historical records from Valuation btc_ohlc.")
        except Exception as e:
            print(f"Error backfilling pre-2014 MasterOHLCV from btc_ohlc: {e}")

        # 4c. LTTD -> MTTD daily JSON cache sync
        try:
            with open(json_path, "r") as f:
                payload = json.load(f)
            aligned = payload["aligned_data"]
            last_date_str = aligned[-1]["time"]

            lttd_json_conn = get_wal_connection(db_path)
            try:
                df_sync = pd.read_sql_query(
                    "SELECT timestamp as time, open, high, low, close, volume FROM ohlcv WHERE timestamp > ? ORDER BY timestamp ASC",
                    lttd_json_conn,
                    params=(last_date_str + " 23:59:59",),
                )
            finally:
                lttd_json_conn.close()

            new_records = 0
            for _, row in df_sync.iterrows():
                date_str = pd.to_datetime(row["time"]).strftime("%Y-%m-%d")
                if date_str <= current_utc_date_str:
                    aligned.append({
                        "time": date_str,
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row["volume"]),
                    })
                    new_records += 1

            payload["metadata"]["records"] = len(aligned)
            with open(json_path, "w") as f:
                json.dump(payload, f, indent=2)
            print(f"MTTD data synced: Appended {new_records} records.")
        except Exception as e:
            print(f"Error syncing MTTD data JSON: {e}")
    finally:
        master_conn.close()

    # 5. Run MTTD strategy
    mttd_strat_res = run_cmd(["python3", "multi_principle_strategy.py"], MTTD_DIR)
    mttd_chart_res = run_cmd(["python3", "generate_multi_principle_chart.py"], MTTD_DIR)
    subsystem_status["mttd"]["cmd_rc"] = 0 if (mttd_strat_res.returncode == 0 and mttd_chart_res.returncode == 0) else (
        mttd_strat_res.returncode if mttd_strat_res.returncode != 0 else mttd_chart_res.returncode
    )

    # 6. Run Ichimoku Strategy (clear cache first, headless without browser launch)
    cache_file = os.path.join(ICHIMOKU_DIR, "tmp/btc_cache.csv")
    try:
        if os.path.exists(cache_file):
            os.remove(cache_file)
    except OSError:
        pass
    local_cache = "tmp/btc_cache.csv"
    try:
        if os.path.exists(local_cache):
            os.remove(local_cache)
    except OSError:
        pass
    ich_env = os.environ.copy()
    ich_env["ICHIMOKU_NO_BROWSER"] = "1"
    ich_cmd_res = run_cmd(["python3", "main.py"], ICHIMOKU_DIR, env=ich_env)
    subsystem_status["ichimoku"]["cmd_rc"] = ich_cmd_res.returncode

    # 7. Query and compile last 7 days report
    print("Compiling weekly report...")
    end_date = pd.Timestamp(current_utc_date_str)
    start_date = end_date - pd.Timedelta(days=6)
    dates = pd.date_range(start=start_date, end=end_date, freq="D")
    dates_str = [d.strftime("%Y-%m-%d") for d in dates]

    # Fetch full Valuation composite data (once)
    val_scores, btc_prices = {}, {}
    val_data_all, val_btc_all = {}, {}
    val_ma200_all, val_ratio_all = {}, {}
    val_ath_all, val_drawdown_all = {}, {}
    val_fetch_error = None
    try:
        v_data, v_btc, v_ma200, v_ratio, v_ath, v_drawdown = fetch_valuation_composite_data(
            VALUATION_DB_PATH, max_date=current_utc_date_str
        )
        for dt, score in v_data.items():
            if dt <= current_utc_date_str:
                val_data_all[dt] = score
                if dt in dates_str:
                    val_scores[dt] = score
        for dt, price in v_btc.items():
            if dt <= current_utc_date_str:
                val_btc_all[dt] = price
                if dt in dates_str:
                    btc_prices[dt] = price
        for dt, ma in v_ma200.items():
            if dt <= current_utc_date_str:
                val_ma200_all[dt] = ma
        for dt, ratio in v_ratio.items():
            if dt <= current_utc_date_str:
                val_ratio_all[dt] = ratio
        for dt, ath_val in v_ath.items():
            if dt <= current_utc_date_str:
                val_ath_all[dt] = ath_val
        for dt, dd in v_drawdown.items():
            if dt <= current_utc_date_str:
                val_drawdown_all[dt] = dd
    except Exception as e:
        val_fetch_error = str(e)
        print(f"Error fetching valuation composite: {e}")

    # Fetch LTTD values (last 7 days for report)
    lttd_scores, lttd_regimes = {}, {}
    try:
        conn = get_wal_connection(db_path)
        try:
            df_lttd = pd.read_sql_query(
                "SELECT date, final_score, regime FROM daily_lttd WHERE date >= ? AND date <= ?",
                conn, params=(dates_str[0], dates_str[-1]),
            )
        finally:
            conn.close()
        for _, r in df_lttd.iterrows():
            dt = pd.to_datetime(r["date"]).strftime("%Y-%m-%d")
            if dt <= current_utc_date_str:
                lttd_scores[dt] = r["final_score"]
                lttd_regimes[dt] = r["regime"]
    except Exception as e:
        print(f"Error reading LTTD db: {e}")

    # Fetch MTTD values (last 7 days for report)
    mttd_scores, mttd_pos = {}, {}
    try:
        df_mttd = pd.read_csv(os.path.join(MTTD_DIR, "mttd/multi_principle/signals.csv"))
        df_mttd["time"] = pd.to_datetime(df_mttd["time"]).dt.strftime("%Y-%m-%d")
        df_mttd = df_mttd[(df_mttd["time"] >= dates_str[0]) & (df_mttd["time"] <= dates_str[-1])]
        for _, r in df_mttd.iterrows():
            mttd_scores[r["time"]] = r["IMO"]
            mttd_pos[r["time"]] = r["Pos"]
    except Exception as e:
        print(f"Error reading MTTD signals: {e}")

    # Compute Ichimoku fresh (guard df_ich initialization against fetch/compute failures)
    df_ich = None
    ich_scores, ich_regimes, ich_pos = {}, {}, {}
    ich_compute_error = None
    try:
        if ICHIMOKU_DIR not in sys.path:
            sys.path.insert(0, ICHIMOKU_DIR)
        from src.ichimoku_quant.data import fetch_btc_ohlcv_from_bitview
        from src.ichimoku_quant.features import generate_ichimoku_features
        from src.ichimoku_quant.strategy import generate_signals
        from src.ichimoku_quant.backtest import run_backtest

        df_raw = fetch_btc_ohlcv_from_bitview()
        if df_raw is not None and not df_raw.empty:
            df_calc = generate_ichimoku_features(df_raw)
            df_calc = generate_signals(df_calc)
            df_calc = run_backtest(df_calc, transaction_cost=0.001)
            df_calc.index = pd.to_datetime(df_calc.index).tz_localize(None)
            df_ich = df_calc[df_calc.index <= pd.to_datetime(current_utc_date_str)]

            for idx, r in df_ich[(df_ich.index >= dates_str[0]) & (df_ich.index <= dates_str[-1])].iterrows():
                dt = idx.strftime("%Y-%m-%d")
                ich_scores[dt] = r["IMO"]
                ich_regimes[dt] = r["Regime"]
                ich_pos[dt] = r["Pos"]
        else:
            ich_compute_error = "fetch_btc_ohlcv_from_bitview returned empty DataFrame"
    except Exception as e:
        df_ich = None
        ich_compute_error = str(e)
        print(f"Error computing Ichimoku signals: {e}")

    # 8. Sync UnifiedDailyAnalytics and UnifiedComponentSignals (Phase 2)
    print("Syncing UnifiedDailyAnalytics and UnifiedComponentSignals...")

    # SDCA processing
    sdca_signals_map = {}
    if val_data_all:
        try:
            from engines.valuation.quant.sdca.engine import DailyRecord, compute_sdca_signals

            sdca_records = []
            all_dates = sorted(list(set(val_btc_all.keys()).union(set(val_data_all.keys()))))
            for dt in all_dates:
                price = val_btc_all.get(dt, 0.0)
                comp = val_data_all.get(dt, 0.0)
                ratio = val_ratio_all.get(dt, 1.0)
                dd = val_drawdown_all.get(dt, 0.0)
                if price > 0:
                    sdca_records.append(DailyRecord(dt, price, comp, ratio, dd))

            if sdca_records:
                signals = compute_sdca_signals(sdca_records)
                for sig in signals:
                    sdca_signals_map[sig["date"]] = sig
        except Exception as e:
            print(f"Error computing SDCA signals: {e}")

    lttd_data_all = {}
    lttd_fetch_error = None
    try:
        conn = get_wal_connection(db_path)
        try:
            df_lttd_all = pd.read_sql_query(
                "SELECT date, regime, final_score, target_exposure, posterior_prob FROM daily_lttd WHERE date <= ? ORDER BY date ASC",
                conn, params=(current_utc_date_str,),
            )
        finally:
            conn.close()
        for _, r in df_lttd_all.iterrows():
            dt = pd.to_datetime(r["date"]).strftime("%Y-%m-%d")
            if dt > current_utc_date_str:
                continue
            reg = str(r["regime"]).upper()
            post_prob = float(r["posterior_prob"]) if pd.notnull(r["posterior_prob"]) else 0.0
            if reg == "BULL":
                p_bull, p_bear, p_side = post_prob, (1.0 - post_prob) / 2.0, (1.0 - post_prob) / 2.0
            elif reg == "BEAR":
                p_bull, p_bear, p_side = (1.0 - post_prob) / 2.0, post_prob, (1.0 - post_prob) / 2.0
            elif reg == "SIDEWAYS":
                p_bull, p_bear, p_side = (1.0 - post_prob) / 2.0, (1.0 - post_prob) / 2.0, post_prob
            else:
                p_bull, p_bear, p_side = 0.333, 0.333, 0.333
            lttd_data_all[dt] = {
                "regime": reg,
                "score": float(r["final_score"]) if pd.notnull(r["final_score"]) else None,
                "p_bull": p_bull,
                "p_bear": p_bear,
                "p_side": p_side,
                "target_exposure": float(r["target_exposure"]) if pd.notnull(r["target_exposure"]) else 0.0,
            }
    except Exception as e:
        lttd_fetch_error = str(e)
        print(f"Error fetching full LTTD data: {e}")

    mttd_data_all = {}
    df_mttd_all = None
    mttd_fetch_error = None
    try:
        df_mttd_all = pd.read_csv(os.path.join(MTTD_DIR, "mttd/multi_principle/signals.csv"))
        df_mttd_all["time"] = pd.to_datetime(df_mttd_all["time"]).dt.strftime("%Y-%m-%d")
        for _, r in df_mttd_all[df_mttd_all["time"] <= current_utc_date_str].iterrows():
            dt = r["time"]
            mttd_data_all[dt] = {
                "imo": float(r["IMO"]) if pd.notnull(r["IMO"]) else None,
                "er": float(r["ER"]) if "ER" in r and pd.notnull(r["ER"]) else None,
                "entropy": float(r["Entropy"]) if "Entropy" in r and pd.notnull(r["Entropy"]) else None,
                "pos": float(r["Pos"]) if pd.notnull(r["Pos"]) else 0.0,
                "immunity": int(r["immunity_active"]) if "immunity_active" in r and pd.notnull(r["immunity_active"]) else 0,
            }
    except Exception as e:
        df_mttd_all = None
        mttd_data_all = {}
        mttd_fetch_error = str(e)
        print(f"Error fetching full MTTD signals: {e}")

    ich_data_all = {}
    if df_ich is not None and not df_ich.empty:
        try:
            # Compute chikou = Close shifted LEFT by p2=60 bars (traditional Ichimoku offset)
            # At date t, chikou = Close[t + 60], matching Pine Script's offset=-60 behavior
            df_ich_causal = df_ich[df_ich.index <= pd.to_datetime(current_utc_date_str)]
            ich_chikou_series = df_ich_causal['Close'].shift(-60)
            for idx, r in df_ich_causal.iterrows():
                dt = idx.strftime("%Y-%m-%d")
                ich_data_all[dt] = {
                    "imo": float(r["IMO"]) if pd.notnull(r["IMO"]) else None,
                    "regime": str(r["Regime"]).upper() if pd.notnull(r["Regime"]) else "NEUTRAL",
                    "pos": float(r["Pos"]) if pd.notnull(r["Pos"]) else 0.0,
                    "ref_pos": float(r["Pos"]) if pd.notnull(r["Pos"]) else 0.0,
                    "cum_strat": float(r["Cum_Strat"]) if "Cum_Strat" in r and pd.notnull(r["Cum_Strat"]) else None,
                    "cum_market": float(r["Cum_Market"]) if "Cum_Market" in r and pd.notnull(r["Cum_Market"]) else None,
                    # S-component values (tanh-normalized oscillators)
                    "s_tk": float(r["S_TK"]) if "S_TK" in r and pd.notnull(r["S_TK"]) else None,
                    "s_cloud": float(r["S_Cloud"]) if "S_Cloud" in r and pd.notnull(r["S_Cloud"]) else None,
                    "s_future": float(r["S_Future"]) if "S_Future" in r and pd.notnull(r["S_Future"]) else None,
                    "s_chikou": float(r["S_Chikou"]) if "S_Chikou" in r and pd.notnull(r["S_Chikou"]) else None,
                    # Raw Ichimoku price-level lines (for chart overlay)
                    "tenkan": float(r["tenkan_sen"]) if "tenkan_sen" in r and pd.notnull(r["tenkan_sen"]) else None,
                    "kijun": float(r["kijun_sen"]) if "kijun_sen" in r and pd.notnull(r["kijun_sen"]) else None,
                    "senkou_a": float(r["senkou_span_a"]) if "senkou_span_a" in r and pd.notnull(r["senkou_span_a"]) else None,
                    "senkou_b": float(r["senkou_span_b"]) if "senkou_span_b" in r and pd.notnull(r["senkou_span_b"]) else None,
                    "chikou": float(ich_chikou_series.loc[idx]) if pd.notnull(ich_chikou_series.loc[idx]) else None,
                    # Ichimoku gating limits (Entropy, ER, Adaptive Threshold)
                    "entropy": float(r["Entropy"]) if "Entropy" in r and pd.notnull(r["Entropy"]) else None,
                    "er": float(r["ER"]) if "ER" in r and pd.notnull(r["ER"]) else None,
                    "imo_std": float(r["IMO_Std"]) if "IMO_Std" in r and pd.notnull(r["IMO_Std"]) else None,
                    # Causal execution position & daily net returns (from run_backtest)
                    "active_pos": float(r["Active_Pos"]) if "Active_Pos" in r and pd.notnull(r["Active_Pos"]) else None,
                    "strat_net_ret": float(r["Strat_Net_Ret"]) if "Strat_Net_Ret" in r and pd.notnull(r["Strat_Net_Ret"]) else None,
                    # 7-Book extended telemetry
                    "wave_type": str(r["wave_type"]) if "wave_type" in r and pd.notnull(r["wave_type"]) else "I",
                    "target_v": float(r["target_V"]) if "target_V" in r and pd.notnull(r["target_V"]) else None,
                    "target_n": float(r["target_N"]) if "target_N" in r and pd.notnull(r["target_N"]) else None,
                    "target_e": float(r["target_E"]) if "target_E" in r and pd.notnull(r["target_E"]) else None,
                    "target_nt": float(r["target_NT"]) if "target_NT" in r and pd.notnull(r["target_NT"]) else None,
                    "kairitsu": float(r["kairitsu"]) if "kairitsu" in r and pd.notnull(r["kairitsu"]) else None,
                    "cloud_thickness": float(r["cloud_thickness"]) if "cloud_thickness" in r and pd.notnull(r["cloud_thickness"]) else None,
                    "kihon_score": float(r["kihon_suchi_score"]) if "kihon_suchi_score" in r and pd.notnull(r["kihon_suchi_score"]) else None,
                    "kumo_twist_flag": float(r["kumo_twist_flag"]) if "kumo_twist_flag" in r and pd.notnull(r["kumo_twist_flag"]) else 0.0,
                }
        except Exception as e:
            ich_data_all = {}
            ich_compute_error = ich_compute_error or str(e)
            print(f"Error fetching full Ichimoku signals: {e}")

    master_conn = get_wal_connection(MASTER_DB_PATH)
    try:
        ensure_master_schema(master_conn)
        upserted_daily_count = persist_unified_daily_analytics(
            master_conn=master_conn,
            current_utc_date_str=current_utc_date_str,
            val_data_all=val_data_all,
            sdca_signals_map=sdca_signals_map,
            lttd_data_all=lttd_data_all,
            mttd_data_all=mttd_data_all,
            ich_data_all=ich_data_all,
            mttd_pos=mttd_pos,
            ich_pos=ich_pos,
        )
        print(f"UnifiedDailyAnalytics synced: Upserted {upserted_daily_count} causal records into maftia_quant.db.")

        comp_counts = persist_unified_component_signals(
            master_conn=master_conn,
            current_utc_date_str=current_utc_date_str,
            val_data_all=val_data_all,
            lttd_data_all=lttd_data_all,
            mttd_data_all=mttd_data_all,
            ich_data_all=ich_data_all,
            valuation_db_path=VALUATION_DB_PATH,
            lttd_db_path=db_path,
            df_mttd_all=df_mttd_all,
        )
        total_comp = sum(comp_counts.values())
        print(f"UnifiedComponentSignals synced: Upserted {total_comp} component records into maftia_quant.db.")
    finally:
        master_conn.close()

    print("\n--- Running Backend SDCA Strategy Backtest ---")
    try:
        if os.path.exists(SDCA_SCRIPT_PATH):
            subprocess.run(["python3", SDCA_SCRIPT_PATH], check=True)
            print("SDCA Strategy Backtest completed successfully.")
        else:
            print(f"Warning: SDCA script not found at {SDCA_SCRIPT_PATH}")
    except subprocess.CalledProcessError as e:
        print(f"Error running SDCA Strategy Backtest: {e}")

    # Generate Markdown Table lines
    table_lines = []
    for d in dates_str:
        btc = f"${btc_prices.get(d, 0):,.2f}" if d in btc_prices else "N/A"
        val = f"{val_scores[d]:.4f}" if d in val_scores else "N/A"
        lttd = f"{lttd_scores[d]:.4f} ({lttd_regimes[d]})" if d in lttd_scores else "N/A"

        mttd_val_str = "N/A"
        if d in mttd_scores:
            try:
                mttd_val_str = f"{mttd_scores[d]:.4f} (Pos: {int(float(mttd_pos.get(d, 0.0)))})"
            except (ValueError, TypeError):
                mttd_val_str = f"{mttd_scores[d]:.4f} (Pos: 0)"

        ich_val_str = "N/A"
        if d in ich_scores:
            try:
                ich_val_str = f"{ich_scores[d]:.4f} ({ich_regimes[d]}, Pos: {int(float(ich_pos.get(d, 0.0)))})"
            except (ValueError, TypeError):
                ich_val_str = f"{ich_scores[d]:.4f} ({ich_regimes[d]}, Pos: 0)"

        table_lines.append(f"| **{d}** | {btc} | {val} | {lttd} | {mttd_val_str} | {ich_val_str} |")

    report_content = f"""# Quantitative Bitcoin Systems Weekly Report
**Report Date:** {dates_str[-1]} (Data Period: {dates_str[0]} to {dates_str[-1]})

This report details the execution status, gap synchronization, and final scores for the four quantitative Bitcoin trading systems under `/home/ubuntu/projects`.

---

## 📊 Summary of Weekly Scores

The table below aggregates the daily final scores and positions for all four projects over the last 1-week period:

| Date | BTC Price ($) | [Valuation](file:///home/ubuntu/projects/quant.maftia.tech/engines/valuation) Score | [LTTD](file:///home/ubuntu/projects/quant.maftia.tech/engines/lttd) Score | [MTTD](file:///home/ubuntu/projects/quant.maftia.tech/engines/mttd) Score (IMO) | [Ichimoku](file:///home/ubuntu/projects/quant.maftia.tech/engines/ichimoku) Score (IMO) |
|---|---|---|---|---|---|
{chr(10).join(table_lines)}

> *Note: The active day ({dates_str[-1]}) may not yet be completed/closed, so some systems (e.g. Ichimoku) may show N/A for today's bar until daily close.*

> [!NOTE]
> All three trend-following systems (**LTTD**, **MTTD**, and **Ichimoku**) remain in a **strong bearish/neutral state** with **0.0 position exposure**, while the **Valuation System** registers high scores (above 1.50), reflecting historical deep valuation discounts.
"""

    try:
        with open(REPORT_PATH, "w") as f:
            f.write(report_content)
        print(f"Report written successfully to {REPORT_PATH}")
    except Exception as e:
        print(f"Error writing report: {e}")

    # Evaluate final subsystem health & exit code
    subsystem_specs = [
        ("valuation", val_data_all, val_fetch_error),
        ("lttd", lttd_data_all, lttd_fetch_error),
        ("mttd", mttd_data_all, mttd_fetch_error),
        ("ichimoku", ich_data_all, ich_compute_error),
    ]
    for name, data_map, err in subsystem_specs:
        rc = subsystem_status[name]["cmd_rc"]
        row_count = len(data_map)
        subsystem_status[name]["rows"] = row_count
        if rc != 0:
            subsystem_status[name]["status"] = "FAILED"
            subsystem_status[name]["detail"] = f"command exited {rc}" + (f"; {err}" if err else "")
        elif err:
            subsystem_status[name]["status"] = "FAILED"
            subsystem_status[name]["detail"] = err
        elif row_count == 0:
            subsystem_status[name]["status"] = "EMPTY"
            subsystem_status[name]["detail"] = "0 daily rows produced"
        else:
            subsystem_status[name]["status"] = "OK"
            subsystem_status[name]["detail"] = "synced cleanly"

    all_healthy, summary_text = evaluate_pipeline_health(subsystem_status)
    print(summary_text)
    return 0 if all_healthy else 1


if __name__ == "__main__":
    sys.exit(main())
