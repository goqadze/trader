"""Dip buyer bots: when they check, what they buy and sell, the blacklist, the news switch, the signals, and the API."""

import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import pandas as pd
import pytest
from conftest import IS_POSTGRES, FakeBroker, at, make_bot
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import dip, main, rotation, scheduler, splits, studies, trader
from app.brokers import BrokerError, BrokerOrder
from app.brokers import catalog as real_catalog
from app.db import SessionLocal
from app.models import DIP, Bot, Decision, DipPreset, DipStudy, Event, Holding, Order, Signal, SymbolSector, WatchItem
from app.shares import dollars
from app.trader import add_capital, holdings

T = datetime(2025, 6, 2, 15, 0, 20, tzinfo=timezone.utc)  # Monday June 2 2025, 11:00:20 New York
T15 = T + timedelta(minutes=15)  # the next check (11:15)
NY_DAY = date(2025, 6, 2)


def bars(day: int = 2, **series) -> pd.DataFrame:
    """15-minute closes on June <day> 2025, the first closing at 9:45 New York; one list per symbol (shorter ones are
    padded with their last price)."""
    n = max(len(v) for v in series.values())
    idx = pd.date_range(f"2025-06-{day:02d} 09:45", periods=n, freq="15min", tz="America/New_York")
    return pd.DataFrame({s: list(v) + [v[-1]] * (n - len(v)) for s, v in series.items()}, index=idx)


def feed(df: pd.DataFrame):
    """A stand-in for the Yahoo download: the closes asked for."""
    return lambda symbols, interval, start: df.reindex(columns=symbols)


# By 11:00 New York: A was 110 all morning and just fell to 103 (6.4% under its 1-hour high); B is flat at 50
FALL = bars(A=[110, 110, 110, 110, 110, 103], B=[50] * 6)
QUOTES = {"A": 103.0, "B": 50.0, "C": 20.0}


def make_dip(session, symbols=("A", "B"), **kw):
    bot = make_bot(session, **{
        "symbol": "DIP", "strategy": DIP, "interval": "15m", "drop_pct": 0.05, "lookback": 1, "lookback_unit": "hours",
        "drop_from": "high", "target_mode": "reference", "rise_pct": 0.05, "stop_pct": 0.05, "max_positions": 2,
        "max_hold_days": 0, "news": False, "trend_filter": False, "universe": list(symbols),
        "benchmark_prices": {s: QUOTES[s] for s in symbols}, "benchmark_price": 10_000.0, "last_price": 10_000.0, **kw})
    for s in symbols:
        session.add(WatchItem(bot_id=bot.id, symbol=s, status="watching"))
    session.commit()
    return bot


def item(session, bot, symbol) -> WatchItem:
    return session.scalar(select(WatchItem).where(WatchItem.bot_id == bot.id, WatchItem.symbol == symbol))


def signals(session, bot) -> list[tuple[str, str]]:
    return [(s.symbol, s.kind) for s in session.scalars(select(Signal).where(Signal.bot_id == bot.id).order_by(Signal.id))]


def no_news(*a):
    raise AssertionError("asked the news while it is off")


def check(session, bot, broker, now=T, kind="scheduled", df=FALL, news=no_news, trend=None, moves=None, splits_fn=None):
    return dip.check(session, bot, broker, now, kind, bars_fn=feed(df), news_fn=news, trend_fn=trend, moves_fn=moves,
                     splits_fn=splits_fn)


@pytest.fixture(autouse=True)
def reset_pacing():
    scheduler._last_watch.clear()
    scheduler._retry_after.clear()
    scheduler._last_error.clear()
    dip._trend_cache.clear()
    dip._move_cache.clear()


# --- The reference: the backtest's -----------------------------------------------------------------

def test_the_reference_uses_only_the_bars_before_the_one_that_just_closed(session):
    bot = make_dip(session)
    moment = datetime(2025, 6, 2, 15, 0, tzinfo=timezone.utc)  # 11:00 New York
    s = bars(A=[100, 120, 110, 105, 104, 103, 200])["A"]  # the 11:15 bar (200) is still forming: never in the window
    ref, price = dip.stand(s, bot, moment, NY_DAY)
    assert ref == 120 and price == 200  # the highest of the four bars that closed 10:00-10:45
    ref, _ = dip.stand(s, make_dip(session, drop_from="start"), moment, NY_DAY)
    assert ref == 120  # the window's first close (10:00)
    assert dip.stand(s.iloc[:3], bot, moment, NY_DAY)[0] is None  # not enough bars yet


def test_a_daily_bot_measures_against_the_days_before_today(session):
    bot = make_dip(session, interval="1d", lookback=3, lookback_unit="days")
    s = pd.Series([100.0, 110.0, 105.0, 104.0, 99.0],
                  index=pd.DatetimeIndex(["2025-05-27", "2025-05-28", "2025-05-29", "2025-05-30", "2025-06-02"]))
    assert dip.stand(s, bot, T, NY_DAY) == (110.0, 99.0)


def test_out_of_hours_the_latest_bar_is_the_price_not_part_of_its_window(session):
    bot = make_dip(session)
    s = bars(A=[110, 110, 110, 110, 110, 103])["A"]  # the session ended at 11:00 in this make-believe
    evening = datetime(2025, 6, 2, 23, 0, tzinfo=timezone.utc)
    assert dip.stand(s, bot, evening, NY_DAY) == (110, 103)
    daily = make_dip(session, interval="1d", lookback=3, lookback_unit="days")
    closes = pd.Series([100.0, 110.0, 105.0, 99.0], index=pd.DatetimeIndex(["2025-05-28", "2025-05-29", "2025-05-30", "2025-06-02"]))
    before_open = datetime(2025, 6, 3, 12, 0, tzinfo=timezone.utc)  # June 3, 8:00 New York: no bar for today yet
    assert dip.stand(closes, daily, before_open, date(2025, 6, 3)) == (110.0, 99.0)


def test_window_bars_match_the_backtest(session):
    assert dip.window_bars(make_dip(session)) == 4
    assert dip.window_bars(make_dip(session, lookback=5, lookback_unit="days")) == 5 * 26
    assert dip.window_bars(make_dip(session, interval="1h", lookback=3, lookback_unit="days")) == 21
    assert dip.window_bars(make_dip(session, interval="1d", lookback=10, lookback_unit="days")) == 10


# --- When ---------------------------------------------------------------------------------------------

def test_it_checks_at_the_end_of_each_bar_until_the_close(session):
    bot = make_dip(session)
    assert dip.check_moment(bot, at(13, 44)) is None  # 9:44: the first bar hasn't closed
    assert dip.check_moment(bot, at(13, 45)) == at(13, 45)
    assert dip.check_moment(bot, at(15, 14)) == at(15, 0)
    assert dip.check_moment(bot, at(19, 59)) == at(19, 45)  # the last check is 15:45: no order goes out at 16:00
    assert dip.check_moment(bot, at(20, 5)) is None and dip.check_moment(bot, at(15, 0, day=7)) is None  # closed, Saturday
    assert dip.due(bot, at(15, 0))
    bot.last_decision_at = at(15, 0) + timedelta(seconds=30)
    assert not dip.due(bot, at(15, 10)) and dip.due(bot, at(15, 15))
    assert dip.next_check_at(bot, at(15, 10)) == at(15, 15)
    assert dip.next_check_at(bot, at(21, 0)) == at(13, 45, day=3)  # after the close: tomorrow's first


def test_a_daily_bot_checks_once_in_the_last_half_hour(session):
    bot = make_dip(session, interval="1d", lookback=5, lookback_unit="days")
    assert not dip.due(bot, at(19, 29)) and dip.due(bot, at(19, 30))
    bot.last_decision_at = at(19, 31)
    assert not dip.due(bot, at(19, 50))
    assert dip.next_check_at(bot, at(19, 50)) == at(19, 30, day=3)
    assert dip.next_check_at(make_dip(session, status="paused"), at(15, 0)) is None


# --- Buying -------------------------------------------------------------------------------------------

def test_a_fall_is_bought_and_signalled(session):
    bot = make_dip(session)
    broker = FakeBroker(now=T, prices=QUOTES)
    d = check(session, bot, broker)
    assert broker.sent == [("BUY", "A", 48)]  # one of 2 slots: $5,000 / $103
    h = session.scalar(select(Holding).where(Holding.symbol == "A"))
    assert (h.shares, h.entry_price, h.reference_price, h.target_price, h.stop_price) == (48, 103.0, 110.0, 110.0, 97.85)
    assert signals(session, bot) == [("A", "down")]
    s = session.scalar(select(Signal))
    assert s.message == "A is 6.4% under its 1-hour high $110.00 at $103.00: buy zone"
    assert s.outcome.startswith("Bought: BUY 48 sh filled @ $103.00") and s.change_pct == pytest.approx(-6.36)
    assert d.action == "BUY" and d.reasoning == "Bought A." and bot.last_decision_at == T
    assert session.scalar(select(Order)).reference_price == 110.0
    a = item(session, bot, "A")
    assert a.in_zone and a.drop == pytest.approx(0.063636, abs=1e-6)
    assert a.dip_reference is None and a.trough_price is None  # bought: the fall isn't followed any more


def test_the_levels_come_from_the_actual_fill(session):
    bot = make_dip(session, slippage_pct=0.01)
    check(session, bot, FakeBroker(now=T, prices=QUOTES, slippage_pct=0.01))
    h = session.scalar(select(Holding))
    assert h.entry_price == pytest.approx(104.03) and h.stop_price == pytest.approx(98.83)  # 104.03 x 0.95
    assert h.target_price == 110.0


def test_the_percent_target_is_rise_pct_above_the_buy(session):
    bot = make_dip(session, target_mode="percent", rise_pct=0.03)
    check(session, bot, FakeBroker(now=T, prices=QUOTES))
    assert session.scalar(select(Holding)).target_price == pytest.approx(106.09)


def test_a_slot_smaller_than_one_share_buys_nothing_in_whole_shares(session):
    bot = make_dip(session, allocated_cash=150.0, cash=150.0, peak_equity=150.0)  # 2 slots of $75, A at $103
    broker = FakeBroker(now=T, prices=QUOTES)
    check(session, bot, broker)
    assert broker.sent == [] and "can't buy one share at $103.00" in session.scalar(select(Signal)).outcome


def test_fractional_shares_buy_a_slot_smaller_than_one_share_and_sell_it_all(session):
    bot = make_dip(session, allocated_cash=150.0, cash=150.0, peak_equity=150.0, fractional=True)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    d = check(session, bot, broker)
    assert broker.sent == [("BUY", "A", 0.728155)]  # $75 / $103, cut to a millionth of a share
    h = session.scalar(select(Holding).where(Holding.symbol == "A"))
    assert (h.shares, h.cost_basis, h.target_price, h.stop_price) == (0.728155, 75.0, 110.0, 97.85)
    assert session.scalar(select(Signal)).outcome.startswith("Bought: BUY 0.728155 sh filled @ $103.00")
    assert d.steps[0].endswith("; fractions of a share") and bot.cash == 75.0
    broker.prices["A"], broker.now = 110.0, T15
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 110], B=[50] * 7))
    assert broker.sent[-1] == ("SELL", "A", 0.728155) and holdings(session, bot) == []
    assert bot.realized_pnl == pytest.approx(0.728155 * 7, abs=0.01) and bot.cash == pytest.approx(155.10, abs=0.01)


def test_a_symbol_the_broker_cannot_split_is_bought_in_whole_shares(session):
    bot = make_dip(session, allocated_cash=1_000.0, cash=1_000.0, peak_equity=1_000.0, fractional=True)  # $500 slots
    broker = FakeBroker(now=T, prices=QUOTES)
    broker.whole_only = {"A"}
    check(session, bot, broker)
    assert broker.sent == [("BUY", "A", 4)]
    assert session.scalar(select(Signal)).outcome.endswith("A can't be bought in fractions at fake.")


def test_fractional_buys_go_out_as_dollars_so_a_fill_above_the_quote_never_overspends(session):
    # LIVE bot #14, Oct 13 2026: one fill 0.46% over its quote, then the last slot bought the rest at its quote: cash -$0.14
    both = bars(A=[110] * 5 + [103], B=[56] * 5 + [50])  # A and B both fell: the two slots buy, B (deeper) first
    bot = make_dip(session, fractional=True, slippage_pct=0.0005)
    broker = FakeBroker(now=T, prices=dict(QUOTES), slippage_pct=0.005, notional=True)  # every fill 0.5% over the quote
    check(session, bot, broker, df=both)
    assert broker.notionals == [4999.99, 4999.99]  # each slot as dollars: the shares at the quote with 0.05% slippage
    assert [o.notional for o in session.scalars(select(Order).order_by(Order.id))] == [4999.99, 4999.99]
    b = session.scalar(select(Holding).where(Holding.bot_id == bot.id, Holding.symbol == "B"))
    assert b.shares == pytest.approx(4999.99 / 50.25, abs=1e-6) and b.entry_price == 50.25  # fewer shares, at the fill
    assert b.stop_price == round(50.25 * 0.95, 2) and 0 <= bot.cash <= 0.03  # all spent, never more
    broker.prices["B"], broker.now = 57.0, T15
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 103], B=[56] * 5 + [50, 57]))
    assert broker.sent[-1][:2] == ("SELL", "B") and broker.notionals[-1] is None  # a sale is always shares

    # The same by shares (a broker without dollar orders, as before): the second slot overspends
    old = make_dip(session, fractional=True, slippage_pct=0.0005)
    shares = FakeBroker(now=T, prices=dict(QUOTES), slippage_pct=0.005)
    check(session, old, shares, df=both)
    assert shares.notionals == [None, None] and old.cash < -40
    # Whole shares go out as shares on any broker
    whole = make_dip(session, slippage_pct=0.0005)
    dollars = FakeBroker(now=T, prices=dict(QUOTES), slippage_pct=0.005, notional=True)
    check(session, whole, dollars, df=both)
    assert dollars.notionals == [None, None] and [q for _, _, q in dollars.sent] == [99, 48]


def test_the_dollars_sent_are_cut_to_the_cent_with_the_fee_on_top():
    assert dollars(99.950024, 50.025) == 4999.99  # 4,999.9989...: never rounded up
    assert dollars(10, 10.1 * 1.01, fee_pct=0.01) == 101.0  # $101 of shares + the 1% fee = the $102.01 it sized


def test_a_fractional_top_up_goes_out_as_dollars(session):
    bot, broker = _topping(session, fractional=True)
    broker.supports_notional = True
    check(session, bot, broker, now=T15, df=AFTER)
    qty = broker.sent[-1][2]
    assert broker.notionals[-1] == math.floor(qty * 100 * 100 + 1e-6) / 100 and broker.notionals[-1] > 5000


def test_a_fractional_buy_needs_a_dollar(session):
    tiny = dict(allocated_cash=1.8, cash=1.8, peak_equity=1.8, fractional=True)
    bot = make_dip(session, **tiny)  # 2 slots of 90 cents
    broker = FakeBroker(now=T, prices=QUOTES)
    check(session, bot, broker)
    assert broker.sent == [] and "under the $1 smallest fractional order" in session.scalar(select(Signal)).outcome
    check(session, make_dip(session, max_positions=1, **tiny), broker)  # one slot of $1.80
    assert broker.sent == [("BUY", "A", 0.017475)]


def test_a_quiet_check_leaves_no_decision_but_counts_as_done(session):
    bot = make_dip(session)
    flat = bars(A=[110] * 6, B=[50] * 6)
    assert check(session, bot, FakeBroker(now=T, prices=QUOTES), df=flat) is None
    assert session.scalars(select(Decision)).all() == [] and bot.last_decision_at == T
    assert item(session, bot, "A").drop == 0.0 and item(session, bot, "A").reference_price == 110


def test_the_deepest_falls_get_the_free_slots(session):
    bot = make_dip(session, symbols=("A", "B", "C"))
    df = bars(A=[110] * 5 + [103], B=[50] * 5 + [44], C=[20] * 5 + [18])  # A -6.4%, B -12%, C -10%
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 44.0, "C": 18.0})
    check(session, bot, broker, df=df)
    assert [s for _, s, _ in broker.sent] == ["B", "C"]
    a = session.scalar(select(Signal).where(Signal.symbol == "A"))
    assert a.kind == "down" and a.outcome == "All 2 slots in use."


def test_a_dip_still_on_is_bought_once_a_slot_frees_up_without_a_second_down_signal(session):
    bot = make_dip(session, max_positions=1)
    session.add(Holding(bot_id=bot.id, symbol="B", shares=100, cost_basis=5_000.0, entry_price=50.0, reference_price=55.0,
                        target_price=55.0, stop_price=47.5))
    session.commit()
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 50.0})
    check(session, bot, broker)
    assert broker.sent == [] and signals(session, bot) == [("A", "down")]
    broker.prices["B"] = 55.0  # B reaches its target at 11:15: its slot frees up, A is still down
    broker.now = T15
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 103], B=[50] * 6 + [55]))
    assert broker.sent == [("SELL", "B", 100), ("BUY", "A", 150)]  # the one slot: all $15,500
    assert signals(session, bot)[1:] == [("B", "up"), ("A", "down")]
    assert "(still in the buy zone)" in session.scalars(select(Signal).order_by(Signal.id.desc())).first().message


# --- Selling and the blacklist ----------------------------------------------------------------------

def _bought(session):
    bot = make_dip(session)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    check(session, bot, broker)
    broker.now = T15
    return bot, broker


def test_back_at_the_reference_it_sells_and_signals_up_and_waits_for_tomorrow(session):
    bot, broker = _bought(session)
    broker.prices["A"] = 110.0
    d = check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 110], B=[50] * 7))
    assert broker.sent[-1] == ("SELL", "A", 48) and holdings(session, bot) == []
    assert d.action == "SELL" and signals(session, bot) == [("A", "down"), ("A", "up")]
    assert bot.realized_pnl == pytest.approx(48 * 7)
    # 11:30: down again, but it was sold today
    broker.prices["A"], broker.now = 103.0, T15 + timedelta(minutes=15)
    check(session, bot, broker, now=broker.now, df=bars(A=[110] * 5 + [103, 110, 103], B=[50] * 8))
    assert len(broker.sent) == 2


def test_a_stop_loss_sells_and_blacklists_until_re_enabled(session):
    bot, broker = _bought(session)
    broker.prices["A"] = 97.0
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 97], B=[50] * 7))
    assert broker.sent[-1] == ("SELL", "A", 48)
    order = session.scalars(select(Order).order_by(Order.id.desc())).first()
    assert order.reason == "stop-loss"
    a = item(session, bot, "A")
    assert a.status == "blacklisted" and "stop-loss at $97.00" in a.blacklist_reason
    stop = session.scalars(select(Signal).order_by(Signal.id.desc())).first()
    assert stop.kind == "stop" and "Blacklisted until you re-enable it" in stop.outcome
    # Days later it dips again: still blacklisted, not bought, no signal
    later = datetime(2025, 6, 4, 15, 0, 20, tzinfo=timezone.utc)
    broker.now, broker.prices["A"] = later, 90.0
    check(session, bot, broker, now=later, df=bars(day=4, A=[100] * 5 + [90], B=[50] * 6))
    assert len(broker.sent) == 2 and signals(session, bot)[-1] == ("A", "stop")


def test_with_reenable_days_a_stop_blacklists_for_that_many_trading_days(session):
    bot, broker = _bought(session)
    bot.reenable_days = 2  # the backtest's "Blacklist lasts 2 trading days": a stop on Monday, buyable again on Wednesday
    broker.prices["A"] = 97.0
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 97], B=[50] * 7))
    a = item(session, bot, "A")
    assert a.status == "blacklisted" and a.reenable_on == date(2025, 6, 4)
    assert session.scalars(select(Signal).order_by(Signal.id.desc())).first().outcome.endswith(
        "Blacklisted until Wed Jun 4 (or until you re-enable it).")
    tuesday = datetime(2025, 6, 3, 15, 0, 20, tzinfo=timezone.utc)
    broker.now, broker.prices["A"] = tuesday, 90.0
    check(session, bot, broker, now=tuesday, df=bars(day=3, A=[100] * 5 + [90], B=[50] * 6))
    assert len(broker.sent) == 2 and item(session, bot, "A").status == "blacklisted"
    wednesday = datetime(2025, 6, 4, 15, 0, 20, tzinfo=timezone.utc)
    broker.now = wednesday
    check(session, bot, broker, now=wednesday, df=bars(day=4, A=[100] * 5 + [90], B=[50] * 6))
    a = item(session, bot, "A")
    assert (a.status, a.reenable_on, a.blacklisted_at) == ("watching", None, None)
    assert broker.sent[-1][:2] == ("BUY", "A")
    events = [e.message for e in session.scalars(select(Event).where(Event.bot_id == bot.id))]
    assert "A re-enabled: its blacklist after the stop-loss is over" in events


def test_max_hold_days_sells_on_time(session):
    bot, broker = _bought(session)
    bot.max_hold_days = 2
    later = datetime(2025, 6, 4, 15, 0, 20, tzinfo=timezone.utc)  # two trading days after the buy
    broker.now, broker.prices["A"] = later, 104.0
    check(session, bot, broker, now=later, df=bars(day=4, A=[104] * 6, B=[50] * 6))
    assert broker.sent[-1] == ("SELL", "A", 48) and signals(session, bot)[-1] == ("A", "time")


def test_a_dip_it_did_not_buy_signals_up_when_it_is_over(session):
    bot = make_dip(session, max_positions=1)
    session.add(Holding(bot_id=bot.id, symbol="B", shares=100, cost_basis=5_000.0, entry_price=50.0, reference_price=60.0,
                        target_price=60.0, stop_price=40.0))
    session.commit()
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 50.0})
    check(session, bot, broker)
    broker.now, broker.prices["A"] = T15, 110.0
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 110], B=[50] * 7))
    up = session.scalars(select(Signal).order_by(Signal.id.desc())).first()
    assert (up.symbol, up.kind, up.outcome) == ("A", "up", "Not held: nothing to sell.")
    assert "the dip is over" in up.message and item(session, bot, "A").dip_reference is None


# --- Waiting for the turn (rebound) ---------------------------------------------------------------------

def _at(minutes: int) -> datetime:
    return T + timedelta(minutes=minutes)


def test_with_rebound_it_follows_the_fall_and_buys_on_the_turn_up(session):
    bot = make_dip(session, rebound=True, rebound_pct=0.01)
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 50.0})
    d = check(session, bot, broker)  # 11:00: fell 6.4% -> followed, not bought
    assert broker.sent == [] and signals(session, bot) == [("A", "down")]
    down = session.scalar(select(Signal))
    assert "fell into the buy zone" in down.message and down.outcome.startswith("Waiting for it to turn up 1.0% from its low ($104.03")
    a = item(session, bot, "A")
    assert (a.dip_reference, a.trough_price, a.turned_at) == (110.0, 103.0, None)
    assert d.reasoning == "Waiting for the turn: A."

    broker.now, broker.prices["A"] = _at(15), 100.0  # 11:15: still falling: the low moves down
    check(session, bot, broker, now=_at(15), df=bars(A=[110] * 5 + [103, 100], B=[50] * 7))
    assert broker.sent == [] and item(session, bot, "A").trough_price == 100.0

    broker.now, broker.prices["A"] = _at(30), 101.0  # 11:30: +1% off the low of 100: bearish turned bullish, bought
    d = check(session, bot, broker, now=_at(30), df=bars(A=[110] * 5 + [103, 100, 101], B=[50] * 8))
    assert broker.sent == [("BUY", "A", 49)] and d.action == "BUY"
    turn = session.scalars(select(Signal).order_by(Signal.id.desc())).first()
    assert (turn.kind, turn.symbol) == ("rebound", "A")
    assert turn.message == "A turned up +1.0% from its low $100.00 to $101.00: bearish turned bullish, buy"
    assert turn.outcome.startswith("Bought: BUY 49 sh filled @ $101.00")
    h = session.scalar(select(Holding))
    assert (h.reference_price, h.target_price, h.entry_price) == (110.0, 110.0, 101.0)  # back to where the fall started
    assert item(session, bot, "A").dip_reference is None


def test_a_fall_back_at_its_start_before_turning_is_over(session):
    bot = make_dip(session, rebound=True, rebound_pct=0.01)
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 50.0})
    check(session, bot, broker)
    broker.now, broker.prices["A"] = _at(15), 111.0  # jumped straight back over 110 between two checks
    check(session, bot, broker, now=_at(15), df=bars(A=[110] * 5 + [103, 111], B=[50] * 7))
    assert broker.sent == []
    over = session.scalars(select(Signal).order_by(Signal.id.desc())).first()
    assert over.kind == "up" and over.outcome == "Not bought: it never turned up 1.0% from its low first."
    assert item(session, bot, "A").dip_reference is None


def test_a_turn_without_a_free_slot_is_signalled_once_and_bought_later(session):
    bot = make_dip(session, rebound=True, rebound_pct=0.01, max_positions=1)
    session.add(Holding(bot_id=bot.id, symbol="B", shares=100, cost_basis=5_000.0, entry_price=50.0, reference_price=55.0,
                        target_price=55.0, stop_price=40.0))
    session.commit()
    broker = FakeBroker(now=T, prices={"A": 103.0, "B": 50.0})
    check(session, bot, broker)
    # 11:15 turned up 1.5% off the low of 103, 11:30 still up: no free slot either time
    for m, a_path in ((15, [103, 104.5]), (30, [103, 104.5, 104.6])):
        broker.now, broker.prices["A"] = _at(m), a_path[-1]
        check(session, bot, broker, now=_at(m), df=bars(A=[110] * 5 + a_path, B=[50] * (5 + len(a_path))))
    assert broker.sent == [] and [k for _, k in signals(session, bot)] == ["down", "rebound"]
    assert session.scalars(select(Signal).order_by(Signal.id.desc())).first().outcome == "All 1 slots in use."
    broker.prices.update(A=104.6, B=55.0)  # 11:45: B reaches its target, the slot frees up, A is still up from its low
    broker.now = _at(45)
    check(session, bot, broker, now=_at(45), df=bars(A=[110] * 5 + [103, 104.5, 104.6, 104.6], B=[50] * 8 + [55]))
    assert broker.sent[-1][:2] == ("BUY", "A")
    assert session.scalars(select(Signal).order_by(Signal.id.desc())).first().message.endswith("(still up from its low): bearish turned bullish, buy")


def test_old_bots_without_the_setting_buy_at_once(session):
    bot = make_dip(session, rebound=None)
    broker = FakeBroker(now=T, prices=QUOTES)
    check(session, bot, broker)
    assert broker.sent == [("BUY", "A", 48)]


def test_new_bots_wait_for_the_turn_by_default_and_it_can_be_switched(api):
    c, clock, broker = api
    bot = c.post("/bots/dip", json={**BODY, "rebound": True}).json()
    assert (bot["rebound"], bot["rebound_pct"]) == (True, 0.01)
    assert c.post("/bots/dip", json={k: v for k, v in BODY.items() if k != "rebound"}).json()["rebound"] is True
    clock["t"] = broker.now = OPEN
    d = c.post(f"/bots/{bot['id']}/run").json()
    assert d["action"] == "HOLD" and d["reasoning"] == "Waiting for the turn: A."
    a = {w["symbol"]: w for w in c.get(f"/bots/{bot['id']}").json()["watchlist"]}["A"]
    assert (a["dip_reference"], a["trough_price"], a["rebound_at"]) == (110.0, 103.0, 104.03)
    r = c.patch(f"/bots/{bot['id']}/dip", json={"rebound": False, "rebound_pct": 0.02})
    assert (r.json()["rebound"], r.json()["rebound_pct"]) == (False, 0.02)
    assert c.patch(f"/bots/{bot['id']}/dip", json={"rebound_pct": 0}).status_code == 422


def test_fractional_shares_are_off_by_default_and_can_be_switched(api):
    c, clock, broker = api
    bot = c.post("/bots/dip", json=BODY).json()
    assert bot["fractional"] is False
    bot = c.post("/bots/dip", json={**BODY, "fractional": True}).json()
    assert bot["fractional"] is True and "buys fractions of a share" in c.get(f"/bots/{bot['id']}/events").text
    assert c.patch(f"/bots/{bot['id']}/dip", json={"fractional": False}).json()["fractional"] is False


# --- Each symbol's own fall (drop_mode) ---------------------------------------------------------------

def test_by_price_a_pricier_stock_needs_a_smaller_fall(session):
    # x = 3%. Both fell 2.7%: A at $1,100 (tier $1,000 and up: a third of x = 1%) is bought, B at $55 (under $100: 3%) not
    bot = make_dip(session, drop_pct=0.03, drop_mode="price")
    broker = FakeBroker(now=T, prices={"A": 1070.0, "B": 53.5})
    check(session, bot, broker, df=bars(A=[1100] * 5 + [1070], B=[55] * 5 + [53.5]))
    assert broker.sent == [("BUY", "A", 4)]
    assert session.scalar(select(Signal)).message == ("A is 2.7% under its 1-hour high $1100.00 at $1070.00: buy zone "
                                                      "(a 1.0% fall at its price)")
    assert item(session, bot, "A").buy_drop == pytest.approx(0.01) and item(session, bot, "B").buy_drop == pytest.approx(0.03)
    assert not item(session, bot, "B").in_zone


def test_the_price_tiers_scale_with_x_and_can_be_changed(session):
    bot = make_dip(session, drop_pct=0.06, drop_mode="price")
    assert [round(dip.buy_fall(bot, p), 4) for p in (99.99, 100, 499, 500, 999, 1000, 5000)] == [0.06, 0.05, 0.05, 0.04, 0.04, 0.02, 0.02]
    assert dip.fall_label(bot) == "a fall of 6% by price (under $100: 6%, $100-500: 5%, $500-1,000: 4%, $1,000 and up: 2%)"
    bot = make_dip(session, drop_pct=0.04, drop_mode="price", price_tiers=[{"up_to": 200, "share": 1}, {"up_to": None, "share": 0.5}])
    assert (dip.buy_fall(bot, 150), dip.buy_fall(bot, 250), dip.buy_fall(bot, None)) == (0.04, 0.02, None)
    assert dip.buy_fall(make_dip(session, drop_pct=0.04), None) == 0.04  # by percent, as always


def test_by_daily_move_a_calm_stock_needs_a_smaller_fall(session):
    # 2x the daily move: A moves 1% a day (needs 2%: its 2.7% fall is bought), B 4% (needs 8%: its 3% isn't)
    bot = make_dip(session, drop_mode="volatility", drop_atr=2)
    broker = FakeBroker(now=T, prices={"A": 107.0, "B": 48.5})
    asked = []
    moves = lambda symbols, today: asked.append((symbols, today)) or {"A": 0.01, "B": 0.04}  # noqa: E731
    d = check(session, bot, broker, df=bars(A=[110] * 5 + [107], B=[50] * 5 + [48.5]), moves=moves)
    assert broker.sent == [("BUY", "A", 46)] and asked == [(["A", "B"], NY_DAY)]
    assert session.scalar(select(Signal)).message.endswith("buy zone (a 2.0% fall: 2x its 1.0% daily move)")
    assert d.steps[0].startswith("Buy a fall of 2x its usual daily move under the 1-hour high")
    assert item(session, bot, "B").buy_drop == pytest.approx(0.08)


def test_without_the_daily_moves_nothing_falls_into_the_buy_zone(session):
    bot = make_dip(session, drop_mode="volatility")
    broker = FakeBroker(now=T, prices=QUOTES)

    def down(symbols, today):
        raise BrokerError("Yahoo is down")

    d = check(session, bot, broker, kind="manual", moves=down)
    assert broker.sent == [] and "Daily moves failed (Yahoo is down)" in d.steps[1]
    assert "no daily move yet" in " ".join(d.steps)
    check(session, bot, broker, now=T15, moves=lambda symbols, today: {"B": 0.01})  # A's unknown: still not bought
    assert broker.sent == [] and item(session, bot, "A").buy_drop is None


def test_the_daily_move_is_the_average_range_of_the_days_before():
    idx = pd.bdate_range("2025-05-01", periods=16)
    close = pd.Series([100.0] * 15 + [110.0], index=idx)
    day = pd.DataFrame({"High": close + 1, "Low": close - 1, "Close": close})
    assert dip.daily_move(day.iloc[:13]) is None  # fewer than 14 days
    assert dip.daily_move(day.iloc[:15]) == pytest.approx(0.02)
    # A gap up from 100 to 110: that day's range runs from the previous close (11 = 10% of 110)
    assert dip.daily_move(day) == pytest.approx((13 * 0.02 + 0.1) / 14)


def test_the_fall_by_price_or_daily_move_is_set_and_changed_through_the_api(api):
    c, clock, broker = api
    tiers = [{"up_to": 200, "share": 1}, {"up_to": None, "share": 0.5}]
    bot = c.post("/bots/dip", json={**BODY, "drop_pct": 0.04, "drop_mode": "price", "price_tiers": tiers}).json()
    assert (bot["drop_mode"], bot["price_tiers"]) == ("price", tiers)
    assert "buys a fall of 4% by price (under $200: 4%, $200 and up: 2%)" in c.get(f"/bots/{bot['id']}/events").text
    clock["t"] = broker.now = OPEN
    c.post(f"/bots/{bot['id']}/run")
    w = {x["symbol"]: x for x in c.get(f"/bots/{bot['id']}").json()["watchlist"]}
    assert (w["A"]["buy_drop"], w["A"]["buy_below"]) == (0.04, 105.6)  # 4% under its $110 high
    r = c.patch(f"/bots/{bot['id']}/dip", json={"drop_mode": "volatility", "drop_atr": 2})
    assert (r.json()["drop_mode"], r.json()["drop_atr"]) == ("volatility", 2)
    bad = [{"up_to": 500, "share": 1}, {"up_to": 100, "share": 1}, {"up_to": None, "share": 1}]
    assert c.patch(f"/bots/{bot['id']}/dip", json={"price_tiers": bad}).status_code == 422
    assert c.post("/bots/dip", json={**BODY, "price_tiers": [{"up_to": 100, "share": 1}]}).status_code == 422
    assert c.post("/bots/dip", json=BODY).json()["drop_mode"] == "percent"


# --- News, trend, paused, preview -------------------------------------------------------------------

def test_bearish_news_blocks_the_buy_for_the_rest_of_the_day(session):
    bot = make_dip(session, news=True)
    asked = []

    def news(symbol, day, at_):
        asked.append((symbol, day))
        return {"sentiment": "bearish" if day == NY_DAY else "neutral", "steps": ["News (3 retrieved): bearish - recall"]}

    broker = FakeBroker(now=T, prices=dict(QUOTES))
    check(session, bot, broker, news=news)
    assert broker.sent == [] and asked == [("A", NY_DAY)]
    assert signals(session, bot) == [("A", "news"), ("A", "down")]
    assert "News (3 retrieved): bearish - recall" in session.scalar(select(Signal).where(Signal.kind == "news")).message
    a = item(session, bot, "A")
    assert a.news_blocked_on == NY_DAY and a.news_sentiment == "bearish"
    broker.now = T15
    check(session, bot, broker, now=T15, news=news, df=bars(A=[110] * 5 + [103, 103], B=[50] * 7))
    assert asked == [("A", NY_DAY)] and broker.sent == []  # not asked again today
    tomorrow = datetime(2025, 6, 3, 15, 0, 20, tzinfo=timezone.utc)
    broker.now = tomorrow
    check(session, bot, broker, now=tomorrow, news=news, df=bars(day=3, A=[110] * 5 + [103], B=[50] * 6))
    assert broker.sent == [("BUY", "A", 48)] and asked[-1] == ("A", date(2025, 6, 3))


def test_news_that_fails_still_buys_on_the_prices(session):
    bot = make_dip(session, news=True)
    broker = FakeBroker(now=T, prices=QUOTES)
    check(session, bot, broker, news=lambda *a: {"sentiment": "unavailable", "error": "down"})
    assert broker.sent == [("BUY", "A", 48)] and item(session, bot, "A").news_sentiment == "unavailable"


def test_the_trend_filter_skips_dips_in_a_downtrend(session):
    bot = make_dip(session, trend_filter=True)
    broker = FakeBroker(now=T, prices=QUOTES)
    d = check(session, bot, broker, trend=lambda symbols, day: {"A": False})
    assert broker.sent == [] and item(session, bot, "A").trend_ok is False
    assert "not in an uptrend" in d.reasoning


def test_a_paused_bot_still_exits_but_buys_nothing(session):
    bot, broker = _bought(session)
    bot.status = "paused"
    broker.prices.update(A=110.0, B=44.0)
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 110], B=[50] * 6 + [44]))
    assert broker.sent[-1] == ("SELL", "A", 48) and len(broker.sent) == 2
    b = session.scalar(select(Signal).where(Signal.symbol == "B"))
    assert b.kind == "down" and b.outcome == "The bot is paused."


def test_a_preview_trades_nothing_and_changes_no_state(session):
    bot = make_dip(session)
    broker = FakeBroker(now=T, prices=QUOTES)
    d = check(session, bot, broker, kind="preview")
    assert broker.sent == [] and signals(session, bot) == [] and bot.last_decision_at is None
    assert d.kind == "preview" and "would buy" in d.reasoning and not item(session, bot, "A").in_zone
    check(session, bot, broker)  # the real check still sees a new dip
    assert signals(session, bot) == [("A", "down")]


def test_a_failed_download_is_retried(session):
    bot = make_dip(session)
    broker = FakeBroker(now=T, prices=QUOTES)

    def broken(*a):
        raise BrokerError("no prices from Yahoo")

    assert dip.check(session, bot, broker, T, "scheduled", bars_fn=broken) is None
    assert bot.last_decision_at is None and broker.sent == []  # A fell 6.4%, but without bars nothing is bought
    assert "Prices failed" in session.scalar(select(Event).where(Event.level == "error")).message


def test_a_failed_download_still_sells_at_the_stop_on_the_brokers_quote(session):
    bot, broker = _bought(session)  # 48 A at $103, stop 5% under
    checked = bot.last_decision_at
    broker.prices.update(A=97.0, B=40.0)  # A under its stop; B fell 20%, but there are no bars to see it

    def broken(*a):
        raise BrokerError("Too Many Requests")

    d = dip.check(session, bot, broker, T15, "scheduled", bars_fn=broken, news_fn=no_news)
    assert broker.sent[-1] == ("SELL", "A", 48) and len(broker.sent) == 2  # the buy, then the stop: nothing bought
    assert item(session, bot, "A").status == "blacklisted" and signals(session, bot)[-1] == ("A", "stop")
    assert d.action == "SELL" and "Prices failed" in d.outcome
    assert bot.last_decision_at == checked  # not done: the scheduler tries the check again
    assert "Prices failed" in session.scalar(select(Event).where(Event.level == "error")).message


# --- The scheduler ------------------------------------------------------------------------------------

def test_the_scheduler_checks_once_per_interval(session, monkeypatch):
    bot = make_dip(session)
    broker = FakeBroker(prices=QUOTES)
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [QUOTES[s]] for s in symbols}, index=pd.DatetimeIndex(["2025-06-02"])))
    calls = []

    def counting(symbols, interval, start):
        calls.append(interval)
        return FALL.reindex(columns=symbols)

    fns = {"bars_fn": counting, "news_fn": no_news}
    for t in (T, T + timedelta(seconds=30), T + timedelta(minutes=14)):
        broker.now = t
        scheduler.process_bot(bot.id, t, broker_factory=lambda b: broker, dip_fns=fns)
    assert calls == ["15m"] and broker.sent == [("BUY", "A", 48)]
    broker.now = T15
    scheduler.process_bot(bot.id, T15, broker_factory=lambda b: broker, dip_fns=fns)
    assert len(calls) == 2


# --- Adding money --------------------------------------------------------------------------------------

AFTER = bars(A=[110] * 5 + [103, 100], B=[50] * 7)  # by 11:15 A is at 100: held from 103, over its stop 97.85


def _topping(session, amount=10_000.0, **kw):
    """Holding 48 A bought at $103 (half the $10,000), then `amount` more added with "top up"; A is at $100 now."""
    bot = make_dip(session, **kw)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    check(session, bot, broker)
    add_capital(session, bot, amount, T15)
    bot.top_up = True
    session.commit()
    broker.now, broker.prices["A"] = T15, 100.0
    return bot, broker


def test_added_money_with_top_up_brings_a_holding_up_to_a_full_slot(session):
    bot, broker = _topping(session)
    assert bot.cash == 15_056 and bot.peak_equity == 20_000
    d = check(session, bot, broker, now=T15, df=AFTER)
    # equity 15,056 + 48 x $100 = 19,856: a slot is 9,928; A is worth 4,800, so 5,128 more buys 51 at $100
    assert broker.sent == [("BUY", "A", 48), ("BUY", "A", 51)]
    order = session.scalars(select(Order).order_by(Order.id.desc())).first()
    assert (order.reason, order.reference_price) == ("top-up", 110.0)
    h = session.scalar(select(Holding).where(Holding.symbol == "A"))
    # the levels follow the new average buy (48 x 103 + 51 x 100) / 99; the target is still where the fall started
    assert (h.shares, h.entry_price, h.stop_price, h.target_price) == (99, 101.4545, 96.38, 110.0)
    assert h.cost_basis == 10_044 and bot.cash == 9_956 and bot.top_up is None
    assert d.action == "BUY" and d.reasoning == "Topped up A."
    assert any(x.startswith("A: topped up to a full slot of $9,928.00 (was $4,800.00): BUY 51 sh filled @ $100.00; now "
                            "99 sh, average $101.45, stop $96.38, target $110.00") for x in d.steps)
    log = session.scalars(select(Event).where(Event.message.startswith("Top-up"))).one()
    assert "BUY 51 sh filled" in log.message
    # Done once: the next check doesn't top up again
    check(session, bot, broker, now=T15 + timedelta(minutes=15), df=bars(A=[110] * 5 + [103, 100, 100], B=[50] * 8))
    assert len(broker.sent) == 2


def test_a_top_up_waits_while_paused_and_a_preview_only_shows_it(session):
    bot, broker = _topping(session)
    bot.status = "paused"
    check(session, bot, broker, now=T15, df=AFTER)
    assert broker.sent == [("BUY", "A", 48)] and bot.top_up is True
    d = check(session, bot, broker, now=T15, df=AFTER, kind="manual")
    assert "Top-up of the holdings: waits until the bot is resumed" in d.steps and bot.top_up is True
    d = check(session, bot, broker, now=T15, df=AFTER, kind="preview")
    assert "A: would top up 51 sh at $100.00 ($5,100.00): $4,800.00 -> a full slot of $9,928.00" in d.steps
    assert len(broker.sent) == 1 and bot.top_up is True
    bot.status = "active"
    check(session, bot, broker, now=T15, df=AFTER)
    assert broker.sent[-1] == ("BUY", "A", 51) and bot.top_up is None


def test_a_top_up_goes_first_and_new_buys_get_the_bigger_slots(session):
    bot, broker = _topping(session)
    broker.prices["B"] = 45.0
    check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 100], B=[50] * 6 + [45]))
    # A tops up to a slot of 9,928, then B (10% under its high) gets a whole slot: 220 x $45 = 9,900
    assert broker.sent == [("BUY", "A", 48), ("BUY", "A", 51), ("BUY", "B", 220)]
    bot2, broker2 = _topping(session)
    broker2.prices["B"], broker2.bp = 45.0, 6_000.0  # the account can pay 6,000: the top-up's 5,100 leaves 900 for B
    check(session, bot2, broker2, now=T15, df=bars(A=[110] * 5 + [103, 100], B=[50] * 6 + [45]))
    assert broker2.sent == [("BUY", "A", 48), ("BUY", "A", 51), ("BUY", "B", 20)]


def test_a_top_up_leaves_a_full_slot_and_a_removed_symbol_alone(session):
    bot, broker = _topping(session, amount=50.0)  # equity 10,050 at $103: a slot of 5,025 is only $81 more
    broker.prices["A"] = 103.0
    d = check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 103], B=[50] * 7), kind="manual")
    assert "A: not topped up, already a full slot ($4,944.00 of $5,025.00)" in d.steps
    assert len(broker.sent) == 1 and bot.top_up is None  # tried once: it's done
    bot2, broker2 = _topping(session)
    session.delete(item(session, bot2, "A"))
    session.commit()
    d = check(session, bot2, broker2, now=T15, df=AFTER, kind="manual")
    assert "A: not topped up (no longer on the watchlist)" in d.steps and len(broker2.sent) == 1


def test_a_top_up_never_spends_more_than_the_account_can_pay(session):
    bot, broker = _topping(session)
    broker.bp = 1_000.0
    check(session, bot, broker, now=T15, df=AFTER)
    assert broker.sent[-1] == ("BUY", "A", 10)  # $1,000 at $100
    bot2, broker2 = _topping(session)

    def unknown():
        raise BrokerError("account down")

    broker2.buying_power = unknown
    d = check(session, bot2, broker2, now=T15, df=AFTER, kind="manual")
    assert "Top-up of the holdings: waits for the next check (buying power unknown)" in d.steps
    assert len(broker2.sent) == 1 and bot2.top_up is True


def test_a_top_up_buys_fractions_with_fractional_on(session):
    bot, broker = _topping(session, fractional=True)
    check(session, bot, broker, now=T15, df=AFTER)
    h = session.scalar(select(Holding).where(Holding.bot_id == bot.id))
    slot = (bot.cash + h.shares * 100) / 2  # what the top-up aimed at, the cash it spent back in
    assert broker.sent[-1][2] == pytest.approx(50.728, abs=1e-3) and h.shares * 100 == pytest.approx(slot, abs=0.01)


# --- One real account, several bots on one symbol --------------------------------------------------------

def _sharing(session):
    """Two dip bots on one Alpaca account, both watching A: bot #1 (2 slots) buys 48 A, then bot #2 (4 slots) 24."""
    one = make_dip(session, broker="alpaca-paper")
    two = make_dip(session, broker="alpaca-paper", max_positions=4)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}  # the account's positions
    check(session, one, broker)
    check(session, two, broker)
    broker.now = T15
    return one, two, broker


def _held(session, bot, symbol="A"):
    h = session.scalar(select(Holding).where(Holding.bot_id == bot.id, Holding.symbol == symbol))
    return h.shares if h else 0


BACK = bars(A=[110] * 5 + [103, 110], B=[50] * 7)  # by 11:15 A is back at its target, $110


def test_two_bots_trade_one_symbol_each_with_its_own_shares(session):
    one, two, broker = _sharing(session)
    assert broker.sent == [("BUY", "A", 48), ("BUY", "A", 24)] and broker.held_by == {"A": 72}
    assert (_held(session, one), _held(session, two)) == (48, 24)
    assert rotation.reconcile(session, one, broker, T15) and rotation.reconcile(session, two, broker, T15)
    broker.prices["A"] = 110.0
    check(session, two, broker, now=T15, df=BACK)  # bot #2 sells its 24 at the target, and only those
    assert broker.sent[-1] == ("SELL", "A", 24) and broker.held_by == {"A": 48}
    assert (_held(session, one), _held(session, two)) == (48, 0) and two.realized_pnl == pytest.approx(24 * 7)
    assert rotation.reconcile(session, one, broker, T15) and one.status == "active"
    check(session, one, broker, now=T15, df=BACK)
    assert broker.sent[-1] == ("SELL", "A", 48) and broker.held_by == {"A": 0}


def test_the_account_check_adds_up_every_bots_records(session):
    one, two, broker = _sharing(session)
    broker.held_by["A"] = 70  # 2 sold by hand
    assert not rotation.reconcile(session, one, broker, T15) and one.status == "paused"
    log = session.scalars(select(Event).where(Event.kind == "reconcile")).one()
    assert log.message.startswith("Broker holds 70 A but the bots' records say 72 (this bot 48, bot #2 24). Paused")
    one.status = "active"
    session.add(Order(bot_id=two.id, side="SELL", symbol="A", qty=24, reason="target", status="submitted",
                      client_order_id="working", created_at=T15, updated_at=T15))
    session.commit()
    assert rotation.reconcile(session, one, broker, T15)  # bot #2's sale is still working: compared next time


# --- A gap in the whole account: the broker shows none of most of what the bots hold (trader.account_gap) ---

def _holding(session, bot, symbol, shares=10.0, price=100.0):
    session.add(Holding(bot_id=bot.id, symbol=symbol, shares=shares, cost_basis=shares * price, entry_price=price,
                        opened_at=T, stop_price=price / 2, target_price=price * 2))


def _one_account(session, held: list[tuple[str, ...]], broker_name="alpaca-paper"):
    """A dip bot per entry of `held` on one Alpaca account, each with 10 shares of its symbols; the account holds them."""
    bots = [make_dip(session, broker=broker_name) for _ in held]
    for bot, symbols in zip(bots, held):
        for s in symbols:
            _holding(session, bot, s)
    session.commit()
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    for symbols in held:
        for s in symbols:
            broker.held_by[s] = broker.held_by.get(s, 0) + 10.0
    return bots, broker


def _emails_on(session, monkeypatch):
    from dataclasses import replace

    from app import notify
    from app.config import settings

    monkeypatch.setattr(notify, "settings", replace(settings, smtp_host="smtp.test", smtp_username="bot@test.dev",
                                                    smtp_from=""))
    notify.save(session, {"enabled": True, "recipients": ["me@test.dev"], "categories": ["trades", "risk", "problems"]}, T)
    session.commit()


def _events(session, *kinds):
    session.expire_all()
    return list(session.scalars(select(Event).where(Event.kind.in_(kinds)).order_by(Event.id)))


def test_a_gap_in_the_whole_account_pauses_no_bot_and_emails_once_when_it_starts_and_once_when_it_ends(session, monkeypatch):
    # 2026-12-10: Alpaca's paper account answered with only the positions bought that night; every bot paused and emailed
    from app.models import Notification

    _emails_on(session, monkeypatch)
    bots, broker = _one_account(session, [("A", "B"), ("C", "D"), ("D", "E"), ("JPM",)])
    live = _one_account(session, [("X",)], "alpaca-live")[0][0]  # another account: no part of this
    checked = []
    monkeypatch.setattr(dip, "check", lambda session, bot, broker, now, kind, **fns: checked.append(bot.id))
    everything, broker.held_by = {**broker.held_by, "X": 10.0}, {"JPM": 10.0, "X": 10.0}

    def run(now):
        scheduler._last_watch.clear()  # each pass looks at the account (every RISK_CHECK_MINUTES)
        scheduler._retry_after.clear()
        for bot in (*bots, live):
            scheduler.process_bot(bot.id, now, broker_factory=lambda b: broker)

    run(T)
    run(T + timedelta(minutes=5))
    session.expire_all()
    assert [session.get(Bot, b.id).status for b in bots] == ["active"] * 4  # none paused
    assert checked == [live.id] * 2  # the bots on that account wait: no check, no order; JPM's bot too
    assert _events(session, "reconcile", "error") == []
    gap, = _events(session, "account-gap")
    assert gap.bot_id is None and gap.level == "error" and gap.message.startswith(
        "Alpaca paper account shows none of 5 of the 6 symbols its bots hold. So many at once looks like a problem at "
        "the broker, not trades by hand: its bots don't trade until it shows them again")
    assert "Missing: A, B, C, D, E. If you closed these positions yourself, pause the bots on it." in gap.message
    emails = list(session.scalars(select(Notification)))
    assert [(n.kind, n.subject) for n in emails] == [
        ("account-gap", "Alpaca paper account shows none of 5 of the 6 symbols its bots hold")]

    broker.held_by = everything  # Alpaca shows them again
    run(T + timedelta(minutes=40))
    session.expire_all()
    assert sorted(checked) == sorted([live.id] * 3 + [b.id for b in bots])  # each carries on
    assert [session.get(Bot, b.id).status for b in bots] == ["active"] * 4
    back, = _events(session, "account-back")
    assert back.level == "warning" and back.message == (
        "Alpaca paper account shows its bots' positions again, after 40 min. Its bots trade again; one whose holdings "
        "still don't match the account is paused as usual.")
    assert [n.kind for n in session.scalars(select(Notification).order_by(Notification.id))] == ["account-gap", "account-back"]


def test_a_trade_by_hand_still_pauses_the_bots_holding_that_symbol(session):
    bots, broker = _one_account(session, [("A", "B", "C", "D"), ("E", "F", "G")])
    broker.held_by.update(A=0, B=0, C=0)  # three of the seven sold by hand: under half of them, no gap
    assert not rotation.reconcile(session, bots[0], broker, T) and bots[0].status == "paused"
    assert rotation.reconcile(session, bots[1], broker, T) and bots[1].status == "active"
    assert _events(session, "account-gap") == [] and len(_events(session, "reconcile")) == 1
    few, broker2 = _one_account(session, [("H",), ("I",)], "alpaca-live")  # an account of its own
    broker2.held_by = {}  # both missing, but two symbols: never a gap (GAP_MIN_SYMBOLS)
    assert not rotation.reconcile(session, few[0], broker2, T15) and few[0].status == "paused"
    assert not rotation.reconcile(session, few[1], broker2, T15) and few[1].status == "paused"
    assert _events(session, "account-gap") == []


def test_a_gap_that_lasts_says_so_again_every_six_hours_not_every_pass(session):
    bots, broker = _one_account(session, [("A", "B", "C")])
    broker.held_by = {}
    for minutes in (0, 5, 60, 6 * 60, 6 * 60 + 5):
        assert not rotation.reconcile(session, bots[0], broker, T + timedelta(minutes=minutes))
    first, again = _events(session, "account-gap")
    assert "(since" not in first.message and bots[0].status == "active"
    assert again.message.startswith("Alpaca paper account shows none of 3 of the 3 symbols its bots hold (since "
                                    "2025-06-02 15:00 UTC). So many")


def test_a_symbol_with_an_order_working_is_left_out_of_the_count(session):
    bots, broker = _one_account(session, [("A", "B"), ("C", "D")])
    broker.held_by = {}
    session.add(Order(bot_id=bots[1].id, side="SELL", symbol="D", qty=10, reason="target", status="submitted",
                      client_order_id="working", created_at=T, updated_at=T))  # D is in flux: not compared
    session.commit()
    assert not rotation.reconcile(session, bots[0], broker, T) and bots[0].status == "active"
    gap, = _events(session, "account-gap")
    assert gap.message.startswith("Alpaca paper account shows none of 3 of the 3 symbols its bots hold.")


def test_in_a_gap_an_account_that_cant_be_read_keeps_its_bots_waiting_without_an_error_each(session, monkeypatch):
    bots, broker = _one_account(session, [("A", "B", "C"), ("D",)])
    broker.held_by = {"D": 10.0}
    assert not rotation.reconcile(session, bots[0], broker, T)  # the gap starts

    def broken(symbol, cached=False):
        raise BrokerError("Alpaca positions 500: try again")

    monkeypatch.setattr(broker, "position_qty", broken)
    for bot in bots:
        scheduler.process_bot(bot.id, T15, broker_factory=lambda b: broker)
    assert _events(session, "error") == [] and len(_events(session, "account-gap")) == 1
    assert trader.account_gap(session, bots[1], broker, T15 + timedelta(minutes=5))  # still waiting


def test_a_pass_of_thirty_bots_on_one_account_asks_alpaca_twice_not_per_bot_and_symbol(session, monkeypatch):
    import httpx

    from app.brokers.alpaca import AlpacaBroker

    bots = [make_dip(session, symbols=("A", "B", "C"), broker="alpaca-paper", last_decision_at=T) for _ in range(30)]
    for bot in bots:  # each holds a share of all three; its check at 11:00 is done, the account check and prices are due
        for s, p in QUOTES.items():
            session.add(Holding(bot_id=bot.id, symbol=s, shares=1.0, cost_basis=p, entry_price=p, opened_at=T,
                                stop_price=p / 2, target_price=p * 2))
    session.commit()
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [QUOTES[s]] for s in symbols}, index=pd.DatetimeIndex(["2025-06-02"])))
    seen = []

    def alpaca(req):
        seen.append(f"{req.method} {req.url.path}")
        if req.url.path == "/v2/positions":
            return httpx.Response(200, json=[{"symbol": s, "qty": "30"} for s in QUOTES])
        if req.url.path == "/v2/stocks/snapshots":
            return httpx.Response(200, json={s: {"latestTrade": {"p": QUOTES[s] + 1, "t": T.isoformat()}, "latestQuote": {}}
                                             for s in req.url.params["symbols"].split(",")})
        return httpx.Response(500, text="a request of its own")

    broker = AlpacaBroker("key", "secret", transport=httpx.MockTransport(alpaca), fill_wait_seconds=0)
    scheduler.tick(T, broker_factory=lambda bot: broker)
    assert sorted(seen) == ["GET /v2/positions", "GET /v2/stocks/snapshots"]  # was 90 + 90
    session.expire_all()
    assert all(b.status == "active" for b in bots)  # the account agrees with all thirty
    assert {h.last_price for h in session.scalars(select(Holding))} == {104.0, 51.0, 21.0}  # every holding priced


def test_a_sale_never_takes_another_bots_shares_or_sells_short(session):
    one, two, broker = _sharing(session)
    h = session.scalar(select(Holding).where(Holding.bot_id == two.id))
    h.shares = 30  # bot #2's records are off: 6 more than it bought
    session.commit()
    broker.prices["A"] = 110.0
    d = check(session, two, broker, now=T15, df=BACK)
    assert broker.sent == [("BUY", "A", 48), ("BUY", "A", 24)]  # nothing sent
    order = session.scalars(select(Order).order_by(Order.id.desc())).first()
    assert order.status == "rejected" and order.error == ("the account holds 72 A, 48 of them other bots': selling 30 "
                                                          "would sell theirs")
    assert two.status == "paused" and _held(session, two) == 30 and item(session, two, "A").sold_on is None
    assert any("but SELL 30 sh rejected" in x and "Still held" in x for x in d.steps)
    alert = session.scalars(select(Event).where(Event.kind == "reconcile")).one()
    assert alert.level == "error" and "not sent" in alert.message and "Paused" in alert.message
    broker.held_by["A"] = 40  # fewer in the account than bot #1 alone thinks it has
    check(session, one, broker, now=T15, df=BACK)
    assert len(broker.sent) == 2 and "would sell short" in session.scalars(select(Order).order_by(Order.id.desc())).first().error


def test_no_order_crosses_another_bots_working_order(session):
    one = make_dip(session, broker="alpaca-paper")
    two = make_dip(session, broker="alpaca-paper", max_positions=4)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    check(session, one, broker)
    working = Order(bot_id=one.id, side="SELL", symbol="A", qty=48, reason="manual", status="submitted",
                    client_order_id="working", created_at=T, updated_at=T)
    session.add(working)
    session.commit()
    d = check(session, two, broker, kind="manual")  # Alpaca would reject a buy of A while bot #1's sale of it works
    assert broker.sent == [("BUY", "A", 48)] and two.status == "active" and _held(session, two) == 0
    line = next(x for x in d.steps if x.startswith("A: "))
    assert line.endswith("not bought: BUY 24 sh rejected: bot #1's SELL of A is still working at the broker, which rejects "
                         "an order on the other side of the same symbol meanwhile; tries again at the next check")
    assert item(session, two, "A").dip_reference == 110  # the fall is still followed: bought once it can be
    working.status = "filled"
    session.commit()
    broker.now = T15
    check(session, two, broker, now=T15, df=bars(A=[110] * 5 + [103, 103], B=[50] * 7))
    assert broker.sent[-1] == ("BUY", "A", 24)


def test_a_sale_the_broker_rejects_keeps_the_holding_and_tries_again(session):
    bot, broker = _bought(session)
    broker.prices["A"], broker.submit_mode = 97.0, "reject"  # under the stop 97.85, but the broker says no
    d = check(session, bot, broker, now=T15, df=bars(A=[110] * 5 + [103, 97], B=[50] * 7))
    assert any(x.startswith("A: stop-loss at $97.00") and "but SELL 48 sh rejected: insufficient buying power. Still held"
               in x for x in d.steps)
    assert _held(session, bot) == 48 and item(session, bot, "A").status == "watching"  # not blacklisted
    broker.submit_mode = "fill"
    check(session, bot, broker, now=T15 + timedelta(minutes=15), df=bars(A=[110] * 5 + [103, 97, 97], B=[50] * 8))
    assert broker.sent[-1] == ("SELL", "A", 48) and item(session, bot, "A").status == "blacklisted"


def test_a_buy_the_broker_rejects_is_not_counted(session):
    bot = make_dip(session)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.submit_mode = "reject"
    check(session, bot, broker)
    assert holdings(session, bot) == [] and bot.cash == 10_000
    assert session.scalar(select(Signal)).outcome == "Not bought: BUY 48 sh rejected: insufficient buying power."
    assert item(session, bot, "A").dip_reference == 110


def test_a_live_bot_skips_a_symbol_its_account_never_buys_and_buys_the_next_fall(session):
    """ET on Alpaca live, 2026-11-23: a partnership the account may not buy. The bot sent the buy anyway, got a 403 and
    an email, and would have again at every check ET stayed in the zone. Now it sends nothing for it: the check says
    why, no order, no email (only a warning or error event emails), and the slot and the money go to the next fall."""
    bot = make_dip(session, broker="alpaca-live", max_positions=1)
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    broker.blocked = {"A": "A is a partnership"}
    both = bars(A=[110] * 5 + [103], B=[53] * 5 + [50])  # A fell 6.4%, B 5.7%: A comes first however they are ranked
    d = check(session, bot, broker, df=both)
    assert broker.sent == [("BUY", "B", 200)]
    assert [o.symbol for o in session.scalars(select(Order).where(Order.bot_id == bot.id))] == ["B"]
    line = next(x for x in d.steps if x.startswith("A: "))
    assert line.endswith(": not bought: A is a partnership")
    assert not session.scalars(select(Event).where(Event.bot_id == bot.id, Event.level != "info")).all()
    assert item(session, bot, "A").status == "watching"  # still followed: the account may be enabled one day


# One bot sells A at +2% while the other, with other rules, buys it on the turn up: the same scheduler tick. 15-minute
# closes from 9:45 New York (index = close time): A peaked at 125 at 10:15, fell to 103 by 11:00, is back at 106 at 11:15
TURN = bars(A=[110, 110, 125, 110, 110, 103, 106, 106, 106], B=[50] * 9)


def _two_dip_bots(session, monkeypatch):
    """Bot #1 buys a 5% fall at once and sells 2% up; bot #2 needs a 15% fall and waits for the turn, with 4 slots. One
    Alpaca account; the scheduler runs them one after the other, as it does every 30 seconds."""
    one = make_dip(session, broker="alpaca-paper", target_mode="percent", rise_pct=0.02)
    two = make_dip(session, broker="alpaca-paper", drop_pct=0.15, max_positions=4, rebound=True, rebound_pct=0.01)
    broker = FakeBroker(prices=dict(QUOTES))
    broker.held_by = {}
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [QUOTES[s]] for s in symbols}, index=pd.DatetimeIndex(["2025-06-02"])))
    clock = {"t": T}
    fns = {"bars_fn": lambda symbols, interval, start: TURN[TURN.index <= clock["t"]].reindex(columns=symbols),
           "news_fn": no_news}

    def tick(t, price):
        clock["t"] = broker.now = t
        broker.prices["A"] = price
        for bot in (one, two):
            scheduler.process_bot(bot.id, t, broker_factory=lambda b: broker, dip_fns=fns)
        session.expire_all()

    return one, two, broker, tick


def test_two_dip_bots_buy_and_sell_one_stock_in_the_same_tick(session, monkeypatch):
    one, two, broker, tick = _two_dip_bots(session, monkeypatch)
    tick(T, 103.0)  # 11:00: bot #1 buys the fall (17.6% under 125); bot #2 starts following it
    assert broker.sent == [("BUY", "A", 48)] and item(session, two, "A").dip_reference == 125
    tick(T15, 106.0)  # 11:15: bot #1 is 2% up and sells; bot #2 sees the turn up from 103 and buys
    assert broker.sent == [("BUY", "A", 48), ("SELL", "A", 48), ("BUY", "A", 23)]  # its sale was filled first
    assert broker.held_by == {"A": 23} and (_held(session, one), _held(session, two)) == (0, 23)
    assert one.realized_pnl == pytest.approx(48 * 3) and (one.status, two.status) == ("active", "active")
    tick(T15 + timedelta(minutes=15), 106.0)  # 11:30: the account check adds up both: 0 + 23 = 23, nobody paused
    assert (one.status, two.status) == ("active", "active") and len(broker.sent) == 3
    assert not session.scalars(select(Event).where(Event.kind.in_(("reconcile", "error")))).all()


def test_a_buy_waits_while_the_other_bots_sale_of_that_stock_is_still_filling(session, monkeypatch):
    one, two, broker, tick = _two_dip_bots(session, monkeypatch)
    tick(T, 103.0)
    broker.submit_mode = "pending"  # bot #1's sale doesn't fill within the wait: still working at Alpaca
    tick(T15, 106.0)
    assert broker.sent == [("BUY", "A", 48), ("SELL", "A", 48)]  # bot #2's buy wasn't sent: Alpaca would reject it
    note = session.scalars(select(Signal).where(Signal.bot_id == two.id, Signal.kind == "rebound")).one().outcome
    assert note.startswith("Not bought: BUY 23 sh rejected: bot #1's SELL of A is still working at the broker")
    assert two.status == "active" and _held(session, two) == 0
    sale = session.scalars(select(Order).where(Order.bot_id == one.id, Order.side == "SELL")).one()
    broker.orders[sale.client_order_id] = BrokerOrder(status="filled", filled_qty=48, avg_price=106.0, broker_order_id="b")
    broker.held_by["A"], broker.submit_mode = 0, "fill"  # it filled at Alpaca
    tick(T15 + timedelta(minutes=15), 106.0)  # 11:30: bot #1 books its sale, then bot #2 buys
    assert broker.sent[-1] == ("BUY", "A", 23) and broker.held_by == {"A": 23}
    assert (_held(session, one), _held(session, two)) == (0, 23) and (one.status, two.status) == ("active", "active")


def test_a_buy_goes_out_once_the_broker_has_filled_the_other_bots_sale(session, monkeypatch):
    """A scheduled check on the paper account doesn't wait for its fills (brokers.alpaca.scheduled): bot #1's sale is
    still "sent" in its records when bot #2 wants to buy in the same pass. Alpaca has filled it by then, so bot #2's buy
    goes out at once instead of 15 minutes later; bot #1's records are its own to book."""
    one, two, broker, tick = _two_dip_bots(session, monkeypatch)
    tick(T, 103.0)
    broker.submit_mode = "pending"  # bot #1's sale goes out without waiting for its fill ...
    real, asked = broker.lookup, []

    def lookup(client_order_id, cached=False):  # ... and has filled at Alpaca by the time anyone asks about it
        asked.append(client_order_id)
        o = real(client_order_id, cached)
        if o is not None and o.status == "submitted":
            broker.orders[client_order_id] = o = BrokerOrder(status="filled", filled_qty=48, avg_price=106.0, broker_order_id="b")
            broker.held_by["A"] = 0
        return o

    monkeypatch.setattr(broker, "lookup", lookup)
    tick(T15, 106.0)
    sale = session.scalars(select(Order).where(Order.bot_id == one.id, Order.side == "SELL")).one()
    assert broker.sent == [("BUY", "A", 48), ("SELL", "A", 48), ("BUY", "A", 23)] and asked == [sale.client_order_id]
    assert sale.status == "submitted" and _held(session, one) == 48  # booked by bot #1 itself, at its next pass
    assert not session.scalars(select(Order).where(Order.status == "rejected")).all()


def test_a_burst_of_paper_buys_costs_about_one_alpaca_request_each(session, monkeypatch):
    """30 paper dip bots buy 3 dips each in one scheduler pass (as 80 bots bought 277 on 2026-10-15), through the real
    scheduler, check and Alpaca adapter on a mocked Alpaca. Before: per order the asset, the POST, a lookup after a
    second's wait, and per bot the account and the positions again (~3.7 an order, one order every 1.2 s). Now: the
    POSTs, one account read, one asset read per symbol, one positions read; the next pass books every fill from one
    list of the account's orders. Nothing waits for a fill."""
    import threading

    import httpx

    from app.brokers.alpaca import AlpacaBroker
    import app.brokers.alpaca as alpaca

    bots = [make_dip(session, symbols=("A", "B", "C"), broker="alpaca-paper", max_positions=4, fractional=True)
            for _ in range(30)]
    for bot in bots:  # each holds 1 H from before, which the account check compares with the account
        session.add(Holding(bot_id=bot.id, symbol="H", shares=1.0, cost_basis=10.0, entry_price=10.0, last_price=10.0,
                            opened_at=T - timedelta(days=1)))
    session.commit()
    fall = bars(A=[110] * 5 + [103], B=[55] * 5 + [50], C=[22] * 5 + [20], H=[10] * 6)
    monkeypatch.setattr(dip, "yahoo_bars", lambda symbols, interval, start: fall.reindex(columns=symbols))
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [10.0] for s in symbols}, index=pd.DatetimeIndex(["2025-06-02"])))
    waits = []
    monkeypatch.setattr(alpaca.time, "sleep", waits.append)
    prices, sent, seen, lock = {**QUOTES, "H": 10.0}, {}, [], threading.Lock()

    def handler(req):
        import json

        path = req.url.path
        with lock:
            seen.append(f"{req.method} {path}" if req.url.host != "data.alpaca.markets" else "data")
        if path == "/v2/stocks/snapshots":
            return httpx.Response(200, json={s: {"latestTrade": {"p": prices[s], "t": T.isoformat()}}
                                             for s in req.url.params["symbols"].split(",")})
        if path == "/v2/account":
            return httpx.Response(200, json={"cash": "1000000", "non_marginable_buying_power": "1000000",
                                             "buying_power": "2000000"})
        if path.startswith("/v2/assets/"):
            return httpx.Response(200, json={"fractionable": True})
        if path == "/v2/positions":
            return httpx.Response(200, json=[{"symbol": "H", "qty": "30"}])
        if path == "/v2/orders" and req.method == "POST":
            body = json.loads(req.content)
            with lock:
                sent[body["client_order_id"]] = body
            return httpx.Response(200, json={"id": body["client_order_id"], "client_order_id": body["client_order_id"],
                                             "status": "accepted", "filled_qty": "0"})
        if path == "/v2/orders":  # the account's orders: every one sent has filled by now, at the quote
            return httpx.Response(200, json=[
                {"id": cid, "client_order_id": cid, "status": "filled", "submitted_at": T.isoformat(),
                 "filled_qty": str(round(float(b["notional"]) / prices[b["symbol"]], 9)),
                 "filled_avg_price": str(prices[b["symbol"]])} for cid, b in sent.items()])
        raise AssertionError(f"not expected: {req.method} {path}")

    transport = httpx.MockTransport(handler)
    factory = lambda bot: AlpacaBroker("key", "secret", transport=transport)  # a new one per bot, as get_broker does
    if not IS_POSTGRES:  # SQLite takes one writer at a time: the bots one after the other (Postgres: 4 at once, as live)
        pool = scheduler.ThreadPoolExecutor
        monkeypatch.setattr(scheduler, "ThreadPoolExecutor", lambda max_workers: pool(max_workers=1))
    scheduler.tick(T, broker_factory=factory)  # 11:00:20 New York: every bot's check is due
    trading = [x for x in seen if x != "data"]
    assert len(sent) == 90 and waits == []
    assert sorted(set(trading)) == ["GET /v2/account", "GET /v2/assets/A", "GET /v2/assets/B", "GET /v2/assets/C",
                                    "GET /v2/positions", "POST /v2/orders"]
    assert len(trading) == 90 + 5  # 90 orders, 1 account, 3 assets, 1 positions (was ~330)
    assert seen.count("data") == 1  # every bot's prices in one snapshots request
    steps = session.scalars(select(Decision).where(Decision.bot_id == bots[0].id)).one().steps
    assert any(x.endswith("bought: BUY $2,502.50 of B sent; waiting for the fill.") for x in steps)  # the symbol, too
    seen.clear()
    scheduler.tick(T + timedelta(seconds=30), broker_factory=factory)  # the next pass books the fills
    assert seen == ["GET /v2/orders"]
    session.expire_all()
    orders = list(session.scalars(select(Order)))
    assert len(orders) == 90 and {o.status for o in orders} == {"filled"}
    assert all(sorted(h.symbol for h in holdings(session, b)) == ["A", "B", "C", "H"] for b in bots)
    slot = (10_000 + 10) / 4  # a quarter of the equity each
    assert all(b.status == "active" and b.cash == pytest.approx(10_000 - 3 * slot, abs=0.05)
               for b in (session.get(Bot, b.id) for b in bots))


def test_orders_on_one_account_go_out_one_at_a_time(session, monkeypatch):
    """The scheduler handles a few bots at once. Two of them must never both pass the crossing check before either
    order is saved: their opposite orders would both reach Alpaca, which rejects the second."""
    one = make_dip(session, broker="alpaca-paper")
    two = make_dip(session, broker="alpaca-paper")
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by, broker.submit_mode = {"A": 100}, "pending"  # bot #1's sale keeps working at Alpaca
    real = trader._crossing

    def slow(*a, **kw):  # widen the gap between the check and the order being saved
        found = real(*a, **kw)
        time.sleep(0.3)
        return found

    monkeypatch.setattr(trader, "_crossing", slow)

    def send(bot_id, side):
        with SessionLocal() as s:
            return trader.submit_order(s, s.get(Bot, bot_id), broker, side, 10, "manual", T, symbol="A").status

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(send, one.id, "SELL")
        time.sleep(0.05)
        second = pool.submit(send, two.id, "BUY")
        assert (first.result(), second.result()) == ("submitted", "rejected")
    assert broker.sent == [("SELL", "A", 10)]


# --- Stock splits ---------------------------------------------------------------------------------------

JUNE3 = date(2025, 6, 3)
T3 = T + timedelta(days=1)  # Tuesday June 3, 11:00:20 New York


def two_for_one(*symbols):
    """Split data: these symbols split 2-for-1 with Tuesday June 3 as their ex-date."""
    return lambda wanted, today: {s: [(JUNE3, 2.0)] if s in symbols else [] for s in wanted}


def test_a_split_scales_the_holding_and_its_levels_once(session):
    bot, _ = _bought(session)  # 48 A at $103: stop $97.85, target $110
    assert splits.apply(session, bot, JUNE3, two_for_one("A"), T3) == {"A"}
    h = session.scalar(select(Holding))
    assert (h.shares, h.entry_price, h.stop_price, h.target_price, h.reference_price, h.last_price) == (96, 51.5, 48.925, 55, 55, 51.5)
    assert h.cost_basis == 4944 and h.splits_through == JUNE3  # what it cost stays; the split applied
    log = session.scalars(select(Event).where(Event.kind == "split")).one()
    assert log.message == ("A split 2-for-1 (ex-date Tue Jun 03): 48 -> 96 shares; bought at $103.00 -> $51.50, stop $97.85 -> "
                           "$48.92, target $110.00 -> $55.00 (what it cost is the same)")
    splits.apply(session, bot, JUNE3, two_for_one("A"), T3)  # the next check the same day: nothing more
    assert h.shares == 96 and len(session.scalars(select(Event).where(Event.kind == "split")).all()) == 1


def test_a_reverse_split_too(session):
    bot, _ = _bought(session)
    splits.apply(session, bot, JUNE3, lambda wanted, today: {s: [(JUNE3, 0.5)] for s in wanted}, T3)
    h = session.scalar(select(Holding))
    assert (h.shares, h.entry_price, h.stop_price, h.target_price) == (24, 206, 195.7, 220)
    assert "A split 1-for-2" in session.scalars(select(Event).where(Event.kind == "split")).one().message


def test_after_a_split_its_stop_loss_does_not_fire_and_a_splitting_symbol_is_not_bought_that_day(session):
    bot, broker = _bought(session)
    broker.now, broker.prices = T3, {"A": 51.5, "B": 22.0}  # A is where it was ($103 = 2 x 51.50); B fell 12%
    d = check(session, bot, broker, now=T3, kind="manual", df=bars(day=3, A=[55] * 5 + [51.5], B=[25] * 5 + [22]),
              splits_fn=two_for_one("A", "B"))
    assert broker.sent == [("BUY", "A", 48)] and _held(session, bot) == 96  # held, not sold at the old stop $97.85
    assert any(x.startswith("A: held 96 sh, $51.50") for x in d.steps)
    assert any(x.startswith("B: ") and x.endswith("it splits today: not bought or followed before tomorrow") for x in d.steps)
    assert signals(session, bot) == [("A", "down")] and item(session, bot, "B").dip_reference is None


def test_a_fall_followed_from_before_a_split_is_dropped(session):
    bot = make_dip(session, rebound=True, rebound_pct=0.01)
    check(session, bot, FakeBroker(now=T, prices=dict(QUOTES)))  # A fell into the buy zone: followed, not bought yet
    assert item(session, bot, "A").dip_reference == 110
    splits.apply(session, bot, JUNE3, two_for_one("A"), T3)
    assert item(session, bot, "A").dip_reference is None and item(session, bot, "A").trough_price is None


def test_a_split_the_data_misses_is_not_sold_on_a_real_account(session):
    bot = make_dip(session, broker="alpaca-paper")
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    check(session, bot, broker)  # 48 A at $103
    broker.held_by["A"], broker.now, broker.prices["A"] = 96, T3, 51.5  # split 2-for-1 at Alpaca; no split data here
    d = check(session, bot, broker, now=T3, kind="manual", df=bars(day=3, A=[55] * 5 + [51.5], B=[50] * 6))
    assert broker.sent == [("BUY", "A", 48)] and _held(session, bot) == 48 and bot.status == "paused"
    assert "A: $51.50 and 96 shares in the account against 48 recorded: a split not in the data yet; not sold" in d.steps
    alert = session.scalars(select(Event).where(Event.kind == "reconcile")).one()
    assert alert.level == "error" and "a split the split data doesn't show yet" in alert.message
    assert broker.working_asks == ["A"]  # no order working on the account: the difference is real
    check(session, bot, broker, now=T3 + timedelta(minutes=15), df=bars(day=3, A=[55] * 5 + [51.5, 51.5], B=[50] * 7),
          splits_fn=two_for_one("A"))  # the data has it now: the records follow, nothing is sold
    assert _held(session, bot) == 96 and len(broker.sent) == 1 and rotation.reconcile(session, bot, broker, T3)


def test_a_real_fall_or_a_share_bought_by_hand_still_sells(session):
    bot = make_dip(session, broker="alpaca-paper")
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    check(session, bot, broker)
    broker.held_by["A"] += 1  # one bought by hand: not a split
    broker.now, broker.prices["A"] = T3, 51.5  # and a real 50% fall: the account's shares didn't double with it
    check(session, bot, broker, now=T3, df=bars(day=3, A=[110] * 5 + [51.5], B=[50] * 6))
    assert broker.sent[-1] == ("SELL", "A", 48) and broker.held_by["A"] == 1


def test_more_shares_at_a_higher_price_is_no_split_and_the_target_sells(session):
    """SMR, 2026-12-24: two bots hit their targets in the same pass, checked side by side. One's sale was part filled
    and not booked yet when the other looked: the account held 1.25x its records at a price up from the buy. A split
    gives more shares at a LOWER price; this one paused the bot and missed its target."""
    bot = make_dip(session, broker="alpaca-paper")
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    check(session, bot, broker)  # 48 A at $103, target $110
    broker.held_by["A"], broker.now, broker.prices["A"] = 60, T3, 111.0  # 12 more in the account; up past the target
    check(session, bot, broker, now=T3, df=bars(day=3, A=[110] * 5 + [111], B=[50] * 6))
    assert broker.sent[-1] == ("SELL", "A", 48) and bot.status == "active"
    assert not session.scalars(select(Event).where(Event.kind == "reconcile")).all()
    assert broker.working_asks == []  # nothing split-like: the account's orders not even asked


@pytest.mark.parametrize("working, sold", [({"A"}, True), ({"raise"}, False), (set(), False)])
def test_a_split_like_difference_while_an_order_works_on_the_account_is_not_a_split(session, working, sold):
    """Another bot's buy of A sent a moment ago and filling, not booked yet (bots are checked side by side), while
    this one hits its stop: the account holds more at a lower price, like a split. With an order working there the
    count says nothing: the stop-loss sells. Can't tell, or no order working: paused, as for a split."""
    bot = make_dip(session, broker="alpaca-paper")
    broker = FakeBroker(now=T, prices=dict(QUOTES))
    broker.held_by = {}
    check(session, bot, broker)  # 48 A at $103, stop $97.85
    broker.held_by["A"], broker.now, broker.prices["A"], broker.working = 78, T3, 70.0, working  # +30 being bought
    check(session, bot, broker, now=T3, df=bars(day=3, A=[103] * 5 + [70], B=[50] * 6))
    assert broker.working_asks == ["A"]
    assert (broker.sent[-1] == ("SELL", "A", 48)) is sold and (bot.status == "active") is sold


def test_bots_sharing_a_symbol_all_get_a_split_before_any_compares_with_the_account(session):
    one, two, broker = _sharing(session)  # 48 + 24 = 72 A
    broker.held_by["A"] = 144  # 2-for-1 at Alpaca
    splits.apply_all(T3, two_for_one("A"))
    session.expire_all()
    assert (_held(session, one), _held(session, two)) == (96, 48)
    assert rotation.reconcile(session, one, broker, T3) and rotation.reconcile(session, two, broker, T3)


def test_the_live_pass_and_the_others_each_apply_the_splits_of_their_own_bots(session, monkeypatch):
    """The live account's bots have a pass of their own (scheduler.run_forever), and so a split pass of their own:
    bots sharing a symbol share an account, so each pass still has all of theirs before any compares with it."""
    one, two, broker = _sharing(session)  # two paper bots: 48 + 24 A
    live = make_dip(session, broker="alpaca-live")
    session.add(Holding(bot_id=live.id, symbol="A", shares=10.0, cost_basis=1030.0, entry_price=103.0, last_price=103.0,
                        opened_at=T))
    session.commit()
    done, real = [], splits.apply
    monkeypatch.setattr(splits, "apply", lambda s, bot, *a, **kw: (done.append(bot.id), real(s, bot, *a, **kw))[1])
    splits.apply_all(T3, two_for_one("A"), live=True)
    session.expire_all()
    assert (_held(session, one), _held(session, two), _held(session, live)) == (48, 24, 20) and done == [live.id]
    splits.apply_all(T3, two_for_one("A"), live=False)
    session.expire_all()
    assert (_held(session, one), _held(session, two), _held(session, live)) == (96, 48, 20)
    assert done == [live.id, one.id, two.id]  # the others' pass leaves the live bot alone


# --- The API --------------------------------------------------------------------------------------------

CLOSED, OPEN = at(23, 0), T  # Monday 19:00 and 11:00 New York
BODY = {"symbols": ["a", "b"], "allocated_cash": 10_000, "slippage_pct": 0, "interval": "15m", "lookback": 1,
        "lookback_unit": "hours", "max_positions": 2, "rebound": False}  # buy at once: these tests are about the rest


@pytest.fixture
def api(monkeypatch):
    clock = {"t": CLOSED}
    broker = FakeBroker(now=CLOSED, prices=dict(QUOTES))
    monkeypatch.setattr(main, "utcnow", lambda: clock["t"])
    monkeypatch.setattr(main, "get_broker", lambda bot: broker)
    known = {"A": 103.0, "B": 50.0, "C": 20.0}
    monkeypatch.setattr(rotation, "yahoo_closes", lambda symbols, start: pd.DataFrame(
        {s: [known[s]] for s in symbols if s in known}, index=pd.DatetimeIndex(["2025-06-02"])).reindex(columns=symbols))
    monkeypatch.setattr(dip, "yahoo_bars", feed(bars(A=[110] * 5 + [103], B=[50] * 6, C=[20] * 6)))
    monkeypatch.setattr(dip, "get_news", lambda *a: {"sentiment": "neutral"})
    with TestClient(main.app) as c:
        yield c, clock, broker


def test_create_a_dip_bot_and_trade_it_through_the_api(api):
    c, clock, broker = api
    r = c.post("/bots/dip", json=BODY)
    assert r.status_code == 201, r.text
    bot = r.json()
    assert bot["strategy"] == "dip_buyer" and bot["name"] == "Dip buyer on 2 symbols" and bot["universe"] == ["A", "B"]
    assert [w["symbol"] for w in bot["watchlist"]] == ["A", "B"] and bot["interval"] == "15m"
    assert bot["next_decision_at"] is not None and bot["equity"] == 10_000

    d = c.post(f"/bots/{bot['id']}/run").json()  # closed: a preview
    assert d["kind"] == "preview" and "would buy" in d["outcome"]
    clock["t"] = broker.now = OPEN
    d = c.post(f"/bots/{bot['id']}/run").json()
    assert d["kind"] == "manual" and d["action"] == "BUY"

    detail = c.get(f"/bots/{bot['id']}").json()
    a = detail["holdings"][0]
    assert (a["symbol"], a["shares"], a["target_price"], a["stop_price"], a["on_watchlist"]) == ("A", 48, 110.0, 97.85, True)
    w = {x["symbol"]: x for x in detail["watchlist"]}
    assert w["A"]["held"] and w["A"]["in_zone"] and w["A"]["buy_below"] == 104.5 and not w["B"]["held"]
    sig = c.get(f"/bots/{bot['id']}/signals").json()
    assert [(s["symbol"], s["kind"]) for s in sig] == [("A", "down")]
    assert c.get("/signals", params={"after_id": sig[0]["id"]}).json() == []

    sold = c.post(f"/bots/{bot['id']}/holdings/A/sell")
    assert sold.status_code == 200 and sold.json()["reason"] == "manual"
    assert c.post(f"/bots/{bot['id']}/archive").json()["status"] == "archived"


def test_the_watchlist_changes_while_it_runs(api):
    c, _, _ = api
    bot = c.post("/bots/dip", json=BODY).json()
    r = c.post(f"/bots/{bot['id']}/watchlist", json={"symbols": ["c", "a"]})
    assert r.status_code == 200 and [w["symbol"] for w in r.json()["watchlist"]] == ["A", "B", "C"]
    assert c.post(f"/bots/{bot['id']}/watchlist", json={"symbols": ["A"]}).status_code == 409
    r = c.post(f"/bots/{bot['id']}/watchlist", json={"symbols": ["ZZZZ"]})
    assert r.status_code == 422 and "no prices for ZZZZ" in r.text
    r = c.delete(f"/bots/{bot['id']}/watchlist/b")
    assert [w["symbol"] for w in r.json()["watchlist"]] == ["A", "C"]
    assert c.delete(f"/bots/{bot['id']}/watchlist/B").status_code == 404

    r = c.post(f"/bots/{bot['id']}/watchlist/A/blacklist")
    assert {w["symbol"]: w["status"] for w in r.json()["watchlist"]}["A"] == "blacklisted"
    r = c.post(f"/bots/{bot['id']}/watchlist/A/enable")
    assert {w["symbol"]: w["status"] for w in r.json()["watchlist"]}["A"] == "watching"
    assert c.post(f"/bots/{bot['id']}/watchlist/A/enable").status_code == 409
    events = [e["message"] for e in c.get(f"/bots/{bot['id']}/events").json()]
    assert "Watchlist: added C" in events and "A re-enabled by user" in events


def test_a_removed_symbol_that_is_held_still_exits(api):
    c, clock, broker = api
    bot = c.post("/bots/dip", json=BODY).json()
    clock["t"] = broker.now = OPEN
    c.post(f"/bots/{bot['id']}/run")
    r = c.delete(f"/bots/{bot['id']}/watchlist/A").json()
    assert r["holdings"][0]["symbol"] == "A" and r["holdings"][0]["on_watchlist"] is False
    assert "still held" in c.get(f"/bots/{bot['id']}/events").json()[0]["message"]


def test_the_blacklist_length_is_set_and_changed_and_a_manual_one_waits_for_you(api):
    c, _, _ = api
    bot = c.post("/bots/dip", json={**BODY, "reenable_days": 2}).json()
    assert bot["reenable_days"] == 2
    assert "then blacklisted for 2 trading days" in c.get(f"/bots/{bot['id']}/events").json()[-1]["message"]
    assert c.patch(f"/bots/{bot['id']}/dip", json={"reenable_days": 3}).json()["reenable_days"] == 3
    assert c.patch(f"/bots/{bot['id']}/dip", json={"reenable_days": -1}).status_code == 422
    w = {x["symbol"]: x for x in c.post(f"/bots/{bot['id']}/watchlist/A/blacklist").json()["watchlist"]}
    assert w["A"]["status"] == "blacklisted" and w["A"]["reenable_on"] is None
    assert c.post("/bots/dip", json={**BODY, "symbols": ["C"]}).json()["reenable_days"] == 0


def test_the_rules_and_the_news_switch_change_while_it_runs(api):
    c, _, _ = api
    bot = c.post("/bots/dip", json=BODY).json()
    r = c.patch(f"/bots/{bot['id']}/dip", json={"news": True, "drop_pct": 0.08, "interval": "5m"})
    assert r.status_code == 200 and (r.json()["news"], r.json()["drop_pct"], r.json()["interval"]) == (True, 0.08, "5m")
    r = c.patch(f"/bots/{bot['id']}/dip", json={"interval": "1d"})  # with a window in hours
    assert r.status_code == 422 and "not hours" in r.text
    r = c.patch(f"/bots/{bot['id']}", json={"strategy": "momentum"})
    assert r.status_code == 422 and "/dip" in r.text
    assert c.patch(f"/bots/{bot['id']}", json={"name": "Dips", "stop_pct": 0.07}).status_code == 200


def test_dip_bots_are_checked_and_real_money_needs_a_yes(api, monkeypatch):
    c, _, _ = api
    assert c.post("/bots/dip", json={**BODY, "symbols": ["A", "BTC-USD"]}).status_code == 422
    assert c.post("/bots/dip", json={**BODY, "symbols": []}).status_code == 422
    r = c.post("/bots/dip", json={**BODY, "interval": "5m", "lookback": 60, "lookback_unit": "days"})
    assert r.status_code == 422 and "at most 40 trading days" in r.text
    r = c.post("/bots/dip", json={**BODY, "symbols": ["A", "ZZZZ"]})
    assert r.status_code == 422 and "no prices for ZZZZ" in r.text
    r = c.post("/bots/dip", json={**BODY, "broker": "alpaca-live", "confirm_live": True})
    assert r.status_code == 422 and "ALLOW_LIVE_TRADING" in r.text  # switched off on the server: no real money
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    r = c.post("/bots/dip", json={**BODY, "broker": "alpaca-live"})
    assert r.status_code == 422 and "confirm_live" in r.text
    r = c.post("/bots/dip", json={**BODY, "broker": "alpaca-live", "confirm_live": True})
    assert r.status_code == 201 and r.json()["live"] is True
    created = c.get(f"/bots/{r.json()['id']}/events").json()[-1]
    assert created["level"] == "warning" and "(REAL MONEY)" in created["message"]


def test_trading_outside_regular_hours_is_for_alpaca_and_real_money_needs_its_own_yes(api, monkeypatch):
    c, _, _ = api
    r = c.post("/bots/dip", json={**BODY, "extended_hours": True})  # the built-in simulator has no such hours
    assert r.status_code == 422 and "needs an Alpaca account" in r.text
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    assert {b["name"]: b["extended_hours"] for b in real_catalog()} == {
        "paper": False, "alpaca-paper": True, "alpaca-live": True}
    paper = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper", "extended_hours": True})
    assert paper.status_code == 201 and paper.json()["extended_hours"] is True
    assert "also trades outside regular hours" in c.get(f"/bots/{paper.json()['id']}/events").json()[-1]["message"]
    live_body = {**BODY, "symbols": ["c"], "broker": "alpaca-live", "confirm_live": True}
    r = c.post("/bots/dip", json={**live_body, "extended_hours": True})
    assert r.status_code == 422 and "confirm_extended_hours" in r.text
    live = c.post("/bots/dip", json=live_body).json()
    assert live["extended_hours"] is False
    r = c.patch(f"/bots/{live['id']}/dip", json={"extended_hours": True})
    assert r.status_code == 422 and "confirm_extended_hours" in r.text
    assert c.get(f"/bots/{live['id']}").json()["extended_hours"] is False  # refused: nothing changed
    r = c.patch(f"/bots/{live['id']}/dip", json={"extended_hours": True, "confirm_extended_hours": True})
    assert r.status_code == 200 and r.json()["extended_hours"] is True
    changed = c.get(f"/bots/{live['id']}/events").json()[0]  # newest first
    assert changed["level"] == "warning" and "REAL MONEY: trades outside regular hours" in changed["message"]
    r = c.patch(f"/bots/{live['id']}/dip", json={"extended_hours": False})  # back to regular hours: no yes needed
    assert r.status_code == 200 and r.json()["extended_hours"] is False
    sim = c.post("/bots/dip", json={**BODY, "symbols": ["c"]}).json()
    r = c.patch(f"/bots/{sim['id']}/dip", json={"extended_hours": True})
    assert r.status_code == 422 and "needs an Alpaca account" in r.text


def test_run_now_trades_outside_regular_hours_only_for_a_bot_that_does(api, monkeypatch):
    c, clock, broker = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    ext = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper", "extended_hours": True}).json()
    regular = c.post("/bots/dip", json={**BODY, "symbols": ["c"], "broker": "alpaca-paper"}).json()
    clock["t"] = broker.now = at(1, 15, day=3)  # Monday 21:15 New York: overnight
    d = c.post(f"/bots/{ext['id']}/run").json()
    assert d["action"] == "BUY" and d["steps"][1] == "Overnight: limit orders 1% past the price"
    assert broker.sent == [("BUY", "A", 48)] and broker.limits == [104.03]
    assert c.post(f"/bots/{regular['id']}/run").json()["outcome"].startswith("Preview only")
    assert len(broker.sent) == 1


def test_status_says_which_part_of_the_trading_week_it_is(api):
    """The header shows Pre-market / After-hours / Overnight session from this, and the bot page's Run now trades then
    for a bot trading 23/5."""
    c, clock, _ = api
    for t, part in ((at(1, 15, day=3), "overnight"),  # Monday 21:15 New York
                    (at(8, 30, day=3), "pre"),  # Tuesday 04:30
                    (at(14, 0, day=3), "regular"),
                    (at(21, 0, day=3), "after"),  # Tuesday 17:00
                    (at(14, 0, day=7), None)):  # Saturday
        clock["t"] = t
        s = c.get("/status").json()
        assert s["hours"] == part, t
        assert s["market_open"] is (part == "regular")
    flags = {b["name"]: b["extended_hours"] for b in c.get("/status").json()["brokers"]}
    assert flags == {"paper": False, "alpaca-paper": True, "alpaca-live": True}


def test_one_bot_per_symbol_on_a_real_account_counts_the_watchlist(api, monkeypatch):
    c, _, _ = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    bot = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper"}).json()
    assert c.post("/bots", json={"symbol": "A", "broker": "alpaca-paper"}).status_code == 409
    assert c.post("/bots", json={"symbol": "C", "broker": "alpaca-paper"}).status_code == 201
    r = c.post(f"/bots/{bot['id']}/watchlist", json={"symbols": ["C"]})
    assert r.status_code == 409 and "already trades C" in r.text


SETUP = {"symbols": ["xlk", "XLF", "xlk"], "interval": "1d", "drop_pct": 0.07, "lookback": 60, "stop_pct": 0.1,
         "reenable_days": 20, "initial_cash": 25_000, "practice": ["2016-01-01", "2020-12-31"], "exam": None,
         "period_months": None}


def test_a_setup_is_saved_under_a_name_and_replaced_by_saving_it_again(api):
    c, _, _ = api
    r = c.post("/dip/presets", json={"name": "  abc ", "config": SETUP})
    assert r.status_code == 200, r.text
    abc = r.json()
    cfg = abc["config"]
    assert abc["name"] == "abc" and cfg["symbols"] == ["XLK", "XLF"] and cfg["lookback"] == 60  # longer than a bot's feed
    assert (cfg["practice"], cfg["exam"], cfg["rebound"], cfg["rebound_pct"]) == (["2016-01-01", "2020-12-31"], None, True, 0.01)
    c.post("/dip/presets", json={"name": "Big dips", "config": {**SETUP, "drop_pct": 0.15}})
    assert [p["name"] for p in c.get("/dip/presets").json()] == ["abc", "Big dips"]  # by name, ignoring case

    again = c.post("/dip/presets", json={"name": "ABC", "config": {**SETUP, "stop_pct": 0.05, "period_months": 3}}).json()
    assert again["id"] == abc["id"] and again["name"] == "ABC" and again["config"]["stop_pct"] == 0.05
    assert again["config"]["period_months"] == 3  # "the last 3 months", recounted from the day it is loaded
    assert len(c.get("/dip/presets").json()) == 2

    assert c.delete(f"/dip/presets/{abc['id']}").status_code == 204
    assert [p["name"] for p in c.get("/dip/presets").json()] == ["Big dips"]
    assert c.delete(f"/dip/presets/{abc['id']}").status_code == 404


def test_a_saved_setup_is_checked(api):
    c, _, _ = api
    assert c.post("/dip/presets", json={"name": " ", "config": SETUP}).status_code == 422
    assert c.post("/dip/presets", json={"name": "x", "config": {**SETUP, "symbols": ["BTC-USD"]}}).status_code == 422
    assert c.post("/dip/presets", json={"name": "x", "config": {**SETUP, "drop_pct": 0}}).status_code == 422
    r = c.post("/dip/presets", json={"name": "x", "config": {**SETUP, "lookback_unit": "hours"}})
    assert r.status_code == 422 and "not hours" in r.text
    assert c.post("/dip/presets", json={"name": "x", "config": {**SETUP, "period_months": 0}}).status_code == 422
    r = c.post("/dip/presets", json={"name": "x", "config": {**SETUP, "exam": ["2021-01-01", "2020-01-01"]}})
    assert r.status_code == 422 and "end after it starts" in r.text
    assert c.get("/dip/presets").json() == []


STUDY = {"name": " Sweep  1 ", "description": "drop 3-7%", "periods": {"practice": ["2025-07-09", "2026-01-08"],
                                                                        "exam": ["2026-01-09", "2026-10-09"]}}


def one_setup(code: str, score: float | None, **kw) -> dict:
    return {"code": code, "name": f"{code} ETFs 4%/5d", "watchlist": "ETFs", "config": SETUP, "score": score,
            "results": {"practice": {"total_return_pct": 3.2}, "exam": {"total_return_pct": score}},
            "detail": {"exam": {"curve": [["2026-01-09", 400, 400]]}}, **kw}


def test_a_study_keeps_its_tests_best_first_and_their_curves_on_demand(api):
    c, _, _ = api
    r = c.put("/dip/studies", json=STUDY)
    assert r.status_code == 200, r.text
    study = r.json()
    assert (study["name"], study["tests"], study["periods"]["exam"]) == ("Sweep 1", 0, ["2026-01-09", "2026-10-09"])
    r = c.post(f"/dip/studies/{study['id']}/tests",
               json=[one_setup("T1", 1.5), one_setup("T2", None), one_setup("T3", 4.0, pick=1, extra="skip dips after earnings",
                                                                                     quarters={"won": 9, "of": 12, "worst": -4.2, "returns": [1.0] * 12})])
    assert r.status_code == 200, r.text
    assert r.json()["tests"] == 3
    grid = c.get(f"/dip/studies/{study['id']}/tests").json()
    tests = grid["items"]
    assert grid["total"] == 3 and [t["code"] for t in tests] == ["T3", "T1", "T2"]  # the pick, then best score, none last
    assert tests[0]["pick"] == 1 and tests[0]["config"]["symbols"] == ["XLK", "XLF"] and "detail" not in tests[0]
    assert (tests[0]["extra"], tests[1]["extra"]) == ("skip dips after earnings", None)
    assert (tests[0]["quarters"]["won"], tests[1]["quarters"]) == (9, None)
    one = c.get(f"/dip/tests/{tests[0]['id']}").json()
    assert one["detail"]["exam"]["curve"] == [["2026-01-09", 400, 400]]
    assert c.get("/dip/tests/999").status_code == 404

    # The same code again replaces that test; a study saved again under its name starts over
    c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T1", 9.0)])
    assert [t["code"] for t in c.get(f"/dip/studies/{study['id']}/tests?sort=score&order=desc").json()["items"]] == ["T1", "T3", "T2"]
    again = c.put("/dip/studies", json={**STUDY, "name": "sweep 1", "description": "again"}).json()
    assert (again["id"], again["tests"], again["description"]) == (study["id"], 0, "again")
    assert [s["name"] for s in c.get("/dip/studies").json()] == ["sweep 1"]

    assert c.delete(f"/dip/studies/{study['id']}").status_code == 204
    assert c.get("/dip/studies").json() == [] and c.get(f"/dip/studies/{study['id']}/tests").status_code == 404


def grid_test(code: str, watchlist: str, drop: float, stop: float, score: float | None, practice: dict, exam: dict,
              stress: dict, **kw) -> dict:
    window = lambda x: {"max_drawdown_pct": -5.0, "num_trades": 10, **x}  # noqa: E731
    return {"code": code, "name": f"{code} {watchlist}", "watchlist": watchlist, "score": score,
            "config": {**SETUP, "drop_pct": drop, "stop_pct": stop, **kw.pop("config", {})},
            "results": {"practice": window(practice), "exam": window(exam), "stress": window(stress)}, **kw}


GRID = [  # five tests of a study with three windows; A and C are its picks
    grid_test("A", "ETFs", 0.03, 0.2, 5.0, {"total_return_pct": 10, "alpha_vs_buy_hold_pct": 2},
              {"total_return_pct": 5, "alpha_vs_buy_hold_pct": 1}, {"total_return_pct": -3}, pick=2),
    grid_test("B", "ETFs", 0.03, 0.1, 7.0, {"total_return_pct": 8, "alpha_vs_buy_hold_pct": -1},
              {"total_return_pct": 7, "alpha_vs_buy_hold_pct": 3}, {"total_return_pct": 1}),
    grid_test("C", "Chips", 0.05, 0.2, -2.0, {"total_return_pct": -2}, {"total_return_pct": 12}, {"total_return_pct": 0},
              pick=1, config={"symbols": ["NVDA", "AMD"]}),
    grid_test("D", "Chips", 0.05, 0.1, None, {"total_return_pct": 4}, {"error": "no prices"}, {"total_return_pct": 2}),
    grid_test("E", "ETFs", 0.05, 0.2, 1.0, {"total_return_pct": 1}, {"total_return_pct": 2}, {"total_return_pct": 2},
              quarters={"won": 9, "of": 12, "worst": -4.2, "returns": [1.0] * 12}),
]


def test_the_grid_is_filtered_sorted_and_paged_by_the_server(api):
    c, _, _ = api
    study = c.put("/dip/studies", json={**STUDY, "periods": {**STUDY["periods"], "stress": ["2024-07-09", "2025-04-08"]}}).json()
    assert c.post(f"/dip/studies/{study['id']}/tests", json=GRID).status_code == 200
    url = f"/dip/studies/{study['id']}/tests"

    def codes(query: str = "", total: int | None = None) -> list[str]:
        r = c.get(f"{url}?{query}")
        assert r.status_code == 200, r.text
        if total is not None:
            assert r.json()["total"] == total
        return [t["code"] for t in r.json()["items"]]

    assert codes(total=5) == ["C", "A", "B", "E", "D"]  # the picks in order, then the best score, no score last
    assert codes("offset=1&limit=2", total=5) == ["A", "B"]
    assert codes("sort=score&order=desc") == ["B", "A", "E", "C", "D"]
    assert codes("sort=score&order=asc") == ["C", "E", "A", "B", "D"]  # a missing number is last either way
    assert codes("sort=exam-ret&order=desc") == ["C", "B", "A", "E", "D"]  # D's exam failed
    assert codes("sort=calm&order=desc") == ["B", "A", "E", "C", "D"]  # the weaker of practice, exam per 1% of drop
    assert codes("sort=all&order=desc") == ["B", "A", "C", "E", "D"]  # the three windows back to back
    assert codes("sort=quarters&order=desc") == ["E", "C", "A", "B", "D"]  # only E has them: the rest keep their order
    assert codes("sort=stop&order=asc") == ["B", "D", "C", "A", "E"]  # ties keep the default order
    assert codes("sort=pick&order=desc") == ["A", "C", "B", "E", "D"]
    assert codes("sort=name&order=desc") == ["E", "D", "C", "B", "A"]

    assert codes("picks=true", total=2) == ["C", "A"]
    assert codes("profit_both=true") == ["A", "B", "E"]  # practice and exam both up
    assert codes("beat_both=true") == ["A"]  # and beat buy & hold in both
    assert codes("q=nvda") == ["C"] and codes("q=chips") == ["C", "D"]
    assert codes("filters=" + quote('{"watchlist": ["Chips"]}')) == ["C", "D"]
    assert codes("filters=" + quote('{"stop": [0.1]}')) == ["B", "D"]
    assert codes("filters=" + quote('{"watchlist": ["ETFs"], "stop": [0.2]}') + "&sort=score&order=desc", total=2) == ["A", "E"]
    # Sector badges from each test's symbols, as a bot with them would get: a test with any of the chosen ones stays
    assert {t["code"]: t["sectors"] for t in c.get(url).json()["items"]} == {
        "A": ["Tech", "Financials"], "B": ["Tech", "Financials"], "C": ["Chips"], "D": ["Tech", "Financials"],
        "E": ["Tech", "Financials"]}  # D is named Chips but holds SETUP's XLK and XLF
    assert codes("filters=" + quote('{"sector": ["Chips"]}'), total=1) == ["C"]
    assert codes("filters=" + quote('{"sector": ["Financials", "Energy"]}')) == ["A", "B", "E", "D"]
    assert codes("filters=" + quote('{"sector": ["Chips", "Tech"], "stop": [0.1]}')) == ["B", "D"]

    assert c.get(f"{url}?sort=bear-ret").status_code == 422  # no such window
    assert c.get(f"{url}?filters=nope").status_code == 422
    assert c.get(f"{url}?limit=500").status_code == 422
    assert c.get("/dip/studies/999/tests").status_code == 404

    s = c.get(f"/dip/studies/{study['id']}/summary").json()
    assert (s["tests"], s["made_money_both"], s["beat_hold_both"], s["has_quarters"]) == (5, 3, 1, True)
    assert (s["watchlists"], s["extras"]) == (["Chips", "ETFs"], [])
    assert s["sectors"] == ["Tech", "Financials", "Chips"]  # the most common first
    assert s["rules"] == {"drop": [{"value": 0.03, "text": "3%"}, {"value": 0.05, "text": "5%"}],
                          "stop": [{"value": 0.1, "text": "10%"}, {"value": 0.2, "text": "20%"}]}  # only what differs
    # Like for like: A and B differ only in the stop (7 vs 5 around 6), A and E only in the fall (5 vs 1 around 3), C and
    # E only in the watchlist (-2 vs 1 around -0.5); D has no score
    assert s["effects"] == [
        {"key": "watchlist", "cells": [{"label": "Chips", "median": -1.5, "n": 1}, {"label": "ETFs", "median": 1.5, "n": 1}]},
        {"key": "drop", "cells": [{"label": "3%", "median": 2.0, "n": 1}, {"label": "5%", "median": -2.0, "n": 1}]},
        {"key": "stop", "cells": [{"label": "10%", "median": 1.0, "n": 1}, {"label": "20%", "median": -1.0, "n": 1}]},
    ]

    # New results for a test: the next page and summary see them
    c.post(f"/dip/studies/{study['id']}/tests", json=[{**GRID[4], "score": 50.0}])
    assert codes("sort=score&order=desc")[0] == "E"
    assert c.get(f"/dip/studies/{study['id']}/summary").json()["effects"][1]["cells"][1]["median"] == 22.5  # 5% fall: E 50 vs A 5


def test_a_tests_sectors_come_from_yahoo_for_a_symbol_not_listed(api):
    c, _, _ = api
    with SessionLocal() as s:
        s.add(SymbolSector(symbol="ZZZZ", sector="Energy"))
        s.commit()
    study = c.put("/dip/studies", json=STUDY).json()
    url = f"/dip/studies/{study['id']}/tests"
    c.post(url, json=[one_setup("T1", 1.0, config={**SETUP, "symbols": ["ZZZZ"]}),
                      one_setup("T2", 2.0, config={**SETUP, "symbols": ["QQQQ"]})])  # unknown anywhere: no badge
    assert {t["code"]: t["sectors"] for t in c.get(url).json()["items"]} == {"T1": ["Energy"], "T2": []}
    assert c.get(f"/dip/studies/{study['id']}/summary").json()["sectors"] == ["Energy"]
    assert [t["code"] for t in c.get(url + "?filters=" + quote('{"sector": ["Energy"]}')).json()["items"]] == ["T1"]


def test_a_study_and_its_tests_are_checked(api):
    c, _, _ = api
    assert c.put("/dip/studies", json={**STUDY, "name": " "}).status_code == 422
    assert c.put("/dip/studies", json={**STUDY, "periods": {}}).status_code == 422
    study = c.put("/dip/studies", json=STUDY).json()
    assert c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T1", 1.0), one_setup("T1", 2.0)]).status_code == 422
    bad = one_setup("T2", 1.0, config={**SETUP, "drop_pct": 0})
    assert c.post(f"/dip/studies/{study['id']}/tests", json=[bad]).status_code == 422
    assert c.post("/dip/studies/999/tests", json=[one_setup("T1", 1.0)]).status_code == 404


def test_a_bot_started_from_a_tested_setup_keeps_a_copy_of_its_name_and_results(api):
    c, _, _ = api
    study = c.put("/dip/studies", json=STUDY).json()
    results = {"practice": {"total_return_pct": 3.2, "max_drawdown_pct": -5.5, "num_trades": 12, "sharpe": 1.1},
               "exam": {"total_return_pct": 4.0, "buy_hold_return_pct": 2.5, "win_rate_pct": 80.0}}
    c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T3", 4.0, pick=2, note="the best of the ETFs", results=results)])
    test = c.get(f"/dip/studies/{study['id']}/tests").json()["items"][0]

    r = c.post("/bots/dip", json={**BODY, "setup_test_id": test["id"]})
    assert r.status_code == 201, r.text
    bot = r.json()
    setup = bot["setup"]
    assert (setup["test_id"], setup["code"], setup["name"], setup["study"], setup["study_id"]) == (
        test["id"], "T3", "T3 ETFs 4%/5d", "Sweep 1", study["id"])
    assert (setup["strategy"], setup["watchlist"], setup["score"], setup["pick"], setup["note"]) == ("dip", "ETFs", 4.0, 2, "the best of the ETFs")
    assert setup["periods"] == {"practice": ["2025-07-09", "2026-01-08"], "exam": ["2026-01-09", "2026-10-09"]}
    assert setup["results"] == {"practice": {"total_return_pct": 3.2, "max_drawdown_pct": -5.5, "num_trades": 12},  # no sharpe, curves
                                "exam": {"total_return_pct": 4.0, "buy_hold_return_pct": 2.5, "win_rate_pct": 80.0}}
    assert setup["config"]["symbols"] == ["XLK", "XLF"] and setup["config"]["stop_pct"] == 0.1 and setup["started_at"]
    assert bot["universe"] == ["A", "B"]  # the bot keeps the rules it was made with: the copy only remembers the test
    assert "Started from the tested setup T3 ETFs 4%/5d (Sweep 1)." in c.get(f"/bots/{bot['id']}/events").text

    # A copy: the study replaced (its tests dropped), the bot still has it, on its page and in the list
    c.put("/dip/studies", json={**STUDY, "description": "again"})
    assert c.get(f"/bots/{bot['id']}").json()["setup"]["name"] == "T3 ETFs 4%/5d"
    assert [b["setup"] and b["setup"]["code"] for b in c.get("/bots").json()] == ["T3"]
    r = c.post("/bots/dip", json={**BODY, "setup_test_id": test["id"]})  # that test is gone now
    assert r.status_code == 422 and "not found" in r.text
    assert c.post("/bots/dip", json=BODY).json()["setup"] is None  # not from a test
    assert c.post("/bots/dip", json={**BODY, "setup_test_id": 0}).status_code == 422


def test_a_tested_setup_starts_only_a_bot_of_its_own_kind(api):
    c, _, _ = api
    rot = c.put("/dip/studies", json={**STUDY, "name": "Rotation sweep", "strategy": "rotation"}).json()
    config = {"symbols": ["A", "B", "C"], "top_n": 2, "lookback_months": 12, "skip_months": 1, "abs_filter": True,
              "fractional": True, "initial_cash": 400}
    assert c.post(f"/dip/studies/{rot['id']}/tests", json=[one_setup("M1", 5.0, config=config)]).status_code == 200
    test = c.get(f"/dip/studies/{rot['id']}/tests").json()["items"][0]
    r = c.post("/bots/dip", json={**BODY, "setup_test_id": test["id"]})
    assert r.status_code == 422 and "is a rotation setup, not a dip one" in r.text
    r = c.post("/bots/rotation", json={"universe": ["A", "B", "C"], "top_n": 2, "allocated_cash": 10_000, "setup_test_id": test["id"]})
    assert r.status_code == 201, r.text
    bot = r.json()
    assert (bot["setup"]["code"], bot["setup"]["strategy"], bot["setup"]["config"]["top_n"]) == ("M1", "rotation", 2)
    assert "Started from the tested setup M1 ETFs 4%/5d (Rotation sweep)." in c.get(f"/bots/{bot['id']}/events").text

    # Saved from the bot, it is a rotation setup, and starts only a rotation bot
    saved = c.post(f"/bots/{bot['id']}/setup/save", json={"name": "Momentum M1"}).json()
    assert (saved["strategy"], saved["config"]["top_n"], saved["setup"]["code"]) == ("rotation", 2, "M1")
    assert [p["name"] for p in c.get("/rotation/presets").json()] == ["Momentum M1"] and c.get("/dip/presets").json() == []
    r = c.post("/bots/rotation", json={"universe": ["A", "B", "C"], "top_n": 2, "setup_preset_id": saved["id"]})
    assert r.status_code == 201 and r.json()["setup"]["code"] == "M1"
    r = c.post("/bots/dip", json={**BODY, "setup_preset_id": saved["id"]})
    assert r.status_code == 422 and "is a momentum rotation setup, not a dip buyer one" in r.text


def _tested_bot(c, **kw) -> tuple[dict, dict]:
    """A study with one test (T3), and a dip bot started from it: (the test, the bot)."""
    study = c.put("/dip/studies", json=STUDY).json()
    results = {"practice": {"total_return_pct": 3.2, "num_trades": 12}, "exam": {"total_return_pct": 4.0}}
    c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T3", 4.0, results=results, **kw)])
    test = c.get(f"/dip/studies/{study['id']}/tests").json()["items"][0]
    r = c.post("/bots/dip", json={**BODY, "setup_test_id": test["id"]})
    assert r.status_code == 201, r.text
    return test, r.json()


def test_a_bots_tested_setup_is_saved_with_its_results_and_starts_a_new_bot_from_it(api):
    c, _, _ = api
    test, bot = _tested_bot(c)
    c.put("/dip/studies", json={**STUDY, "description": "again"})  # the study replaced: the bot's copy is what's saved

    r = c.post(f"/bots/{bot['id']}/setup/save", json={"name": "  Best  ETFs "})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert (saved["name"], saved["strategy"], saved["config"]["symbols"], saved["config"]["stop_pct"]) == ("Best ETFs", "dip", ["XLK", "XLF"], 0.1)
    assert saved["config"]["rebound"] is True  # a rule the test didn't name gets its default, as in the forms
    setup = saved["setup"]
    assert (setup["test_id"], setup["code"], setup["study"], setup["started_at"]) == (test["id"], "T3", "Sweep 1", None)
    assert setup["results"]["practice"] == {"total_return_pct": 3.2, "num_trades": 12}
    assert [(p["name"], p["setup"]["code"]) for p in c.get("/dip/presets").json()] == [("Best ETFs", "T3")]

    # Later: a new bot from the saved setup keeps that tested setup, like one started from Test results
    r = c.post("/bots/dip", json={**BODY, "setup_preset_id": saved["id"]})
    assert r.status_code == 201, r.text
    new = r.json()
    assert (new["setup"]["code"], new["setup"]["name"], new["setup"]["switched"]) == ("T3", "T3 ETFs 4%/5d", False)
    assert new["setup"]["started_at"] and "Started from the tested setup T3 ETFs 4%/5d (Sweep 1)." in c.get(f"/bots/{new['id']}/events").text

    # Refused: a bot not from a test, a missing bot or name, both links at once, a saved setup without a test
    plain = c.post("/bots/dip", json=BODY).json()
    assert c.post(f"/bots/{plain['id']}/setup/save", json={"name": "x"}).status_code == 404
    assert c.post("/bots/999/setup/save", json={"name": "x"}).status_code == 404
    assert c.post(f"/bots/{bot['id']}/setup/save", json={"name": " "}).status_code == 422
    r = c.post("/bots/dip", json={**BODY, "setup_preset_id": saved["id"], "setup_test_id": test["id"]})
    assert r.status_code == 422 and "not several" in r.text
    form = c.post("/dip/presets", json={"name": "From a form", "config": SETUP}).json()
    assert form["setup"] is None
    r = c.post("/bots/dip", json={**BODY, "setup_preset_id": form["id"]})
    assert r.status_code == 422 and "wasn't saved from a tested setup" in r.text
    r = c.post("/bots/rotation", json={"universe": ["A", "B", "C"], "top_n": 2, "setup_preset_id": saved["id"]})
    assert r.status_code == 422 and "is a dip buyer setup, not a momentum rotation one" in r.text

    # Saved again from a form under its name, it is that form's setup now: no test results of its own
    again = c.post("/dip/presets", json={"name": "best etfs", "config": SETUP}).json()
    assert again["id"] == saved["id"] and again["setup"] is None


def test_test_results_saves_a_setup_with_its_test(api):
    c, _, _ = api
    test, _ = _tested_bot(c)
    r = c.post("/dip/presets", json={"name": "T3", "config": SETUP, "test_id": test["id"]})
    assert r.status_code == 200, r.text
    assert (r.json()["setup"]["code"], r.json()["setup"]["results"]["exam"]) == ("T3", {"total_return_pct": 4.0})
    assert c.post("/dip/presets", json={"name": "x", "config": SETUP, "test_id": 999}).status_code == 422
    r = c.post("/rotation/presets", json={"name": "y", "test_id": test["id"], "config": {
        "symbols": ["A", "B", "C"], "top_n": 2, "lookback_months": 12, "skip_months": 1, "abs_filter": True, "fractional": True}})
    assert r.status_code == 422 and "is a dip setup, not a rotation one" in r.text


def test_saved_setups_are_listed_with_their_sector_badges_and_a_tested_ones_all(api):
    """The Saved tests tab shows the setups saved from every study together: each with its sector badges, and a tested
    one with its All (its full windows back to back), worked out when listed, as for a bot."""
    c, _, _ = api
    periods = {**STUDY["periods"], "stress": ["2024-10-09", "2025-07-08"], "bear": ["2022-01-03", "2022-09-30"]}
    study = c.put("/dip/studies", json={**STUDY, "periods": periods}).json()
    results = {"practice": {"total_return_pct": 10.0, "buy_hold_return_pct": 20.0}, "exam": {"total_return_pct": 10.0, "buy_hold_return_pct": 20.0},
               "stress": {"total_return_pct": -10.0, "buy_hold_return_pct": 0.0},
               "bear": {"total_return_pct": -50.0, "buy_hold_return_pct": -30.0}}  # a window only some tests have: not part of All
    c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T3", 10.0, results=results)])
    test = c.get(f"/dip/studies/{study['id']}/tests").json()["items"][0]
    assert c.post("/dip/presets", json={"name": "Tested", "config": SETUP, "test_id": test["id"]}).status_code == 200
    c.post("/dip/presets", json={"name": "Form", "config": {**SETUP, "symbols": ["XLE", "XOM", "CVX", "AAPL"]}})

    listed = {p["name"]: p for p in c.get("/dip/presets").json()}
    tested, form = listed["Tested"], listed["Form"]
    assert tested["setup"]["all"] == pytest.approx(8.9)  # 0.9 x 1.1 x 1.1 - 1
    assert tested["setup"]["all_buy_hold"] == pytest.approx(44.0)  # 1.0 x 1.2 x 1.2 - 1
    assert (tested["setup"]["study"], tested["setup"]["periods"]) == ("Sweep 1", periods)
    assert tested["sectors"] == ["Tech", "Financials"] and form["sectors"] == ["Energy", "Tech"]
    assert form["setup"] is None
    # Two windows or fewer can't be chained: no All, as in the grid
    c.put("/dip/studies", json={**STUDY, "name": "Sweep 2"})
    two = c.get("/dip/studies").json()[0]
    c.post(f"/dip/studies/{two['id']}/tests", json=[one_setup("T4", 4.0)])
    t4 = c.get(f"/dip/studies/{two['id']}/tests").json()["items"][0]
    c.post("/dip/presets", json={"name": "Two windows", "config": SETUP, "test_id": t4["id"]})
    assert {p["name"]: p for p in c.get("/dip/presets").json()}["Two windows"]["setup"]["all"] is None
    # The rotation's list has them too
    c.post("/rotation/presets", json={"name": "M", "config": {"symbols": ["SPY", "QQQ", "TLT"], "top_n": 2, "lookback_months": 12,
                                                                  "skip_months": 1, "abs_filter": True, "fractional": True}})
    assert c.get("/rotation/presets").json()[0]["sectors"] == ["Broad market", "Bonds"]


def test_a_running_dip_bot_switches_to_a_saved_setup_its_rules_watchlist_and_tested_setup(api, monkeypatch):
    c, clock, broker = api
    _, tested = _tested_bot(c)
    saved = c.post(f"/bots/{tested['id']}/setup/save", json={"name": "Best ETFs"}).json()
    bot = c.post("/bots/dip", json=BODY).json()  # watches A and B, not from a test
    clock["t"] = broker.now = OPEN
    assert c.post(f"/bots/{bot['id']}/run").json()["action"] == "BUY"  # holds A
    clock["t"] = broker.now = CLOSED
    switch = {"stop_pct": 0.1, "reenable_days": 20, "symbols": ["b", "c"], "setup_preset_id": saved["id"]}

    # Anything refused leaves the bot as it was: a symbol without prices, one another bot keeps to itself
    r = c.patch(f"/bots/{bot['id']}/dip", json={**switch, "symbols": ["B", "ZZZZ"]})
    assert r.status_code == 422 and "no prices for ZZZZ" in r.text
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    other = c.post("/bots/dip", json={**BODY, "symbols": ["A"], "broker": "alpaca-paper"}).json()
    single = c.post("/bots", json={"symbol": "C", "broker": "alpaca-paper"}).json()
    r = c.patch(f"/bots/{other['id']}/dip", json={**switch, "symbols": ["A", "C"]})
    assert r.status_code == 409 and "already trades C" in r.text
    assert c.post(f"/bots/{single['id']}/archive").status_code == 200
    after = c.get(f"/bots/{bot['id']}").json()
    assert (after["stop_pct"], after["setup"], [w["symbol"] for w in after["watchlist"]]) == (0.05, None, ["A", "B"])

    r = c.patch(f"/bots/{bot['id']}/dip", json=switch)
    assert r.status_code == 200, r.text
    now = r.json()
    assert (now["stop_pct"], now["reenable_days"], [w["symbol"] for w in now["watchlist"]]) == (0.1, 20, ["B", "C"])
    held = now["holdings"][0]
    assert (held["symbol"], held["on_watchlist"], held["stop_price"]) == ("A", False, 97.85)  # still exits as it was bought
    setup = now["setup"]
    assert (setup["code"], setup["switched"], setup["started_at"] is not None) == ("T3", True, True)
    assert now["universe"] == ["A", "B"]  # the buy & hold benchmark keeps the watchlist it started with
    events = [e["message"] for e in c.get(f"/bots/{bot['id']}/events").json()]
    assert events[:3] == ["Switched to the saved setup “Best ETFs”: its tested setup is now T3 ETFs 4%/5d (Sweep 1)",
                          "Watchlist: added C; removed A (still held: A exits at the target or stop)",
                          "Changed: stop_pct 0.05 → 0.1, reenable_days 0 → 20"]

    # The same again changes nothing and logs nothing; the rules alone leave the watchlist and tested setup alone
    c.patch(f"/bots/{bot['id']}/dip", json=switch)
    r = c.patch(f"/bots/{bot['id']}/dip", json={"stop_pct": 0.12})
    assert ([w["symbol"] for w in r.json()["watchlist"]], r.json()["setup"]["code"]) == (["B", "C"], "T3")
    assert len(c.get(f"/bots/{bot['id']}/events").json()) == len(events) + 1
    assert c.patch(f"/bots/{bot['id']}/dip", json={"symbols": []}).status_code == 422


def test_a_setup_saved_from_test_results_before_they_kept_their_test_gets_it_back(api):
    """Saved setups from before 2026-10-27 kept only the rules, so switching a bot to one left its old tested setup.
    At startup the test with the same name and rules is linked again."""
    c, _, _ = api
    tests = {}
    for name in ("Sweep 1", "Sweep 2"):  # Sweep 2 tested T3 again later
        study = c.put("/dip/studies", json={**STUDY, "name": name}).json()
        c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T3", 4.0), one_setup("T4", 5.0, config={**SETUP, "stop_pct": 0.2})])
        tests[name] = {t["code"]: t["id"] for t in c.get(f"/dip/studies/{study['id']}/tests").json()["items"]}
    # Saved before they kept their test: T3 as tested, T4 with a rule changed, and one from a form
    saved = {n: c.post("/dip/presets", json={"name": n, "config": SETUP}).json() for n in ("T3 ETFs 4%/5d", "T4 ETFs 4%/5d", "Mine")}
    assert all(p["setup"] is None for p in saved.values())

    def link(studies_at: tuple[int, int], saved_at: int) -> int:
        """Run the startup link with Sweep 1 and 2 made on these days of October, the setups saved on that day."""
        with SessionLocal() as s:
            for study, day in zip(s.scalars(select(DipStudy).order_by(DipStudy.id)), studies_at):
                study.created_at = datetime(2026, 10, day, tzinfo=timezone.utc)
            for p in s.scalars(select(DipPreset)):
                p.updated_at = datetime(2026, 10, saved_at, tzinfo=timezone.utc)
            s.commit()
            return main.link_saved_setups(s)

    assert link((1, 3), saved_at=2) == 1
    setups = {p["name"]: p["setup"] for p in c.get("/dip/presets").json()}
    assert (setups["T3 ETFs 4%/5d"]["test_id"], setups["T3 ETFs 4%/5d"]["study"]) == (tests["Sweep 1"]["T3"], "Sweep 1")
    assert setups["T3 ETFs 4%/5d"]["results"]["exam"] == {"total_return_pct": 4.0}
    assert (setups["T4 ETFs 4%/5d"], setups["Mine"]) == (None, None)
    assert link((1, 3), saved_at=2) == 0  # once: a linked one is left alone

    # A running bot switched to it now switches its tested setup too
    bot = c.post("/bots/dip", json=BODY).json()
    r = c.patch(f"/bots/{bot['id']}/dip", json={"setup_preset_id": saved["T3 ETFs 4%/5d"]["id"]})
    assert r.status_code == 200, r.text
    assert (r.json()["setup"]["code"], r.json()["setup"]["study"], r.json()["setup"]["switched"]) == ("T3", "Sweep 1", True)

    # Saved when both studies existed: the newer; both studies replaced since: the older
    for days, saved_at, study in (((1, 3), 4, "Sweep 2"), ((5, 6), 4, "Sweep 1")):
        with SessionLocal() as s:
            s.get(DipPreset, saved["T3 ETFs 4%/5d"]["id"]).setup = None
            s.commit()
        assert link(days, saved_at) == 1
        assert {p["name"]: p["setup"] for p in c.get("/dip/presets").json()}["T3 ETFs 4%/5d"]["study"] == study



def test_the_startup_links_the_old_saved_setups_and_starts_even_if_that_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "link_saved_setups", lambda s: calls.append(s) or 1)
    with TestClient(main.app):
        assert len(calls) == 1
    monkeypatch.setattr(main, "link_saved_setups", lambda s: 1 / 0)
    with TestClient(main.app) as c:
        assert c.get("/health").status_code == 200

def test_a_setups_all_is_its_windows_back_to_back_where_the_grid_has_that_column():
    periods = {"practice": ["2025-04-09", "2026-01-08"], "exam": ["2026-01-09", "2026-10-09"],
               "stress": ["2024-07-09", "2025-04-08"], "bear": ["2022-01-03", "2022-09-30"]}
    results = {"practice": {"total_return_pct": 10}, "exam": {"total_return_pct": 20}, "stress": {"total_return_pct": -10},
               "bear": {"total_return_pct": -50}}
    assert studies.all_return(periods, results) == pytest.approx(18.8)  # 1.1 × 1.2 × 0.9: the bear window isn't one of them
    assert studies.all_return({p: periods[p] for p in ("practice", "exam")}, results) is None  # two windows: no All column
    assert studies.all_return({**periods, "stress": ["2024-07-09", "2025-04-09"]}, results) is None  # overlaps the practice
    assert studies.all_return(periods, {**results, "stress": {"error": "no prices"}}) is None
    assert studies.all_return(periods, {p: r for p, r in results.items() if p != "exam"}) is None
    # Buy & hold's All: the same windows, its returns
    held = {p: {**r, "buy_hold_return_pct": b} for (p, r), b in zip(results.items(), (50, -10, 20, -40))}
    assert studies.all_return(periods, held, "buy_hold_return_pct") == pytest.approx(62.0)  # 1.5 × 0.9 × 1.2
    assert studies.alls({"periods": periods, "results": held}) == {"all": pytest.approx(18.8), "all_buy_hold": pytest.approx(62.0)}
    assert studies.alls({"periods": periods, "results": results}) == {"all": pytest.approx(18.8), "all_buy_hold": None}


def test_a_bots_setup_has_its_all_and_the_live_bots_started_from_it(api, monkeypatch):
    c, _, _ = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    study = c.put("/dip/studies", json={**STUDY, "periods": {**STUDY["periods"], "stress": ["2024-07-09", "2025-04-08"]}}).json()
    results = {"practice": {"total_return_pct": 10, "buy_hold_return_pct": 50}, "exam": {"total_return_pct": 20, "buy_hold_return_pct": -10},
               "stress": {"total_return_pct": -10, "buy_hold_return_pct": 20}}
    c.post(f"/dip/studies/{study['id']}/tests", json=[one_setup("T1", 10.0, results=results), one_setup("T2", 3.2)])
    tests = {t["code"]: t["id"] for t in c.get(f"/dip/studies/{study['id']}/tests").json()["items"]}

    def make(code: str | None, broker: str = "paper", **kw) -> int:
        r = c.post("/bots/dip", json={**BODY, "broker": broker, "setup_test_id": code and tests[code], **kw})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    sim, paper, other, plain = make("T1"), make("T1", "alpaca-paper"), make("T2", "alpaca-paper"), make(None)
    live1, live2 = make("T1", "alpaca-live", confirm_live=True), make("T1", "alpaca-live", confirm_live=True)

    def setups() -> dict[int, tuple]:
        return {b["id"]: (b["setup"] and b["setup"]["all"], b["setup_live"]) for b in c.get("/bots").json()}

    assert setups() == {sim: (pytest.approx(18.8), [live1, live2]), paper: (pytest.approx(18.8), [live1, live2]),
                        other: (None, []),  # its windows have no stress check: no All
                        plain: (None, []), live1: (pytest.approx(18.8), [live2]), live2: (pytest.approx(18.8), [live1])}
    assert c.get(f"/bots/{paper}").json()["setup_live"] == [live1, live2]  # a bot's own page too
    # Buy & hold's All beside it: holding the watchlist over the same windows, 1.5 × 0.9 × 1.2
    assert c.get(f"/bots/{paper}").json()["setup"]["all_buy_hold"] == pytest.approx(62.0)
    assert c.get(f"/bots/{other}").json()["setup"]["all_buy_hold"] is None

    assert c.post(f"/bots/{live2}/archive").status_code == 200  # an archived live bot no longer counts
    assert c.get(f"/bots/{paper}").json()["setup_live"] == [live1]
    assert setups()[sim] == (pytest.approx(18.8), [live1])


def test_money_is_added_to_a_running_bot_and_tops_up_what_it_holds(api):
    c, clock, broker = api
    bot = c.post("/bots/dip", json=BODY).json()
    clock["t"] = broker.now = OPEN
    c.post(f"/bots/{bot['id']}/run")  # buys 48 A at $103
    r = c.post(f"/bots/{bot['id']}/capital", json={"amount": 10_000, "top_up": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["capital"], out["added_cash"], out["allocated_cash"], out["cash"], out["equity"]) == (20_000, 10_000, 10_000, 15_056, 20_000)
    assert out["return_pct"] == 0.0 and out["buy_hold_return_pct"] == 0.0 and out["top_up"] is True  # money in, not profit
    ev = c.get(f"/bots/{bot['id']}/events").json()[0]
    assert (ev["kind"], ev["level"]) == ("capital", "info")
    assert ev["message"] == ("Added $10,000.00: $20,000.00 put in (started with $10,000.00). Its next check that can buy tops up "
                             "its 1 holding to a full slot of about $10,000.00 (1/2 of the equity), then buys new dips with the same slots.")
    snap = c.get(f"/bots/{bot['id']}/equity").json()[-1]
    assert (snap["equity"], snap["benchmark"]) == (20_000, 20_000)
    d = c.post(f"/bots/{bot['id']}/run").json()  # the check tops A up: 10,000 - 4,944 buys 49 more at $103
    assert d["action"] == "BUY" and d["reasoning"] == "Topped up A."
    detail = c.get(f"/bots/{bot['id']}").json()
    assert detail["holdings"][0]["shares"] == 97 and detail["top_up"] is None and detail["equity"] == 20_000
    assert sorted(o["reason"] for o in c.get(f"/bots/{bot['id']}/orders").json()) == ["dip", "top-up"]


def test_adding_money_is_checked(api):
    c, _, _ = api
    bot = c.post("/bots/dip", json=BODY).json()
    url = f"/bots/{bot['id']}/capital"
    assert c.post(url, json={"amount": 0}).status_code == 422
    assert c.post(url, json={"amount": -100}).status_code == 422
    r = c.post(url, json={"amount": 9_995_000})
    assert r.status_code == 422 and "at most $10,000,000" in r.text
    r = c.post(url, json={"amount": 500, "top_up": True})  # nothing held yet: nothing to top up
    assert r.status_code == 200 and r.json()["top_up"] is None and r.json()["capital"] == 10_500
    assert "Nothing held to top up. New buys get slots of about $5,250.00" in c.get(f"/bots/{bot['id']}/events").json()[0]["message"]
    single = c.post("/bots", json={"symbol": "A", "allocated_cash": 5_000})
    assert single.status_code == 201, single.text
    one = f"/bots/{single.json()['id']}/capital"
    r = c.post(one, json={"amount": 500, "top_up": True})
    assert r.status_code == 422 and "only a dip bot" in r.text
    r = c.post(one, json={"amount": 500})
    assert r.status_code == 200 and r.json()["capital"] == 5_500 and r.json()["cash"] == 5_500
    assert c.get(f"/bots/{single.json()['id']}/events").json()[0]["message"].endswith("Its next buy uses 100% of its cash.")
    assert c.post(f"/bots/{bot['id']}/archive").status_code == 200
    assert c.post(url, json={"amount": 100}).status_code == 409


def test_real_money_needs_a_yes_and_an_account_short_of_it_is_flagged(api, monkeypatch):
    c, _, broker = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    live = c.post("/bots/dip", json={**BODY, "broker": "alpaca-live", "confirm_live": True}).json()
    url = f"/bots/{live['id']}/capital"
    r = c.post(url, json={"amount": 1_000})
    assert r.status_code == 422 and "confirm_live" in r.text
    assert c.get(f"/bots/{live['id']}").json()["capital"] == 10_000  # refused: nothing changed
    broker.bp = 10_500.0  # the account can pay less than the 11,000 the bot will hold as cash
    r = c.post(url, json={"amount": 1_000, "confirm_live": True})
    assert r.status_code == 200 and r.json()["capital"] == 11_000
    ev = c.get(f"/bots/{live['id']}/events").json()[0]
    assert ev["level"] == "warning" and ev["message"].startswith("Added $1,000.00 of REAL MONEY: $11,000.00 put in")
    assert ("The alpaca-live account has $10,500.00 of its own money to spend, less than the $11,000.00 its bots hold as "
            "cash") in ev["message"]


def test_dip_and_rotation_bots_share_symbols_on_a_real_account_and_single_symbol_bots_dont(api, monkeypatch):
    c, _, _ = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    one = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper"})
    two = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper", "symbols": ["a", "c"]})
    assert one.status_code == 201 and two.status_code == 201, two.text
    assert c.post(f"/bots/{one.json()['id']}/watchlist", json={"symbols": ["C"]}).status_code == 200
    rot = c.post("/bots/rotation", json={"universe": ["A", "B", "C"], "top_n": 2, "allocated_cash": 10_000,
                                         "broker": "alpaca-paper"})
    assert rot.status_code == 201, rot.text  # A, B and C are the dip bots' too
    three = c.post("/bots/dip", json={**BODY, "broker": "alpaca-paper", "symbols": ["b"]})  # B: the rotation bot's too
    assert three.status_code == 201, three.text
    r = c.post("/bots", json={"symbol": "A", "broker": "alpaca-paper"})
    assert r.status_code == 409 and "already trades A" in r.text and "rejects buys" in r.text
    assert c.post("/bots", json={"symbol": "E", "broker": "alpaca-paper"}).status_code == 201  # E: nobody's
    r = c.post(f"/bots/{one.json()['id']}/watchlist", json={"symbols": ["E"]})
    assert r.status_code == 409 and "already trades E" in r.text  # a single-symbol bot's: not shared
    r = c.post("/bots/rotation", json={"universe": ["A", "E"], "top_n": 1, "allocated_cash": 10_000, "broker": "alpaca-paper"})
    assert r.status_code == 409 and "already trades E" in r.text


def test_a_live_bot_starts_from_a_paper_bots_tested_setup(api, monkeypatch):
    """A paper bot's setup popup: "Start live bot" makes a live bot that keeps the same tested setup, even after the
    study that had the test is replaced, so the paper bot shows it as traded with real money."""
    c, _, _ = api
    monkeypatch.setattr(main, "catalog", lambda: [{**b, "available": True} for b in real_catalog()])
    _, paper = _tested_bot(c)
    c.put("/dip/studies", json={**STUDY, "description": "again"})  # the test itself is gone: the bot's copy is used

    r = c.post("/bots/dip", json={**BODY, "broker": "alpaca-live", "confirm_live": True, "setup_bot_id": paper["id"]})
    assert r.status_code == 201, r.text
    live = r.json()
    assert (live["setup"]["test_id"], live["setup"]["code"], live["setup"]["name"]) == (
        paper["setup"]["test_id"], "T3", paper["setup"]["name"])
    assert live["setup"]["results"] == paper["setup"]["results"] and live["setup"]["switched"] is False
    assert live["setup"]["started_at"] >= paper["setup"]["started_at"]
    assert c.get(f"/bots/{paper['id']}").json()["setup_live"] == [live["id"]]
    assert "Started from the tested setup T3" in c.get(f"/bots/{live['id']}/events").text

    plain = c.post("/bots/dip", json=BODY).json()
    r = c.post("/bots/dip", json={**BODY, "setup_bot_id": plain["id"]})
    assert r.status_code == 422 and "has no tested setup" in r.text
    r = c.post("/bots/rotation", json={"universe": ["A", "B", "C"], "top_n": 2, "setup_bot_id": paper["id"]})
    assert r.status_code == 422 and "is a dip buyer setup, not a momentum rotation one" in r.text
    assert c.post("/bots/dip", json={**BODY, "setup_bot_id": paper["id"], "setup_preset_id": 1}).status_code == 422
