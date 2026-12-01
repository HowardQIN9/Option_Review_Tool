"""Download 1-minute bars for every option contract I traded (Alpaca, needs ALPACA_API_KEY / ALPACA_API_SECRET).

For each contract, fetches every trading day from its first fill to its last fill (capped at expiry),
so overnight holds are covered too. Option bars are sparse: minutes with no trades have no bar.

Output: data/option_minute/{OCC_SYMBOL}/{YYYY-MM-DD}.csv   (timestamp in America/New_York)
        data/option_minute/contracts.csv                     (contract -> underlying, expiry, type, strike)

Usage:
  python fetch_option_bars.py                 # SPY QQQ IWM
  python fetch_option_bars.py --symbols QQQ
"""
import argparse
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

import pandas as pd
import requests

from tradelab import config as _config  # noqa: F401  (loads ALPACA_* keys from .env)

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "option_minute"
TZ = "America/New_York"
DESC = re.compile(r"^(\S+) (\d+/\d+/\d{4}) (Call|Put) \$([\d,.]+)$")


def get_with_retry(url, **kw):
    """GET that waits and retries on HTTP 429 (Alpaca free plan: 200 requests/min)."""
    import time
    for attempt in range(8):
        r = requests.get(url, **kw)
        if r.status_code != 429:
            r.raise_for_status()
            return r
        time.sleep(min(60, 5 * 2 ** attempt))
    r.raise_for_status()


def occ(root, expiry, cp, strike):
    return f"{root}{expiry:%y%m%d}{cp[0]}{round(strike * 1000):08d}"


def load_contracts(symbols, fills=None):
    """Every contract I traded on these underlyings, with its first and last trade day."""
    if fills is None:
        from tradelab.data import load_fills

        fills = load_fills()[0]
    f = fills[fills["underlying"].isin(symbols) & (fills["code"] != "OEXP")]
    f = f.assign(day=pd.to_datetime(f["date"]).dt.date, expiry=pd.to_datetime(f["expiry"]).dt.date)
    t = f.rename(columns={"occ": "symbol"})
    return t.groupby(["symbol", "underlying", "expiry", "type", "strike"]).day.agg(["min", "max"]).reset_index()


def save_day(bars_by_symbol, symbols, day):
    """Write one CSV per contract for `day`; returns the contracts that had no bars."""
    empty = []
    for s in symbols:
        b = bars_by_symbol.get(s)
        if not b:
            empty.append(s)
            continue
        d = pd.DataFrame(b).rename(columns={"t": "timestamp", "o": "open", "h": "high", "l": "low",
                                            "c": "close", "v": "volume", "n": "trades", "vw": "vwap"})
        d["timestamp"] = pd.to_datetime(d["timestamp"], utc=True).dt.tz_convert(TZ)
        (OUT / s).mkdir(parents=True, exist_ok=True)
        d[["timestamp", "open", "high", "low", "close", "volume", "trades", "vwap"]].to_csv(
            OUT / s / f"{day}.csv", index=False)
    return empty


def fetch_day(symbols, day, headers):
    bars, token = defaultdict(list), None
    while True:
        p = {"symbols": ",".join(symbols), "timeframe": "1Min", "start": f"{day}T13:00:00Z",
             "end": f"{day}T21:30:00Z", "limit": 10000}
        if token:
            p["page_token"] = token
        r = get_with_retry("https://data.alpaca.markets/v1beta1/options/bars", params=p,
                           headers=headers, timeout=60)
        j = r.json()
        for s, b in (j.get("bars") or {}).items():
            bars[s] += b
        token = j.get("next_page_token")
        if not token:
            return bars


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["SPY", "QQQ", "IWM"])
    a = ap.parse_args()
    key, sec = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_API_SECRET")
    if not key or not sec:
        sys.exit("set ALPACA_API_KEY and ALPACA_API_SECRET")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec}

    c = load_contracts(a.symbols).rename(columns={"min": "first_trade", "max": "last_trade"})
    OUT.mkdir(parents=True, exist_ok=True)
    c.to_csv(OUT / "contracts.csv", index=False)

    todo = defaultdict(list)  # day -> contracts still missing a file
    for r in c.itertuples():
        for d in pd.bdate_range(r.first_trade, min(r.last_trade, r.expiry)).date:
            if not (OUT / r.symbol / f"{d}.csv").exists():
                todo[d].append(r.symbol)

    empty = []
    for day in sorted(todo):
        syms = todo[day]
        got = {}
        for i in range(0, len(syms), 100):
            got.update(fetch_day(syms[i:i + 100], day, headers))
        missing = save_day(got, syms, day)
        empty += [(s, day) for s in missing]
        print(f"{day}: {len(syms) - len(missing)}/{len(syms)} contracts")
    print(f"\n{len(c)} contracts; {len(empty)} contract-days with no bars")
    for s, d in empty:
        print(f"  {s} {d}")


if __name__ == "__main__":
    main()
