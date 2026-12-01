"""Export my Robinhood option orders with exact execution timestamps and fees (read-only).

Run it yourself in a terminal the first time (and whenever the login expires); it asks for
username / password / 2FA interactively. robin_stocks caches the login token in ~/.tokens, so
later runs -- including `python update.py` -- reuse it without asking.
It only READS order history; it never places, changes or cancels anything.

Output:
  data/rh_option_orders_raw.json   full API response (kept locally, contains account details)
  data/rh_option_executions.csv    one row per execution, timestamps in America/New_York

Usage:
  python export_rh_option_orders.py              # log in if needed, download, convert
  python export_rh_option_orders.py --from-raw   # re-convert the saved JSON, no network
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent
OUT = ROOT / "data"
RAW_JSON = OUT / "rh_option_orders_raw.json"
EXEC_CSV = OUT / "rh_option_executions.csv"
START = "2026-01-01"
TZ = "America/New_York"
FEE_FIELDS = ("regulatory_fees", "contract_fees", "pro_trader_fees")


class LoginRequired(RuntimeError):
    """The cached Robinhood login is missing or expired and no one is there to type the password."""


def _num(value: object) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def orders_to_executions(orders: list[dict], instrument: Callable[[str], dict] | None = None) -> pd.DataFrame:
    """One row per execution. Order-level fees are split across executions in proportion to quantity."""
    rows = []
    for o in orders:
        order_fees = sum(_num(o.get(k)) for k in FEE_FIELDS)
        legs = o.get("legs", [])
        executions = [(leg, ex) for leg in legs for ex in leg.get("executions", [])]
        total_qty = sum(_num(ex.get("quantity")) for _, ex in executions)
        for leg, ex in executions:
            ins = leg if leg.get("strike_price") or instrument is None else instrument(leg["option"])
            qty = _num(ex.get("quantity"))
            rows.append(
                {
                    "order_id": o["id"],
                    "exec_id": ex.get("id"),
                    "symbol": o.get("chain_symbol"),
                    "expiry": ins.get("expiration_date"),
                    "type": (ins.get("option_type") or ins.get("type") or "").capitalize(),
                    "strike": _num(ins.get("strike_price")),
                    "side": leg.get("side"),
                    "position_effect": leg.get("position_effect"),
                    "exec_time": ex.get("timestamp"),
                    "exec_price": _num(ex.get("price")),
                    "exec_qty": qty,
                    "fees": round(order_fees * qty / total_qty, 4) if total_qty else 0.0,
                    "order_created": o.get("created_at"),
                    "order_type": o.get("type"),
                    "limit_price": o.get("price"),
                    "order_state": o.get("state"),
                }
            )
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    for c in ["exec_time", "order_created"]:
        df[c] = pd.to_datetime(df[c], utc=True, format="ISO8601").dt.tz_convert(TZ)
    return df.sort_values(["exec_time", "exec_id"]).reset_index(drop=True)


def login(interactive: bool) -> None:
    """Reuse the cached token; prompt for credentials only when `interactive`."""
    import robin_stocks.robinhood as rh

    token = Path.home() / ".tokens" / "robinhood.pickle"
    if not interactive and not token.exists():
        raise LoginRequired("no saved Robinhood login")
    try:
        result = rh.login()
    except EOFError as exc:  # the cached token expired and robin_stocks tried to prompt
        raise LoginRequired("saved Robinhood login has expired") from exc
    if not result:
        raise LoginRequired("Robinhood login failed")


def download(interactive: bool = True) -> pd.DataFrame:
    """Log in, download all option orders since START, save the raw JSON and the executions CSV."""
    import robin_stocks.robinhood as rh

    login(interactive)
    orders = rh.orders.get_all_option_orders(start_date=START)
    cache: dict[str, dict] = {}

    def instrument(url: str) -> dict:
        if url not in cache:
            cache[url] = rh.helper.request_get(url) or {}
        return cache[url]

    OUT.mkdir(exist_ok=True)
    RAW_JSON.write_text(json.dumps(orders, indent=1, default=str), encoding="utf-8")
    df = orders_to_executions(orders, instrument)
    df.to_csv(EXEC_CSV, index=False)
    return df


def convert_saved() -> pd.DataFrame:
    df = orders_to_executions(json.loads(RAW_JSON.read_text(encoding="utf-8")))
    df.to_csv(EXEC_CSV, index=False)
    return df


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-raw", action="store_true", help="re-convert data/rh_option_orders_raw.json offline")
    args = ap.parse_args()
    df = convert_saved() if args.from_raw else download(interactive=True)
    if df.empty:
        print("no executions found")
        return
    print(
        f"{df.order_id.nunique()} orders, {len(df)} executions "
        f"({df.exec_time.min():%Y-%m-%d} .. {df.exec_time.max():%Y-%m-%d}) -> {EXEC_CSV.relative_to(ROOT)}"
    )


if __name__ == "__main__":
    main()
