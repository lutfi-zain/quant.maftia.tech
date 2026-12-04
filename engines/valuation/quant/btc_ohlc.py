import requests
from datetime import datetime, timedelta
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))
from database.db import init_db, insert_ohlc, insert_ohlc_batch, get_latest_ohlc_date

BITVIEW_OHLC_URL = "https://bitview.space/api/series/price_ohlc/day1/data"


def parse_price_ohlc_rows(data: list) -> list[dict]:
    """
    Parses a bitview.space `price_ohlc` day1 payload into OHLC dicts.

    The `price_ohlc` series is already denominated in USD floats (the former
    `price_ohlc_cents` series was renamed and re-denominated), so values are
    taken as-is: NO `/ 100.0` conversion. Day index 0 is 2009-01-01 (UTC).
    Genesis rows with a zero/None close and malformed rows are skipped.
    """
    start_date = datetime(2009, 1, 1)
    results = []

    for i, row in enumerate(data):
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            continue
        if any(v is None for v in row):
            continue
        o, h, l, c = (float(v) for v in row)
        # Skip days with 0 data (early days)
        if c == 0:
            continue

        current_date = start_date + timedelta(days=i)
        results.append({
            "date": current_date.strftime("%Y-%m-%dT00:00:00Z"),
            "open": o,
            "high": h,
            "low": l,
            "close": c
        })

    return results


def fetch_bitview_ohlc():
    """
    Fetch OHLC data (USD) from bitview.space API.
    """
    print(f"Fetching OHLC data from {BITVIEW_OHLC_URL}...")
    resp = requests.get(BITVIEW_OHLC_URL, timeout=30)
    resp.raise_for_status()
    return parse_price_ohlc_rows(resp.json())

def run_pipeline(db_path: str = "database/metrics.db", full_rebuild: bool = False):
    init_db(db_path=db_path)
    data = fetch_bitview_ohlc()
    
    latest_date = None
    if not full_rebuild:
        latest_date = get_latest_ohlc_date(db_path=db_path)
        
    if latest_date:
        # Filter for newer rows
        data = [row for row in data if row['date'] > latest_date]
        
    inserted = insert_ohlc_batch(data, db_path=db_path)
    print(f"BTC OHLC pipeline executed successfully. Inserted {inserted} rows (rebuild={full_rebuild}).")
    return inserted

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Run BTC OHLC ingestion pipeline")
    parser.add_argument("--rebuild", action="store_true", help="Trigger a full historical rebuild")
    parser.add_argument("--db-path", default="database/metrics.db", help="Path to SQLite database file")
    args = parser.parse_args()
    
    run_pipeline(db_path=args.db_path, full_rebuild=args.rebuild)

