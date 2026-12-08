"""Trading outside regular hours (23/5): the parts of the trading week, when a dip bot with extended_hours checks, what
it trades then and how (limit orders on that part of the day's prices), the scheduler, and the Alpaca adapter's feeds
and orders (httpx.MockTransport: no network, no real orders)."""

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest
from conftest import FakeBroker, at, make_bot
from sqlalchemy import select

from app import dip, rotation, scheduler, trader
from app.brokers import BrokerError
from app.brokers import alpaca
from app.brokers.alpaca import AlpacaBroker, extended_hours
from app.market import hours_at
from app.models import DIP, Event, Holding, Order, WatchItem

NY = ZoneInfo("America/New_York")
QUOTES = {"A": 103.0, "B": 50.0, "C": 20.0}
# Monday June 2 2025, 9:45-16:00 New York: A at 110 all day, B at 50; FALL: by 11:00 A fell to 103
DAY = pd.DataFrame({"A": [110.0] * 26, "B": [50.0] * 26, "C": [20.0] * 26},
                   index=pd.date_range("2025-06-02 09:45", periods=26, freq="15min", tz=NY))
FALL = DAY.iloc[:6].assign(A=[110.0] * 5 + [103.0])
OVERNIGHT = at(1, 15, day=3)  # Monday 21:15 New York: Tuesday's overnight session
PRE = at(8, 15, day=3)  # Tuesday 4:15 New York
AFTER = at(20, 15)  # Monday 16:15 New York


def ny(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=NY)


def feed(df):
    return lambda symbols, interval, start: df.reindex(columns=symbols)


def no_news(*a):
    raise AssertionError("asked the news while it is off")


def make_dip(session, symbols=("A", "B"), **kw):
    bot = make_bot(session, **{
        "symbol": "DIP", "strategy": DIP, "broker": "alpaca-paper", "extended_hours": True, "interval": "15m",
        "drop_pct": 0.05, "lookback": 1, "lookback_unit": "hours", "drop_from": "high", "target_mode": "reference",
        "rise_pct": 0.05, "stop_pct": 0.05, "max_positions": 2, "max_hold_days": 0, "news": False, "trend_filter": False,
        "rebound": False, "universe": list(symbols), "benchmark_prices": {s: QUOTES[s] for s in symbols},
        "benchmark_price": 10_000.0, "last_price": 10_000.0, **kw})
    for s in symbols:
        session.add(WatchItem(bot_id=bot.id, symbol=s, status="watching"))
    session.commit()
    return bot


def check(session, bot, broker, now, hours, kind="scheduled", df=DAY):
    return dip.check(session, bot, broker, now, kind, bars_fn=feed(df), news_fn=no_news, hours=hours)


def item(session, bot, symbol) -> WatchItem:
    return session.scalar(select(WatchItem).where(WatchItem.bot_id == bot.id, WatchItem.symbol == symbol))


@pytest.fixture(autouse=True)
def reset_pacing():
    scheduler._last_watch.clear()
    scheduler._retry_after.clear()
    scheduler._last_error.clear()


# --- The trading week ------------------------------------------------------------------------------------

@pytest.mark.parametrize("moment, expected", [
    ("2026-12-06 19:59", None),  # Sunday evening: nothing yet
    ("2026-12-06 20:00", ("overnight", date(2026, 12, 7))),  # the week starts: Monday's overnight session
    ("2026-12-07 03:59", ("overnight", date(2026, 12, 7))),
    ("2026-12-07 04:00", ("pre", date(2026, 12, 7))),
    ("2026-12-07 09:30", ("regular", date(2026, 12, 7))),
    ("2026-12-07 16:00", ("after", date(2026, 12, 7))),
    ("2026-12-07 19:59", ("after", date(2026, 12, 7))),
    ("2026-12-07 20:00", ("overnight", date(2026, 12, 8))),  # belongs to the next trading day
    ("2026-12-11 20:00", None),  # Friday evening: the week is over
    ("2026-12-12 10:00", None),  # Saturday
    ("2026-11-25 20:00", None),  # the evening before Thanksgiving: no session that night
    ("2026-11-26 20:00", ("overnight", date(2026, 11, 27))),  # Thanksgiving evening: the half day's overnight
    ("2026-11-27 16:59", ("after", date(2026, 11, 27))),  # after a 13:00 close: after-hours to 17:00
    ("2026-11-27 17:00", None),
    ("2026-12-24 20:00", None),  # Christmas Eve: no session on the 25th
])
def test_the_trading_week_has_four_parts(moment, expected):
    assert hours_at(ny(moment)) == expected


# --- When a dip bot checks -----------------------------------------------------------------------------------

def test_an_extended_bot_checks_around_the_clock_and_the_others_only_in_regular_hours(session):
    ext, regular = make_dip(session), make_dip(session, extended_hours=None)
    simulator = make_dip(session, broker="paper")  # the built-in simulator has no such hours
    assert dip.check_moment(ext, OVERNIGHT) == OVERNIGHT
    assert dip.check_moment(ext, PRE + timedelta(minutes=5)) == PRE
    assert dip.check_moment(ext, AFTER + timedelta(minutes=14)) == AFTER
    assert dip.check_moment(ext, at(15, 5)) == at(15, 0)  # regular hours: as before
    for other in (regular, simulator):
        assert [dip.check_moment(other, t) for t in (OVERNIGHT, PRE, AFTER)] == [None] * 3
        assert dip.check_moment(other, at(15, 5)) == at(15, 0)
    assert dip.next_check_at(ext, at(20, 5)) == AFTER  # 16:05: the after-hours' first check
    assert dip.next_check_at(regular, at(20, 5)) == at(13, 45, day=3)  # tomorrow's first bar
    ext.last_decision_at = at(23, 45)  # checked at 19:45, the after-hours' last
    assert dip.next_check_at(ext, at(23, 50)) == at(0, 15, day=3)  # 19:50: the overnight session's first (20:15)


def test_outside_regular_hours_a_check_is_15_to_60_minutes_apart(session):
    five = make_dip(session, interval="5m")
    daily = make_dip(session, interval="1d", lookback=5, lookback_unit="days")
    assert dip.check_moment(five, OVERNIGHT + timedelta(minutes=10)) == OVERNIGHT  # not every 5 minutes
    assert dip.check_moment(daily, OVERNIGHT) == at(1, 0, day=3)  # hourly: 21:00
    assert dip.check_moment(daily, at(19, 35)) == at(19, 30)  # regular hours: still once, at 15:30


# --- What it trades then ----------------------------------------------------------------------------------

def test_overnight_a_fall_is_bought_with_a_limit_order_on_the_overnight_price(session):
    bot = make_dip(session)
    broker = FakeBroker(now=OVERNIGHT, prices=QUOTES)
    d = check(session, bot, broker, OVERNIGHT, "overnight")
    assert broker.sent == [("BUY", "A", 48)] and broker.limits == [104.03]  # 1% over $103; $5,000 / $104.03
    order = session.scalar(select(Order))
    assert (order.order_type, order.limit_price, order.reference_price) == ("limit", 104.03, 110.0)
    assert d.steps[1] == "Overnight: limit orders 1% past the price"
    a = item(session, bot, "A")
    assert a.reference_price == 110.0 and a.last_price == 103.0  # the reference: the day's bars, all closed by now
    assert d.session_date == date(2025, 6, 3) and bot.last_decision_at == OVERNIGHT  # Tuesday's session


def test_before_the_open_the_late_prices_get_their_delay_and_a_wider_limit(session):
    bot = make_dip(session)
    broker = FakeBroker(now=PRE, quote_at=PRE - timedelta(minutes=30), prices=QUOTES)
    broker.delay = 15  # the free SIP prices: 15 minutes late on purpose
    check(session, bot, broker, PRE, "pre")
    assert broker.sent == [("BUY", "A", 47)] and broker.limits == [105.06]  # 2% over $103
    stale = make_dip(session)
    old = FakeBroker(now=PRE, quote_at=PRE - timedelta(minutes=36), prices=QUOTES)
    old.delay = 15
    d = check(session, stale, old, PRE, "pre", kind="manual")
    assert old.sent == [] and any(line.startswith("A: no price to trade on now (quote for A is stale") and
                                  "over 35 min ago" in line for line in d.steps)


def test_a_held_stop_sells_with_a_limit_under_the_price_but_a_time_exit_waits(session):
    bot = make_dip(session, max_hold_days=1)
    broker = FakeBroker(now=at(15, 0, day=2), prices=dict(QUOTES))  # its own copy: A's price changes below
    check(session, bot, broker, at(15, 0, day=2), None, df=FALL)  # 11:00, regular hours: A bought at $103
    held = session.scalar(select(Holding))
    assert (held.shares, held.stop_price) == (48, 97.85)
    broker.now = OVERNIGHT
    d = check(session, bot, broker, OVERNIGHT, "overnight", kind="manual")
    assert broker.sent == [("BUY", "A", 48)]  # held a trading day: a time exit, but it waits for regular hours
    assert any(line.startswith("A: held 48 sh") for line in d.steps)
    broker.prices["A"] = 95.0  # under the stop
    check(session, bot, broker, OVERNIGHT + timedelta(minutes=15), "overnight")
    assert broker.sent[-1] == ("SELL", "A", 48) and broker.limits[-1] == 94.05  # 1% under $95
    assert session.scalar(select(Holding)) is None and item(session, bot, "A").status == "blacklisted"


def test_a_symbol_without_a_price_then_is_left_as_it_was(session):
    class Thin(FakeBroker):
        def quote(self, symbol):
            if symbol == "A":
                raise BrokerError("no bid/ask within 1% of each other")
            return super().quote(symbol)

    bot = make_dip(session)
    a = item(session, bot, "A")
    a.last_price, a.reference_price = 108.0, 110.0
    session.commit()
    broker = Thin(now=OVERNIGHT, prices=QUOTES)
    d = check(session, bot, broker, OVERNIGHT, "overnight", kind="manual")
    assert broker.sent == [] and (a.last_price, a.reference_price) == (108.0, 110.0)
    assert "A: no price to trade on now (no bid/ask within 1% of each other)" in d.steps


def test_overnight_it_buys_nothing_the_broker_does_not_trade_then(session):
    bot = make_dip(session)
    broker = FakeBroker(now=OVERNIGHT, prices=QUOTES)
    broker.extended_blocks = {"A": "Alpaca doesn't trade A overnight"}
    d = check(session, bot, broker, OVERNIGHT, "overnight", kind="manual")
    assert broker.sent == [] and "not bought: Alpaca doesn't trade A overnight" in d.reasoning


def test_limit_prices_round_away_from_filling_less():
    assert trader.limit_for("BUY", 103.0, "overnight") == 104.03 and trader.limit_for("SELL", 95.0, "overnight") == 94.05
    assert trader.limit_for("BUY", 103.0, "after") == 105.06 and trader.limit_for("SELL", 95.0, "pre") == 93.1
    assert trader.limit_for("BUY", 0.5, "pre") == 0.51 and trader.limit_for("SELL", 0.5, "pre") == 0.49
    assert trader.limit_for("BUY", 0.98, "overnight") == 0.9898  # under $1: hundredths of a cent
    # Between two cents: a buy rounds up and a sale down (101.00505 -> 101.01, 99.00495 -> 99.00), never towards no fill
    assert trader.limit_for("BUY", 100.005, "overnight") == 101.01 and trader.limit_for("SELL", 100.005, "overnight") == 99.0
    assert trader.limit_for("BUY", 0.12345, "overnight") == 0.1247 and trader.limit_for("SELL", 0.12345, "overnight") == 0.1222
    # ... even when the nearest cent is the other way (101.00101 -> 101.01, 99.0099 -> 99.00)
    assert trader.limit_for("BUY", 100.001, "overnight") == 101.01 and trader.limit_for("SELL", 100.01, "overnight") == 99.0


def test_a_limit_order_nothing_fills_is_canceled_after_five_minutes_without_a_warning(session):
    bot = make_dip(session)
    broker = FakeBroker(now=OVERNIGHT, prices=QUOTES)
    broker.submit_mode = "pending"
    check(session, bot, broker, OVERNIGHT, "overnight")
    order = session.scalar(select(Order))
    assert order.status == "submitted"
    trader.expire_limits(session, bot, broker, OVERNIGHT + timedelta(minutes=4))
    assert order.status == "submitted" and broker.canceled == []
    trader.expire_limits(session, bot, broker, OVERNIGHT + timedelta(minutes=5))
    assert order.status == "canceled" and broker.canceled == [order.client_order_id]
    last = session.scalars(select(Event).where(Event.bot_id == bot.id).order_by(Event.id.desc())).first()
    assert last.level == "info" and last.message == "limit BUY 48 A @ $104.03 canceled"


def test_a_broker_that_does_not_trade_outside_regular_hours_never_gets_a_limit_order(session):
    bot = make_dip(session)
    broker = FakeBroker(now=OVERNIGHT, prices=QUOTES)
    broker.supports_extended_hours = False
    order = trader.submit_order(session, bot, broker, "SELL", 1, "dip", OVERNIGHT, symbol="A", limit_price=99.0)
    assert order.status == "rejected" and broker.sent == [] and "doesn't trade outside regular hours" in order.error


# --- The scheduler ------------------------------------------------------------------------------------------

def test_outside_regular_hours_the_scheduler_runs_only_the_bots_that_trade_then(session, monkeypatch):
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [QUOTES[s]] for s in symbols}, index=pd.DatetimeIndex(["2025-06-02"])))
    ext, regular = make_dip(session), make_dip(session, symbols=("C",), extended_hours=None)
    broker = FakeBroker(now=OVERNIGHT, prices={**QUOTES, "C": 18.0})  # C fell 10% too
    fns = {"bars_fn": feed(DAY), "news_fn": no_news}
    for bot in (ext, regular):
        scheduler.process_bot(bot.id, OVERNIGHT, broker_factory=lambda b: broker, dip_fns=fns)
    assert broker.sent == [("BUY", "A", 48)] and broker.limits == [104.03]
    assert scheduler.round_symbols(session, None, OVERNIGHT) == ["A", "B"]  # only theirs on the overnight feed
    assert scheduler.round_symbols(session, None, at(15, 0)) == ["A", "B", "C"]
    bars, _ = scheduler.pass_wants(session, OVERNIGHT + timedelta(minutes=15))
    assert bars == {"15m": ({"A", "B"}, dip.history_start(ext, date(2025, 6, 2)))}  # the regular bot isn't due
    assert scheduler.pass_wants(session, at(4, 0, day=7)) == ({}, None)  # Saturday 0:00 New York: closed


# --- Alpaca ---------------------------------------------------------------------------------------------------

def _broker(handler, **kw):
    return AlpacaBroker("key", "secret", transport=httpx.MockTransport(handler), fill_wait_seconds=0, **kw)


def _snapshot(trade=None, bid=0.0, ask=0.0, quoted="2026-12-08T06:50:03Z"):
    return {"latestTrade": {"p": trade[0], "t": trade[1]} if trade else None,
            "latestQuote": {"bp": bid, "ap": ask, "t": quoted}}


def test_alpaca_sends_a_limit_order_marked_extended_hours():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "alp-1", "status": "new", "filled_qty": "0"})

    broker = _broker(handler)
    assert broker.supports_extended_hours
    broker.submit("SPY", "BUY", 1, "bot1-a", limit_price=506.48)
    assert sent[0] == {"symbol": "SPY", "qty": "1", "side": "buy", "type": "limit", "limit_price": "506.48",
                       "extended_hours": True, "time_in_force": "day", "client_order_id": "bot1-a"}
    broker.submit("SPY", "BUY", 0.1, "bot1-b", notional=100.0, limit_price=0.98)
    assert sent[1]["notional"] == "100.00" and sent[1]["limit_price"] == "0.9800" and "qty" not in sent[1]
    broker.submit("SPY", "SELL", 1, "bot1-c")
    assert sent[2]["type"] == "market" and "extended_hours" not in sent[2]  # regular hours: as before


def test_alpaca_reads_each_part_of_the_days_feed_and_trades_only_a_tight_bid_ask_then():
    seen, answer = [], {"snap": _snapshot(("724.25", "2026-12-08T06:45:00Z"), 723.22, 724.31)}

    def handler(req):
        seen.append(req.url.params.get("feed"))
        return httpx.Response(200, json=answer["snap"])

    broker = _broker(handler)
    assert broker.quote("SPY").price == 724.25 and seen[-1] == "iex"  # regular hours: as before
    with extended_hours("overnight"):
        q = broker.quote("SPY")
        assert seen[-1] == "overnight" and q.price == 723.765  # the live midpoint, not the trade 15 minutes late
        answer["snap"] = _snapshot(("69.70", "2026-12-08T02:00:33Z"), 69.70, 139.92)  # KFY's overnight book
        with pytest.raises(BrokerError, match="no bid/ask within 1% of each other on the overnight feed"):
            broker.quote("KFY")
    with extended_hours("pre"):
        answer["snap"] = _snapshot(("724.03", "2026-12-08T06:52:52Z"), 724.02, 724.09)
        assert broker.quote("SPY").price == 724.055 and seen[-1] == "delayed_sip"
    assert (broker.price_delay("pre"), broker.price_delay("after"), broker.price_delay("overnight")) == (15, 15, 0)


def test_a_pass_keeps_each_feeds_prices_apart(monkeypatch):
    seen = []

    def handler(req):
        f = req.url.params["feed"]
        seen.append(f)
        mid = 10.0 if f == "iex" else 11.0
        return httpx.Response(200, json={s: _snapshot((str(mid), "2026-12-08T06:50:00Z"), mid - 0.01, mid + 0.01)
                                         for s in req.url.params["symbols"].split(",")})

    monkeypatch.setattr(alpaca.time, "monotonic", lambda: 100.0)
    broker = _broker(handler)
    with alpaca.shared_round(["A", "B"]):
        assert broker.quote("A").price == 10.0
        with extended_hours("overnight"):
            assert broker.quote("A").price == 11.0 and broker.quote("B").price == 11.0
        assert broker.quote("B").price == 10.0
    assert seen == ["iex", "overnight"]  # one read per feed, each for every symbol


def test_alpaca_trades_overnight_only_what_it_marks_and_splits_shares_then_only_where_it_says(monkeypatch):
    attributes = {"SPY": ["fractional_eh_enabled", "overnight_tradable"], "REMX": [],
                  "GME": ["overnight_tradable", "overnight_halted"], "BRK.B": ["overnight_tradable"]}

    def handler(req):
        s = req.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json={"symbol": s, "fractionable": True, "attributes": attributes[s]})

    broker = _broker(handler)
    assert broker.extended_blocked("SPY", "overnight") is None
    assert broker.extended_blocked("REMX", "overnight") == "Alpaca doesn't trade REMX overnight"
    assert broker.extended_blocked("GME", "overnight") == "GME is halted in Alpaca's overnight session"
    assert broker.extended_blocked("REMX", "pre") is None and broker.extended_blocked("REMX", "after") is None
    assert broker.fractionable("BRK.B")  # regular hours: as before
    with extended_hours("after"):
        assert broker.fractionable("SPY") and not broker.fractionable("BRK.B")
