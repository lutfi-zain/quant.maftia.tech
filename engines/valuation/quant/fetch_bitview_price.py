import requests
from datetime import datetime, timedelta

BITVIEW_OHLC_URL = "https://bitview.space/api/series/price_ohlc/day1/data"


def fetch_ohlc():
    resp = requests.get(BITVIEW_OHLC_URL, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    # day1 index 0 == 2009-01-01 (UTC)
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

        # price_ohlc is already denominated in USD (NOT cents) -- no scaling
        results.append({
            "date": current_date.strftime("%Y-%m-%dT00:00:00Z"),
            "open": o,
            "high": h,
            "low": l,
            "close": c
        })

    print(f"Fetched {len(results)} days of OHLC data.")
    print("Latest:", results[-1])
    return results

if __name__ == "__main__":
    fetch_ohlc()
