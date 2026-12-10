"""The money logic: entries, exits, accounting, safety checks, and order-state recovery."""

from datetime import datetime, timedelta, timezone

import pytest

from conftest import FakeBroker, at, make_bot, signal
from sqlalchemy import select

from app.brokers import BrokerError
from app import trader
from app.decision_client import SignalError
from app.models import Decision, EquitySnapshot, Event, Order
from app.trader import (add_capital, benchmark_value, capital, evaluate, fresh_quote, reconcile, submit_order, sync_pending,
                        watch)

T = at(19, 30)  # Monday 15:30 New York, market open


def _orders(session, bot):
    return list(session.scalars(select(Order).where(Order.bot_id == bot.id).order_by(Order.id)))


# --- Entries -------------------------------------------------------------------------------------

def test_buy_uses_position_pct_of_cash_and_sets_stop_target_from_the_fill(session):
    bot = make_bot(session, position_pct=0.5, slippage_pct=0.001, fee_pct=0.001)
    broker = FakeBroker(price=100.0, now=T, slippage_pct=0.001, fee_pct=0.001)

    d = evaluate(session, bot, broker, T, "scheduled", signal("BUY", 0.8))

    # budget 5000 / (100 * 1.001 * 1.001) = 49.9 -> 49 whole shares (same formula as the backtest)
    assert broker.submitted == [("BUY", 49)]
    fill = 100.1
    fee = round(49 * fill * 0.001, 2)
    assert bot.shares == 49
    assert bot.entry_price == fill
    assert bot.cash == round(10_000 - 49 * fill - fee, 2)
    assert bot.cost_basis == round(49 * fill + fee, 2)
    assert bot.stop_price == round(fill * 0.96, 2)
    assert bot.target_price == round(fill * 1.08, 2)
    assert bot.last_decision_date == T.date()
    assert d.outcome.startswith("BUY 49 sh filled")
    assert _orders(session, bot)[0].decision_id == d.id


def test_buy_below_min_confidence_does_nothing(session):
    bot = make_bot(session, min_confidence=0.7)
    broker = FakeBroker(now=T)
    d = evaluate(session, bot, broker, T, "scheduled", signal("BUY", 0.65))
    assert broker.submitted == []
    assert "below minimum" in d.outcome
    assert bot.last_decision_date == T.date()  # it DID decide today; it just chose not to trade


def test_buy_while_already_long_is_ignored(session):
    bot = make_bot(session, shares=10, cash=9_000, cost_basis=1_000, entry_price=100, stop_price=96, target_price=108)
    broker = FakeBroker(now=T)
    d = evaluate(session, bot, broker, T, "scheduled", signal("BUY", 0.9))
    assert broker.submitted == []
    assert "Already holding" in d.outcome


def test_buy_is_capped_by_the_real_accounts_buying_power(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    broker.bp = 1_000.0
    evaluate(session, bot, broker, T, "scheduled", signal("BUY"))
    assert broker.submitted == [("BUY", 10)]


def test_a_buy_the_account_never_takes_is_not_sent_and_emails_nobody(session, monkeypatch):
    """ET on Alpaca live (2026-11-23): a partnership the account may not buy. Sent, it came back 403 and emailed a
    problem; now it isn't sent, its order says why, and the event is routine (no email). A sale still goes out."""
    from dataclasses import replace

    from app import notify, trader
    from app.config import settings
    from app.models import Notification

    monkeypatch.setattr(notify, "settings", replace(settings, smtp_host="smtp.test", smtp_username="bot@test.dev"))
    notify.save(session, {"enabled": True, "recipients": ["me@test.dev"], "categories": ["trades", "risk", "problems"]}, T)
    bot = make_bot(session, symbol="ET", broker="alpaca-live")
    broker = FakeBroker(now=T)
    broker.held_by = {}
    broker.blocked = {"ET": "ET is a partnership"}
    evaluate(session, bot, broker, T, "scheduled", signal("BUY"))
    assert broker.submitted == [] and bot.shares == 0 and bot.cash == 10_000
    [order] = _orders(session, bot)
    assert (order.side, order.status, order.error) == ("BUY", "rejected", "ET is a partnership")
    events = list(session.scalars(select(Event).where(Event.bot_id == bot.id, Event.kind == "order")))
    assert [e.level for e in events] == ["info"] and "not sent: ET is a partnership" in events[0].message
    assert session.scalars(select(Notification)).all() == []
    paper = make_bot(session, symbol="ET")  # the simulator: no real account, nothing asked
    evaluate(session, paper, broker, T, "scheduled", signal("BUY"))
    assert broker.submitted == [("BUY", 100)] and broker.blocked_asks == ["ET"]
    broker.held_by = {"ET": 5}
    assert trader._refusal(session, bot, broker, "SELL", 1, "ET") is None  # a sale goes out: only a buy is asked about
    assert broker.blocked_asks == ["ET"]
    other, broker.submit_mode = make_bot(session, symbol="KMI", broker="alpaca-live"), "reject"
    evaluate(session, other, broker, T, "scheduled", signal("BUY"))  # what a buy sent and rejected does: an email
    assert [n.bot_id for n in session.scalars(select(Notification).where(Notification.category == "problems"))] == [other.id]


def test_stale_quote_blocks_the_buy(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T, quote_at=T - timedelta(hours=2))
    d = evaluate(session, bot, broker, T, "scheduled", signal("BUY"))
    assert broker.submitted == []
    assert "stale" in d.outcome


# --- Exits ---------------------------------------------------------------------------------------

def _long(session, **kw):
    return make_bot(session, shares=50, cash=5_000.0, entry_price=100.0, cost_basis=5_000.0,
                    stop_price=96.0, target_price=108.0, **kw)


def test_sell_signal_closes_everything_and_books_round_trip_pnl(session):
    bot = _long(session)
    broker = FakeBroker(price=110.0, now=T, fee_pct=0.001)
    d = evaluate(session, bot, broker, T, "scheduled", signal("SELL", 0.8))

    order = _orders(session, bot)[0]
    fee = round(50 * 110 * 0.001, 2)
    assert order.pnl == round(50 * 110 - fee - 5_000, 2)
    assert bot.shares == 0 and bot.entry_price is None and bot.stop_price is None and bot.cost_basis == 0
    assert bot.cash == round(5_000 + 50 * 110 - fee, 2)
    assert bot.realized_pnl == order.pnl
    assert d.outcome.startswith("SELL 50 sh filled")


def test_sell_when_flat_does_nothing(session):
    bot = make_bot(session)
    d = evaluate(session, bot, FakeBroker(now=T), T, "scheduled", signal("SELL", 0.9))
    assert "nothing to sell" in d.outcome


def test_watch_sells_on_stop_loss(session):
    bot = _long(session)
    order = watch(session, bot, FakeBroker(price=95.0, now=T), T)
    assert order.reason == "stop-loss" and order.status == "filled"
    assert bot.shares == 0


def test_watch_sells_on_target(session):
    bot = _long(session)
    order = watch(session, bot, FakeBroker(price=108.5, now=T), T)
    assert order.reason == "target"


def test_watch_inside_the_band_just_records_equity(session):
    bot = _long(session)
    assert watch(session, bot, FakeBroker(price=101.0, now=T), T) is None
    session.commit()
    snap = session.scalar(select(EquitySnapshot).where(EquitySnapshot.bot_id == bot.id))
    assert snap.equity == 5_000 + 50 * 101


def test_partial_sell_releases_a_proportional_slice_of_cost_basis(session):
    bot = _long(session)
    broker = FakeBroker(price=110.0, now=T)
    broker.submit_mode = "pending"
    order = submit_order(session, bot, broker, "SELL", 50, "signal", T)
    # The broker cancels the rest after 20 shares filled
    from app.brokers import BrokerOrder

    broker.orders[order.client_order_id] = BrokerOrder(status="partially_filled", filled_qty=20, avg_price=110.0)
    sync_pending(session, bot, broker, T + timedelta(minutes=1))
    assert order.pnl == round(20 * 110 - 2_000, 2)
    assert bot.shares == 30 and bot.cost_basis == 3_000


# --- Previews and failures -----------------------------------------------------------------------

def test_preview_records_the_signal_but_never_trades(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    d = evaluate(session, bot, broker, T, "preview", signal("BUY", 0.95))
    assert broker.submitted == []
    assert d.action == "BUY" and "Preview" in d.outcome
    assert bot.last_decision_date is None  # doesn't use up today's decision


def test_signal_failure_is_recorded_as_hold_and_retried_later(session):
    bot = make_bot(session)

    def boom(bot, as_of, at=None):
        raise SignalError("decision-service 500")

    d = evaluate(session, bot, FakeBroker(now=T), T, "scheduled", boom)
    assert d.action == "HOLD" and "Signal failed" in d.outcome
    assert bot.last_decision_date is None  # not marked decided -> scheduler retries
    assert session.scalar(select(Event).where(Event.level == "error")) is not None


# --- Order state recovery ------------------------------------------------------------------------

def test_order_is_saved_before_it_is_sent_and_recovered_after_a_network_drop(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    broker.submit_mode = "raise"
    order = submit_order(session, bot, broker, "BUY", 10, "signal", T)
    assert order.status == "new" and "network down" in order.error
    assert bot.shares == 0  # nothing booked while we don't know

    # Scenario A: the broker DID receive it and filled it -> next sync books the fill
    from app.brokers import BrokerOrder

    broker.orders[order.client_order_id] = BrokerOrder(status="filled", filled_qty=10, avg_price=100.0)
    sync_pending(session, bot, broker, T + timedelta(minutes=1))
    assert order.status == "filled" and bot.shares == 10


def test_order_the_broker_never_saw_is_marked_failed_after_a_grace_period(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    broker.submit_mode = "raise"
    order = submit_order(session, bot, broker, "BUY", 10, "signal", T)
    sync_pending(session, bot, broker, T + timedelta(seconds=30))
    assert order.status == "new"  # too early to give up
    sync_pending(session, bot, broker, T + timedelta(minutes=3))
    assert order.status == "failed" and bot.shares == 0


def test_pending_order_blocks_new_decisions_until_it_resolves(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    broker.submit_mode = "pending"
    evaluate(session, bot, broker, T, "scheduled", signal("BUY"))
    assert _orders(session, bot)[0].status == "submitted"
    d = evaluate(session, bot, broker, T, "manual", signal("BUY"))
    assert "still pending" in d.outcome
    assert len(broker.submitted) == 1


def test_rejected_order_books_nothing(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    broker.submit_mode = "reject"
    d = evaluate(session, bot, broker, T, "scheduled", signal("BUY"))
    assert bot.shares == 0 and bot.cash == 10_000
    assert "rejected" in d.outcome


# --- Circuit breakers ----------------------------------------------------------------------------

def test_drawdown_breaker_pauses_the_bot_but_keeps_the_position(session):
    bot = _long(session, max_drawdown_pct=0.1, peak_equity=10_000.0)
    bot.stop_price = 50.0  # far away, so only the breaker can act
    watch(session, bot, FakeBroker(price=79.0, now=T), T)  # equity 5000 + 50*79 = 8950 < 9000
    assert bot.status == "paused"
    assert bot.shares == 50


def test_reconcile_pauses_when_the_real_account_disagrees(session):
    bot = _long(session)
    broker = FakeBroker(now=T)
    broker.held = 40  # someone sold 10 shares by hand
    assert reconcile(session, bot, broker, T) is False
    assert bot.status == "paused"
    broker.held = 50
    assert reconcile(session, bot, broker, T) is True


def test_single_symbol_bots_wait_instead_of_pausing_when_their_account_shows_none_of_most_positions(session):
    bots = [make_bot(session, broker="alpaca-paper", symbol=s, shares=10, cash=9_000.0) for s in ("AAPL", "MSFT", "KO")]
    broker = FakeBroker(now=T)
    broker.held_by = {}  # the account shows none of them (2026-12-10, Alpaca paper)
    assert [reconcile(session, bot, broker, T) for bot in bots] == [False] * 3
    assert [bot.status for bot in bots] == ["active"] * 3
    session.expire_all()
    kinds = [e.kind for e in session.scalars(select(Event).where(Event.level == "error"))]
    assert kinds == ["account-gap"]
    broker.held_by = {"AAPL": 10, "MSFT": 10, "KO": 10}
    assert trader.account_gap(session, bots[0], broker, T + timedelta(minutes=5)) is False  # back: they trade again
    assert reconcile(session, bots[0], broker, T + timedelta(minutes=5)) is True


def test_every_decision_is_kept_in_history(session):
    bot = make_bot(session)
    broker = FakeBroker(now=T)
    for action in ("HOLD", "BUY", "SELL"):
        evaluate(session, bot, broker, T, "manual", signal(action))
    rows = list(session.scalars(select(Decision).where(Decision.bot_id == bot.id)))
    assert [r.action for r in rows] == ["HOLD", "BUY", "SELL"]


def test_a_stale_quote_message_stays_the_same_while_it_stays_stale(session):
    # One problem, one message: the audit log throttle and GlitchTip group it instead of a new entry every 5 minutes
    bot = make_bot(session, shares=10)
    broker = FakeBroker(now=T, quote_at=T - timedelta(hours=1))
    messages = []
    for later in (T, T + timedelta(minutes=5)):
        with pytest.raises(BrokerError) as e:
            fresh_quote(broker, bot, later)
        messages.append(str(e.value))
    assert messages[0] == messages[1] and "stale" in messages[0]


def test_a_flat_bot_does_not_need_a_fresh_quote(session):
    bot = make_bot(session)  # no shares: nothing to protect
    broker = FakeBroker(price=42.0, now=T, quote_at=T - timedelta(hours=1))
    assert watch(session, bot, broker, T) is None  # no BrokerError
    assert bot.last_price == 42.0


# --- Adding money --------------------------------------------------------------------------------

def test_added_money_is_put_in_not_profit_and_buy_and_hold_gets_it_the_same_day(session):
    bot = make_bot(session)  # $10,000; buy & hold bought at $100
    bot.last_price = 110.0  # the stock is 10% up when $5,500 more goes in
    add_capital(session, bot, 5_500, T)
    assert (bot.cash, bot.added_cash, capital(bot), bot.peak_equity) == (15_500, 5_500, 15_500, 15_500)
    assert bot.allocated_cash == 10_000 and bot.benchmark_price == 100.0  # the start stays as it was
    assert benchmark_value(bot, 110.0) == 16_500  # its 100 shares, and the 50 that $5,500 buys at $110
    assert benchmark_value(bot, 121.0) == 18_150  # 150 shares
    snap = session.scalar(select(EquitySnapshot))
    assert (snap.equity, snap.benchmark, snap.price) == (15_500, 16_500, 110.0)
    add_capital(session, bot, 1_000, T)  # the same day again: still one point for the day
    assert bot.added_cash == 6_500 and capital(bot) == 16_500
    assert session.scalar(select(EquitySnapshot)).equity == 16_500
    assert benchmark_value(bot, 110.0) == 17_500


def test_without_added_money_buy_and_hold_is_the_start_alone(session):
    bot = make_bot(session)
    assert capital(bot) == 10_000 and benchmark_value(bot, 120.0) == 12_000 and benchmark_value(bot, None) is None
    watch(session, bot, FakeBroker(price=120.0, now=T), T)
    assert session.scalar(select(EquitySnapshot)).benchmark == 12_000


def test_added_money_does_not_hide_a_loss_from_the_drawdown_breaker(session):
    bot = _long(session, max_drawdown_pct=0.1, peak_equity=10_000.0)
    bot.stop_price = 50.0  # far away, so only the breaker can act
    watch(session, bot, FakeBroker(price=82.0, now=T), T)  # 5000 + 50*82 = 9100: 9% down, still on
    add_capital(session, bot, 5_000, T)
    assert bot.peak_equity == 15_000 and bot.status == "active"  # the $900 lost is still counted
    watch(session, bot, FakeBroker(price=69.0, now=T), T)  # 10000 + 50*69 = 13450: over 10% under 15000
    assert bot.status == "paused"



def test_an_account_read_from_earlier_in_the_pass_is_asked_again_before_pausing(session):
    bot = _long(session)
    broker = FakeBroker(now=T)
    broker.held, broker.round_held = 50, {"AAPL": 40}  # the pass read the account before a fill was booked
    assert reconcile(session, bot, broker, T) is True and bot.status == "active"
    assert broker.position_asks == [("AAPL", True), ("AAPL", False)]
    broker.held, broker.position_asks = 40, []  # really 40: paused
    assert reconcile(session, bot, broker, T) is False and bot.status == "paused"


# --- A paper "day" order that expires unfilled at the close is routine, not a problem -------------------------

def _canceled_market_buy(session, broker_name, sent, seen):
    """Book a market BUY sent at `sent` that the broker reports canceled, unfilled, at `seen`; return its event."""
    from app.brokers import BrokerOrder
    from app.models import Event, Order
    from app.trader import apply_broker_state
    bot = make_bot(session, broker=broker_name)
    order = Order(bot_id=bot.id, side="BUY", symbol="SLV", order_type="market", qty=1.0, notional=100.0,
                  reason="dip", status="submitted", client_order_id=f"t-{bot.id}", created_at=sent)
    session.add(order)
    session.commit()
    apply_broker_state(session, bot, order, BrokerOrder(status="canceled"), seen)
    session.commit()
    return session.query(Event).filter_by(bot_id=bot.id).order_by(Event.id.desc()).first()


HALF_DAY_SENT = datetime(2026, 11, 27, 14, 45, tzinfo=timezone.utc)   # 09:45 New York, the day after Thanksgiving
HALF_DAY_CLOSE = datetime(2026, 11, 27, 18, 5, tzinfo=timezone.utc)   # 13:05 New York, after its 13:00 close


def test_a_paper_order_expired_at_the_close_is_info(session):
    assert _canceled_market_buy(session, "alpaca-paper", HALF_DAY_SENT, HALF_DAY_CLOSE).level == "info"


def test_a_paper_order_canceled_during_the_day_still_warns(session):
    assert _canceled_market_buy(session, "alpaca-paper", HALF_DAY_SENT, HALF_DAY_SENT + timedelta(hours=1)).level == "warning"


def test_a_live_order_expired_at_the_close_still_warns(session):
    assert _canceled_market_buy(session, "alpaca-live", HALF_DAY_SENT, HALF_DAY_CLOSE).level == "warning"
