import datetime
import sqlite3
from unittest import mock

import pandas as pd
import pytest
import requests

from src.ichimoku_quant import data as data_mod
from src.ichimoku_quant.data import (
    BITVIEW_PRICE_OHLC_URL,
    fetch_btc_ohlcv_from_bitview,
    fetch_btc_ohlcv_from_master_ohlcv,
    parse_bitview_price_ohlc,
)


def _payload(n_days: int, last_row=None):
    """price_ohlc/day1 style payload: zeros for genesis, then a few USD rows."""
    rows = [[0, 0, 0, 0]] * 3 + [[0.07, 0.07, 0.06, 0.07]] * (n_days - 3)
    if last_row is not None:
        rows[-1] = last_row
    return rows


def test_endpoint_is_price_ohlc_not_cents():
    assert BITVIEW_PRICE_OHLC_URL == "https://bitview.space/api/series/price_ohlc/day1/data"
    assert "cents" not in BITVIEW_PRICE_OHLC_URL


def test_usd_parsing_has_no_divide_by_100():
    data = _payload(10, last_row=[53275.72, 53275.72, 52564.24, 52564.24])
    df = parse_bitview_price_ohlc(data)
    last = df.iloc[-1]
    assert last['Open'] == 53275.72
    assert last['High'] == 53275.72
    assert last['Low'] == 52564.24
    assert last['Close'] == 52564.24
    # first non-zero genesis-era bar stays 0.07 (not 0.0007)
    assert df.iloc[0]['Close'] == 0.07


def test_date_anchoring_2009_01_01_utc():
    data = _payload(10)
    df = parse_bitview_price_ohlc(data)
    # Rows 0-2 are zero-close and skipped; row 3 is 2009-01-04
    assert df.index[0] == pd.Timestamp("2009-01-04", tz="UTC")
    assert df.index[-1] == pd.Timestamp("2009-01-10", tz="UTC")
    assert str(df.index.tz) == "UTC"


def test_zero_close_rows_skipped():
    data = [[0, 0, 0, 0], [0.0, 0.0, 0.0, 0.0], [1.0, 2.0, 0.5, 0.0], [1.0, 2.0, 0.5, 1.5]]
    df = parse_bitview_price_ohlc(data)
    assert len(df) == 1
    assert df.index[0] == pd.Timestamp("2009-01-04", tz="UTC")
    assert df.iloc[0]['Close'] == 1.5


def test_none_entries_and_malformed_rows_handled():
    data = [
        None,
        [None, None, None, None],
        [1.0, None, 0.5, 1.0],
        [1.0, 2.0],
        "garbage",
        [1.0, 2.0, 0.5, float("nan")],
        [1.0, 2.0, 0.5, float("inf")],
        [-1.0, 2.0, 0.5, 1.0],        # non-positive open filtered
        [2.0, 3.0, 1.0, 2.5],         # only valid row, index 8
    ]
    df = parse_bitview_price_ohlc(data)
    assert len(df) == 1
    assert df.index[0] == pd.Timestamp("2009-01-09", tz="UTC")
    assert df.iloc[0]['Close'] == 2.5


def test_start_date_filter():
    data = _payload(30)
    df = parse_bitview_price_ohlc(data, start_date="2009-01-20")
    assert df.index.min() == pd.Timestamp("2009-01-20", tz="UTC")


def test_empty_or_all_zero_payload_raises():
    with pytest.raises(ValueError):
        parse_bitview_price_ohlc([])
    with pytest.raises(ValueError):
        parse_bitview_price_ohlc({"error": "series_not_found"})
    with pytest.raises(ValueError):
        parse_bitview_price_ohlc([[0, 0, 0, 0]] * 5)


def test_future_dated_rows_dropped_causal_filter():
    today = datetime.datetime.now(datetime.timezone.utc).date()
    n_to_today = (today - datetime.date(2009, 1, 1)).days + 1
    data = [[1.0, 2.0, 0.5, 1.5]] * (n_to_today + 5)  # 5 future bars
    df = parse_bitview_price_ohlc(data)
    assert df.index.max() == pd.Timestamp(today, tz="UTC")
    assert len(df) == n_to_today


def _fake_response(payload, status=200):
    resp = mock.Mock()
    resp.status_code = status
    resp.json.return_value = payload
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_fetch_uses_price_ohlc_url_and_timeout():
    payload = _payload(10, last_row=[53275.72, 53275.72, 52564.24, 52564.24])
    with mock.patch.object(data_mod.requests, "get", return_value=_fake_response(payload)) as get:
        df = fetch_btc_ohlcv_from_bitview()
    assert get.call_args.args[0] == BITVIEW_PRICE_OHLC_URL
    assert get.call_args.kwargs["timeout"]
    assert df.iloc[-1]['Close'] == 52564.24


def test_retry_then_success(monkeypatch):
    monkeypatch.setattr(data_mod.time, "sleep", lambda s: None)
    payload = _payload(10)
    side_effects = [requests.ConnectionError("boom"), _fake_response(payload, 503), _fake_response(payload)]
    with mock.patch.object(data_mod.requests, "get", side_effect=side_effects) as get:
        df = fetch_btc_ohlcv_from_bitview(allow_master_fallback=False)
    assert get.call_count == 3
    assert len(df) == 7


def _make_master_db(path, dates_closes):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE master_ohlcv (date TEXT PRIMARY KEY, open REAL NOT NULL, high REAL NOT NULL, "
        "low REAL NOT NULL, close REAL NOT NULL, volume REAL, source TEXT, fetched_at TEXT)"
    )
    for d, c in dates_closes:
        conn.execute(
            "INSERT INTO master_ohlcv (date, open, high, low, close, volume, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (d, c, c * 1.01, c * 0.99, c, 1.0, "lttd_sync"),
        )
    conn.commit()
    conn.close()


def test_master_ohlcv_fallback_when_bitview_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(data_mod.time, "sleep", lambda s: None)
    db = str(tmp_path / "maftia_quant.db")
    future = (datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=3)).isoformat()
    _make_master_db(db, [("2014-03-10", 628.1), ("2014-03-11", 635.7), (future, 99999.0)])

    with mock.patch.object(data_mod.requests, "get", return_value=_fake_response({"error": "x"}, 404)) as get:
        df = fetch_btc_ohlcv_from_bitview(master_db_path=db)

    assert get.call_count == data_mod.BITVIEW_MAX_ATTEMPTS
    assert list(df.columns) == ["Open", "High", "Low", "Close"]
    assert df.index[0] == pd.Timestamp("2014-03-10", tz="UTC")
    assert df.iloc[0]['Close'] == 628.1  # USD, unscaled
    assert pd.Timestamp(future, tz="UTC") not in df.index  # t-1 / no future rows
    err = capsys.readouterr().err
    assert "2014-03-10" in err and "2010-08-16" in err and "falling back" in err


def test_fallback_disabled_propagates_error(monkeypatch):
    monkeypatch.setattr(data_mod.time, "sleep", lambda s: None)
    with mock.patch.object(data_mod.requests, "get", return_value=_fake_response({}, 404)):
        with pytest.raises(RuntimeError):
            fetch_btc_ohlcv_from_bitview(allow_master_fallback=False)


def test_fallback_failure_reports_both_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(data_mod.time, "sleep", lambda s: None)
    missing = str(tmp_path / "nope.db")
    with mock.patch.object(data_mod.requests, "get", side_effect=requests.ConnectionError("down")):
        with pytest.raises(RuntimeError, match="master_ohlcv fallback failed"):
            fetch_btc_ohlcv_from_bitview(master_db_path=missing)


def test_master_loader_start_date_and_param_sql(tmp_path):
    db = str(tmp_path / "m.db")
    _make_master_db(db, [("2014-03-10", 600.0), ("2015-01-01", 300.0), ("2016-01-01", 430.0)])
    df = fetch_btc_ohlcv_from_master_ohlcv(start_date="2015-01-01", db_path=db)
    assert df.index.min() == pd.Timestamp("2015-01-01", tz="UTC")
    assert len(df) == 2
    # WAL mode enabled by db_connector.get_wal_connection
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    conn.close()


def test_master_loader_env_override(tmp_path, monkeypatch):
    db = str(tmp_path / "env.db")
    _make_master_db(db, [("2020-01-01", 7000.0)])
    monkeypatch.setenv("MAFTIA_QUANT_DB", db)
    df = fetch_btc_ohlcv_from_master_ohlcv(start_date="2019-01-01")
    assert df.iloc[0]['Close'] == 7000.0
