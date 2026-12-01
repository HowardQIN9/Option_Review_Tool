"""Bring everything up to date in one go: trades, market data, analysis.

    python update.py

Steps
  1. Robinhood: download option orders with the saved login (read-only). If the login has expired,
     this step is skipped with a message: run `python export_rh_option_orders.py` in a terminal once.
  2. Alpaca: download the missing 1-minute bars up to the last completed session
     (SPY/QQQ/IWM every trading day; other tickers and option contracts only where needed).
  3. Analysis: re-run run_analysis.py and period_analysis.py into a temporary folder and swap it
     into output/ only if both succeed, so a failure never leaves half-written results.

Progress lines start with "[n/3]" so the dashboard can show them. Exit code 0 = all steps succeeded,
1 = the analysis failed (old results kept), 2 = finished but a data step was skipped.
Alpaca keys are read from the environment or from .env (see .env.example).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

from tradelab import config  # loads .env
from tradelab.data import load_fills

ROOT = Path(__file__).resolve().parent
STATUS_FILE = config.DATA / "last_update.json"
EMPTY_OPTION_DAYS = config.OPT_MIN / "_no_trades.json"  # contract-days Alpaca has no bars for; not retried
TZ = config.TZ
SESSION_DONE = time(16, 20)  # Alpaca's free feed is delayed ~15 min, so wait a little after the close


def log(step: int, message: str) -> None:
    print(f"[{step}/3] {message}", flush=True)


def last_session(now: datetime) -> date:
    """Last weekday whose regular session has finished (holidays are simply skipped later)."""
    day = now.date() if now.time() >= SESSION_DONE else now.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


# ---------------------------------------------------------------- planning (pure, unit-tested)


def plan_stock_days(fills: pd.DataFrame, existing: dict[str, set[date]], until: date) -> dict[str, list[date]]:
    """Missing stock-bar days: every weekday for the index ETFs, trade days for everything else."""
    plan: dict[str, list[date]] = {}
    for sym in config.INDEX_ETFS:
        have = existing.get(sym, set())
        start = max(have) + timedelta(days=1) if have else pd.Timestamp(fills["date"].min()).date()
        plan[sym] = [d for d in pd.bdate_range(start, until).date if d not in have]
    trades = fills[(fills["code"] != "OEXP") & ~fills["underlying"].isin(config.INDEX_ETFS)]
    for sym, g in trades.groupby("underlying"):
        days = {pd.Timestamp(d).date() for d in g["date"]}
        missing = sorted(d for d in days if d <= until and d not in existing.get(sym, set()))
        if missing:
            plan[sym] = missing
    return {s: d for s, d in plan.items() if d}


def plan_option_days(
    fills: pd.DataFrame, existing: dict[str, set[date]], no_trades: set[tuple[str, str]], until: date
) -> dict[date, list[str]]:
    """Missing option-bar days per contract: from its first trade to its last (or today, if still held)."""
    sign = fills["code"].map({"BTO": 1, "BTC": 1, "STC": -1, "STO": -1, "OEXP": -1})
    held = fills.assign(s=fills["qty"] * sign).groupby("occ")["s"].sum() > 1e-9
    trades = fills[fills["code"] != "OEXP"]
    todo: dict[date, list[str]] = defaultdict(list)
    for occ, g in trades.groupby("occ"):
        first = pd.Timestamp(g["date"].min()).date()
        last = until if held.get(occ, False) else pd.Timestamp(g["date"].max()).date()
        expiry = pd.Timestamp(g["expiry"].iloc[0]).date()
        for d in pd.bdate_range(first, min(last, expiry, until)).date:
            if d not in existing.get(occ, set()) and (occ, d.isoformat()) not in no_trades:
                todo[d].append(occ)
    return dict(sorted(todo.items()))


def existing_days(directory: Path) -> dict[str, set[date]]:
    if not directory.exists():
        return {}
    return {p.name: {date.fromisoformat(f.stem) for f in p.glob("*.csv")} for p in directory.iterdir() if p.is_dir()}


# ---------------------------------------------------------------- steps


def update_trades() -> bool:
    from export_rh_option_orders import LoginRequired, download

    log(1, "Robinhood: downloading option orders (read-only)…")
    try:
        df = download(interactive=False)
    except LoginRequired as exc:
        log(1, f"SKIPPED: {exc}. Run `python export_rh_option_orders.py` in a terminal to log in, then update again.")
        return False
    except Exception as exc:  # network, API changes…
        log(1, f"SKIPPED: Robinhood download failed ({exc}). Using the trades already on disk.")
        return False
    log(1, f"Robinhood: {len(df)} executions, latest {df['exec_time'].max():%Y-%m-%d %H:%M}")
    return True


def update_market_data(fills: pd.DataFrame, until: date) -> bool:
    import fetch_minute_bars as stocks
    import fetch_option_bars as options

    key, secret = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_API_SECRET")
    if not key or not secret:
        log(2, "SKIPPED: Alpaca key not found. Put ALPACA_API_KEY and ALPACA_API_SECRET in .env.")
        return False

    ok = True
    plan = plan_stock_days(fills, existing_days(config.STOCK_MIN), until)
    total = sum(len(d) for d in plan.values())
    log(2, f"Alpaca: {total} stock-days to download, up to {until}")
    for sym, days in plan.items():
        (config.STOCK_MIN / sym).mkdir(parents=True, exist_ok=True)
        for day in days:
            try:
                bars = stocks.fetch_alpaca(sym, day)
            except Exception as exc:
                log(2, f"  {sym} {day}: ERROR {exc}")
                ok = False
                continue
            if bars.empty:
                continue  # market holiday
            bars.index.name = "timestamp"
            bars.to_csv(config.STOCK_MIN / sym / f"{day}.csv")
        log(2, f"  {sym}: {len(days)} day(s)")

    no_trades = set()
    if EMPTY_OPTION_DAYS.exists():
        no_trades = {tuple(x) for x in json.loads(EMPTY_OPTION_DAYS.read_text(encoding="utf-8"))}
    todo = plan_option_days(fills, existing_days(config.OPT_MIN), no_trades, until)
    log(2, f"Alpaca: {sum(len(s) for s in todo.values())} option contract-days to download")
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    for day, syms in todo.items():
        try:
            got: dict = {}
            for i in range(0, len(syms), 100):
                got.update(options.fetch_day(syms[i : i + 100], day, headers))
        except Exception as exc:
            log(2, f"  options {day}: ERROR {exc}")
            ok = False
            continue
        missing = options.save_day(got, syms, day)
        no_trades |= {(s, day.isoformat()) for s in missing}
        log(2, f"  options {day}: {len(syms) - len(missing)}/{len(syms)} contracts")
    config.OPT_MIN.mkdir(parents=True, exist_ok=True)
    EMPTY_OPTION_DAYS.write_text(json.dumps(sorted(no_trades)), encoding="utf-8")
    return ok


def run_analysis() -> bool:
    out, tmp, old = config.ROOT / "output", config.ROOT / "output_new", config.ROOT / "output_old"
    shutil.rmtree(tmp, ignore_errors=True)
    env = {**os.environ, "TRADELAB_OUT": str(tmp), "PYTHONIOENCODING": "utf-8"}
    for script in ("run_analysis.py", "period_analysis.py"):
        log(3, f"running {script}…")
        result = subprocess.run(
            [sys.executable, str(ROOT / script)], env=env, cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
        )
        if result.returncode != 0:
            log(3, f"FAILED: {script}; previous results kept.\n{result.stderr[-2000:]}")
            shutil.rmtree(tmp, ignore_errors=True)
            return False
    # Keep hand-written files the scripts do not regenerate (e.g. report.md), as static snapshots.
    if out.exists():
        for f in out.rglob("*"):
            target = tmp / f.relative_to(out)
            if f.is_file() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
    shutil.rmtree(old, ignore_errors=True)
    if out.exists():
        out.rename(old)
    tmp.rename(out)
    shutil.rmtree(old, ignore_errors=True)
    log(3, "analysis updated")
    return True


def main() -> int:
    now = pd.Timestamp.now(tz=TZ).to_pydatetime()
    until = last_session(now)
    trades_ok = update_trades()

    fills, _, _ = load_fills()
    market_ok = update_market_data(fills, until)
    analysis_ok = run_analysis()

    status = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "trades_through": str(fills["date"].max()),
        "market_through": max((max(d) for d in existing_days(config.STOCK_MIN).values() if d), default=None),
        "steps": {"trades": trades_ok, "market_data": market_ok, "analysis": analysis_ok},
    }
    status["market_through"] = str(status["market_through"]) if status["market_through"] else None
    STATUS_FILE.write_text(json.dumps(status, indent=2), encoding="utf-8")
    print(f"DONE trades through {status['trades_through']}, market data through {status['market_through']}")
    if not analysis_ok:
        return 1
    return 0 if trades_ok and market_ok else 2


if __name__ == "__main__":
    sys.exit(main())
