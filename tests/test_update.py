from datetime import date, datetime

import pandas as pd
import pytest

import update
from export_rh_option_orders import orders_to_executions
from tradelab.data import fills_from_api, infer_expirations

TZ = "America/New_York"


def _order(oid, side, effect, ts, price, qty, fees="0.08", expiry="2026-03-06", strike="600.0"):
    return {
        "id": oid,
        "chain_symbol": "SPY",
        "created_at": ts,
        "type": "limit",
        "price": str(price),
        "state": "filled",
        "regulatory_fees": fees,
        "contract_fees": "0",
        "pro_trader_fees": "0",
        "legs": [
            {
                "side": side,
                "position_effect": effect,
                "expiration_date": expiry,
                "strike_price": strike,
                "option_type": "call",
                "executions": [
                    {"id": f"{oid}-a", "price": str(price), "quantity": str(qty - 1), "timestamp": ts},
                    {"id": f"{oid}-b", "price": str(price), "quantity": "1", "timestamp": ts},
                ],
            }
        ],
    }


@pytest.fixture
def executions():
    orders = [
        _order("o1", "buy", "open", "2026-03-02T15:00:00Z", 1.50, 2),
        _order("o2", "sell", "close", "2026-03-02T16:00:00Z", 2.00, 2),
        _order("o3", "buy", "open", "2026-03-03T15:00:00Z", 1.00, 2, expiry="2026-03-04", strike="610.0"),
    ]
    return orders_to_executions(orders)


def test_order_fees_split_by_quantity(executions):
    first_order = executions[executions["order_id"] == "o1"]
    assert first_order["fees"].sum() == pytest.approx(0.08)
    assert list(first_order["exec_qty"]) == [1.0, 1.0]


def test_fills_from_api_amounts(executions):
    f = fills_from_api(executions)
    buys = f[f["code"] == "BTO"]
    sells = f[f["code"] == "STC"]
    assert set(f["code"]) == {"BTO", "STC"}
    assert buys["amount"].iloc[0] == pytest.approx(-(1.5 * 100 + 0.04))
    assert sells["amount"].iloc[0] == pytest.approx(2.0 * 100 - 0.04)
    assert f["occ"].iloc[0] == "SPY260306C00600000"
    assert f["row"].is_unique


def test_expiry_inferred_only_after_close(executions):
    f = fills_from_api(executions)
    before, expired = infer_expirations(f, now=pd.Timestamp("2026-03-04 15:00", tz=TZ))
    assert expired == [] and len(before) == len(f)
    after, expired = infer_expirations(f, now=pd.Timestamp("2026-03-04 16:30", tz=TZ))
    assert expired == ["SPY260304C00610000"]
    oexp = after[after["code"] == "OEXP"].iloc[0]
    assert oexp["qty"] == 2 and oexp["price"] == 0 and oexp["exec_time"].hour == 16


def test_last_session():
    ny = pd.Timestamp("2026-11-30 10:00", tz=TZ).tzinfo
    assert update.last_session(datetime(2026, 11, 30, 10, 0, tzinfo=ny)) == date(2026, 11, 27)  # Mon morning
    assert update.last_session(datetime(2026, 11, 30, 17, 0, tzinfo=ny)) == date(2026, 11, 30)  # Mon evening
    assert update.last_session(datetime(2026, 11, 29, 12, 0, tzinfo=ny)) == date(2026, 11, 27)  # Sunday


def _fills():
    return pd.DataFrame(
        {
            "date": ["2026-11-20", "2026-11-24", "2026-11-25"],
            "underlying": ["SPY", "INTC", "QQQ"],
            "occ": ["SPY261120C00600000", "INTC261127C00040000", "QQQ261204C00600000"],
            "code": ["BTO", "BTO", "BTO"],
            "qty": [1.0, 1.0, 1.0],
            "expiry": ["2026-11-20", "2026-11-27", "2026-12-04"],
        }
    )


def test_plan_stock_days_extends_etfs_to_today():
    existing = {s: {date(2026, 11, 20)} for s in ("SPY", "QQQ", "IWM")}
    plan = update.plan_stock_days(_fills(), existing, until=date(2026, 11, 25))
    assert plan["SPY"] == [date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25)]
    assert plan["INTC"] == [date(2026, 11, 24)]  # other tickers: trade days only


def test_plan_option_days_follows_open_positions():
    fills = _fills()
    existing = {"SPY261120C00600000": {date(2026, 11, 20)}}
    todo = update.plan_option_days(fills, existing, {("INTC261127C00040000", "2026-11-24")}, until=date(2026, 11, 27))
    flat = {(d, s) for d, syms in todo.items() for s in syms}
    assert (date(2026, 11, 20), "SPY261120C00600000") not in flat  # already downloaded
    assert (date(2026, 11, 24), "INTC261127C00040000") not in flat  # known to have no bars
    # The QQQ contract is still held, so it is downloaded every day until `until`.
    assert {d for d, s in flat if s == "QQQ261204C00600000"} == {
        date(2026, 11, 25),
        date(2026, 11, 26),
        date(2026, 11, 27),
    }


def test_replay_with_no_bars_on_disk(tmp_path):
    from dashboard import data
    from dashboard.charts import replay_figure

    empty = data.minute_bars(tmp_path, [date(2026, 11, 30)])
    assert empty.empty and isinstance(empty.index, pd.DatetimeIndex)
    episode = pd.Series(
        {
            "entry_time": pd.Timestamp("2026-11-27 10:00", tz=TZ),
            "exit_time": pd.Timestamp("2026-11-30 10:32", tz=TZ),
            "occ": "SPY261204C00600000",
            "underlying": "SPY",
            "avg_entry": 1.0,
        }
    )
    fills = pd.DataFrame({"exec_time": [], "code": [], "price": [], "qty": []})
    replay_figure(episode, fills, empty, empty)  # must not raise
