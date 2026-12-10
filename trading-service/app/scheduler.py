"""The background loop that runs every bot. It wakes every TICK_SECONDS and runs a pass of the real-money bots, then
one of all the others unless the last one is still going (see run_forever). For each bot:

  1. resolves orders still pending at the broker          (any time)
     settles a withdrawal once its sales have finished     (withdraw.settle)
     and keeps the stop-loss resting at the broker         (brokers that can hold one: Alpaca)
  2. checks the real account matches the bot's records   (market hours, real brokers only; a gap in the whole account,
                                                           most positions missing at once, makes every bot on it wait
                                                           instead of pausing each: trader.account_gap)
  3. refreshes the price, records equity, enforces stops  (market hours, every RISK_CHECK_MINUTES)
  4. makes a decision when one is due                     (active bots, every `rebalance_days` trading days, at the
                                                           slots the bot chose: 30 min after the open and/or 30 min
                                                           before the close, see market.slot_window)
Momentum rotation bots (see rotation.py) take the same steps their own way: no stop-loss to keep at the broker,
prices and the account check every RISK_CHECK_MINUTES, a rebalance at each month's last close, and the orders of a
rebalance still in progress sent on the following ticks. Dip buyers (see dip.py) too: prices and the account every
RISK_CHECK_MINUTES, and a check of every watched symbol at the end of each bar of their interval (paused ones only
check their holdings' exits). Dip buyers with extended_hours do all that outside regular hours too, 23 hours a day five
days a week (dip.trades_extended, market.hours_at), with the prices of that part of the day (brokers.alpaca
.extended_hours) and limit orders; a limit order nothing filled within minutes is canceled (trader.expire_limits).

Restart-safe by design: "which slots are already done?" comes from the database (Bot.last_decision_at),
not from memory, so a restart at 15:40 doesn't decide twice. If the service is down for a slot's whole
window, that slot is simply skipped and the next one catches up.
"""

import asyncio
import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta

import pandas as pd
from sqlalchemy import func, select, union

from .brokers import EXTENDED_HOURS_BROKERS, SHARED_ACCOUNT_BROKERS, BrokerError, get_broker
from .brokers.alpaca import extended_hours, scheduled, shared_round
from .config import settings
from .db import SessionLocal, utcnow
from .decision_client import get_signal
from .market import NY, hours_at, is_open, ny_date, session_bounds, sessions_since, slot_window
from . import dip, rotation, splits, withdraw, yahoo_cache
from .models import DIP, HOLDINGS_STRATEGIES, OPEN_ORDER_STATUSES, ROTATION, WORKING_ORDER_TYPES, Bot, Holding, Order, WatchItem
from .trader import account_gap, bot_lock, evaluate, expire_limits, log_event, protect, reconcile, sync_pending, watch

logger = logging.getLogger("trading-service")

# In-memory pacing only (losing these on restart is harmless: worst case one extra price check)
_last_watch: dict[int, datetime] = {}
_retry_after: dict[int, datetime] = {}  # a failed signal call is retried after a pause, not every tick
_last_error: dict[tuple[int, str], datetime] = {}  # don't write the same error to the audit log every 30s
# The heartbeat /health reads: when the loop started, when each kind of pass last finished (last_tick: all but the live
# bots), the last tick that failed, and how far the paper bots' pass still going has got
state: dict = {"last_tick": None, "live_tick": None, "running": False, "started_at": None, "last_error": None, "pass": None}

SIGNAL_RETRY = timedelta(minutes=5)
ERROR_LOG_EVERY = timedelta(hours=1)
ORDERS_LOOKBACK = timedelta(hours=1)  # a pass reads the paper account's orders this far back at most (older: one by one)
ORDERS_MARGIN = timedelta(minutes=1)  # Alpaca stamps an order when it gets it, after our pass's `now`; clocks differ a bit
STUCK_AFTER = timedelta(minutes=5)  # no bot finished for this long, or no live pass: something hangs
SLOW_AFTER = timedelta(minutes=5)  # the paper bots' pass still going after this long, bots still finishing: late, not stuck
GIVE_UP_AFTER = timedelta(minutes=30)  # however busy it looks: two 15-minute checks missed, as good as stuck


# Bot.decide_at -> its slots, in time order
BOT_SLOTS = {"close": ("close",), "open": ("open",), "both": ("open", "close")}


def _window(day: date, slot: str) -> tuple[datetime, datetime] | None:
    return slot_window(day, slot, settings.decision_minutes_after_open, settings.decision_minutes_before_close)


def _last_decided(bot: Bot) -> datetime | None:
    """When the bot last made a real decision. Bots from before decision slots existed only stored the
    date; count that whole day as decided."""
    if bot.last_decision_at is not None:
        return bot.last_decision_at
    if bot.last_decision_date is not None:
        return datetime.combine(bot.last_decision_date, time(23, 59), tzinfo=NY)
    return None


def _slot_open(bot: Bot, day: date, slot: str, last: datetime | None) -> bool:
    """Does this slot on this trading day still need a decision? (The caller checks the clock.)

    - The day must be a decision day: `rebalance_days` trading days since the last one, or the same day
      (so a bot on "both" that decided at 10:00 still decides again at 15:30).
    - The slot is done once any decision -- scheduled, or a manual "Run now" -- happened after the
      previous slot's window ended (for the day's first slot: after the open)."""
    last_day = ny_date(last) if last else None
    if last_day != day and sessions_since(last_day, day) < bot.rebalance_days:
        return False
    slots = BOT_SLOTS[bot.decide_at]
    i = slots.index(slot)
    done_after = _window(day, slots[i - 1])[1] if i > 0 else session_bounds(day)[0]
    return last is None or last < done_after


def due_slot(bot: Bot, now: datetime) -> str | None:
    """The slot this bot should decide for right now ("open" / "close"), or None."""
    today = ny_date(now)
    last = _last_decided(bot)
    for slot in BOT_SLOTS[bot.decide_at]:
        window = _window(today, slot)
        if window is None:
            return None  # weekend / holiday
        if window[0] <= now < window[1] and _slot_open(bot, today, slot, last):
            return slot
    return None


def decision_due(bot: Bot, now: datetime) -> bool:
    return due_slot(bot, now) is not None


def next_decision_at(bot: Bot, now: datetime) -> datetime | None:
    """When the scheduler will next decide for this bot (the dashboard shows it). None unless active."""
    if bot.strategy == ROTATION:
        return rotation.next_rebalance_at(bot, now)
    if bot.strategy == DIP:
        return dip.next_check_at(bot, now)
    if bot.status != "active":
        return None
    last = _last_decided(bot)
    day = ny_date(now)
    for _ in range(100):  # rebalance_days <= 60 trading days, plus weekends and holidays
        for slot in BOT_SLOTS[bot.decide_at]:
            window = _window(day, slot)
            if window is None:
                break  # not a trading day
            if window[1] > now and _slot_open(bot, day, slot, last):
                return max(window[0], now)
        day += timedelta(days=1)
    return None


def _watch_due(bot: Bot, now: datetime) -> bool:
    return now - _last_watch.get(bot.id, datetime.min.replace(tzinfo=now.tzinfo)) >= timedelta(minutes=settings.risk_check_minutes)


def _check_due(bot: Bot, now: datetime) -> bool:
    return dip.due(bot, now) and now >= _retry_after.get(bot.id, now)


def process_bot(bot_id: int, now: datetime, signal_fn=get_signal, broker_factory=get_broker, closes_fn=None,
                dip_fns: dict | None = None) -> None:
    """One scheduler pass for one bot. Never raises: one broken bot must not stop the others.
    closes_fn: the rotation bots' daily price download; dip_fns: the dip bots' bars_fn / news_fn / trend_fn (tests
    pass fakes)."""
    lock = bot_lock(bot_id)
    if not lock.acquire(blocking=False):
        return  # busy: an API action or a slow LLM decision from the previous tick; try next tick
    try:
        with SessionLocal() as session:
            bot = session.get(Bot, bot_id)
            if bot is None or bot.status == "archived":
                return
            try:
                broker = broker_factory(bot)
                sync_pending(session, bot, broker, now, cached=True)
                withdraw.settle(session, bot, now)  # a withdrawal whose sales have just finished
                if account_gap(session, bot, broker, now):  # its account shows none of most of what the bots hold
                    session.commit()
                    return  # the broker's problem (trader.account_gap): wait, no orders, until the account shows them
                if bot.strategy == ROTATION:
                    _process_rotation(session, bot, broker, now, closes_fn)
                    session.commit()
                    return
                if bot.strategy == DIP:
                    expire_limits(session, bot, broker, now)  # outside regular hours: a limit order left unfilled
                    _process_dip(session, bot, broker, now, closes_fn, dip_fns or {})
                    session.commit()
                    return
                protect(session, bot, broker, now)
                if not is_open(now):
                    return
                if not reconcile(session, bot, broker, now):
                    session.commit()
                    return
                if _watch_due(bot, now):
                    _last_watch[bot.id] = now
                    watch(session, bot, broker, now)
                if bot.status == "active" and decision_due(bot, now) and now >= _retry_after.get(bot.id, now):
                    before = bot.last_decision_at
                    evaluate(session, bot, broker, now, "scheduled", signal_fn)
                    if bot.last_decision_at == before:  # the signal call failed
                        _retry_after[bot.id] = now + SIGNAL_RETRY
                session.commit()
            except Exception as e:  # BrokerError, network, DB... record it and move on
                session.rollback()
                _log_error_throttled(session, bot_id, e, now)
    finally:
        lock.release()


def _process_rotation(session, bot: Bot, broker, now: datetime, closes_fn) -> None:
    """The scheduler pass for a rotation bot, after its pending orders were synced."""
    if not is_open(now):
        return
    if _watch_due(bot, now):
        _last_watch[bot.id] = now
        if not rotation.reconcile(session, bot, broker, now):
            return
        rotation.watch(session, bot, broker, now, closes_fn)
    if bot.status != "active":
        return  # paused: no new rebalance, and a half-done one waits (HALT means stop trading)
    if rotation.due(bot, now) and now >= _retry_after.get(bot.id, now):
        before = bot.last_decision_at
        rotation.rebalance(session, bot, broker, now, "scheduled", closes_fn)
        if bot.last_decision_at == before:  # the ranking or the quotes failed
            _retry_after[bot.id] = now + SIGNAL_RETRY
    elif bot.rotation_plan:
        rotation.step(session, bot, broker, now)  # the rest of a rebalance whose first orders were still filling


def _process_dip(session, bot: Bot, broker, now: datetime, closes_fn, fns: dict) -> None:
    """The scheduler pass for a dip buyer, after its pending orders were synced: the account and the prices every few
    minutes (like a rotation bot: its holdings and the starting watchlist's value), a check at each interval. In regular
    hours; with extended_hours also before the open, after the close and overnight, on that part of the day's prices."""
    at = hours_at(now)
    if at is None or (at[0] != "regular" and not dip.trades_extended(bot)):
        return
    hours = None if at[0] == "regular" else at[0]
    with extended_hours(hours):
        if _watch_due(bot, now):
            _last_watch[bot.id] = now
            if not rotation.reconcile(session, bot, broker, now):
                return
            rotation.watch(session, bot, broker, now, closes_fn, extended=hours is not None)
        if _check_due(bot, now):
            before = bot.last_decision_at
            with scheduled():  # its paper orders don't wait for their fills: the next pass books them
                dip.check(session, bot, broker, now, "scheduled", hours=hours, **fns)
            if bot.last_decision_at == before:  # the price download failed
                _retry_after[bot.id] = now + SIGNAL_RETRY


def _log_error_throttled(session, bot_id: int, e: Exception, now: datetime) -> None:
    msg = f"{type(e).__name__}: {e}" if not isinstance(e, BrokerError) else str(e)
    key = (bot_id, msg)
    if now - _last_error.get(key, datetime.min.replace(tzinfo=now.tzinfo)) < ERROR_LOG_EVERY:
        return
    _last_error[key] = now
    if not isinstance(e, BrokerError):
        logger.exception("bot=%s scheduler error", bot_id)
    try:
        log_event(session, bot_id, "error", msg, "error", now)
        session.commit()
    except Exception:
        logger.exception("could not write error event")


def _which(live: bool | None) -> tuple:
    """The bots of one pass: the live account's (True), all the others (False), or every bot (None)."""
    return () if live is None else ((Bot.broker == "alpaca-live") if live else (Bot.broker != "alpaca-live"),)


def _extended_only(now: datetime | None) -> bool:
    """Is it outside regular hours (or the market closed), when only the dip bots with extended_hours trade?"""
    if now is None:
        return False
    at = hours_at(now)
    return at is None or at[0] != "regular"


def round_symbols(session, live: bool | None = None, now: datetime | None = None) -> list[str]:
    """Every symbol the bots on Alpaca may ask a price of in a pass: what they hold, what the dip bots watch, and the
    single-symbol bots' symbols. The pass reads them all in one go (brokers.alpaca.shared_round). Outside regular hours
    (`now`) only those of the dip bots that trade then: that part of the day's feed has no need of the others."""
    on_alpaca = (Bot.status != "archived", Bot.broker.in_(SHARED_ACCOUNT_BROKERS), *_which(live))
    if _extended_only(now):
        on_alpaca = (*on_alpaca, Bot.strategy == DIP, Bot.extended_hours.is_(True), Bot.broker.in_(EXTENDED_HOURS_BROKERS))
    return sorted(set(session.scalars(union(
        select(Holding.symbol).join(Bot, Bot.id == Holding.bot_id).where(*on_alpaca),
        select(WatchItem.symbol).join(Bot, Bot.id == WatchItem.bot_id).where(*on_alpaca),
        select(Bot.symbol).where(*on_alpaca, Bot.strategy.not_in(HOLDINGS_STRATEGIES))))))


def round_orders_since(session, now: datetime) -> datetime | None:
    """From when a pass reads the paper account's orders for the bots' lookups (brokers.alpaca.shared_round): the
    oldest market or limit order still working there by our records, a minute earlier, at most ORDERS_LOOKBACK back.
    None: nothing working (a stop-loss resting at the broker for days is looked up on its own)."""
    oldest = session.scalar(select(func.min(Order.created_at)).join(Bot, Bot.id == Order.bot_id).where(
        Bot.broker == "alpaca-paper", Order.order_type.in_(WORKING_ORDER_TYPES), Order.status.in_(OPEN_ORDER_STATUSES)))
    return None if oldest is None else max(oldest, now - ORDERS_LOOKBACK) - ORDERS_MARGIN


Wanted = tuple[set[str], date]  # symbols, and from which day their closes


class PassPrices:
    """What the bots of one pass read from Yahoo (process_bot's closes_fn and bars_fn): their symbols, read once at the
    pass's start (yahoo_cache.Frozen), one lot per bar interval and one of daily closes. `bars`: dip bots with a check
    due, {interval: (symbols, from)}; `daily`: dip and rotation bots due to look at their universe, (symbols, from)."""

    def __init__(self, bars: dict[str, Wanted], daily: Wanted | None, beat: Callable[[], None] = lambda: None):
        self._bars = {i: yahoo_cache.Frozen(lambda some, since, i=i: dip.yahoo_bars(some, i, since), *wanted, beat)
                      for i, wanted in bars.items()}
        self._daily = None
        if daily:
            self._daily = yahoo_cache.Frozen(lambda some, since: rotation.yahoo_closes(some, since), *daily, beat)

    def bars_fn(self, symbols: list[str], interval: str, start: date) -> pd.DataFrame:
        read = self._bars.get(interval)
        return read.closes(symbols, start) if read else dip.yahoo_bars(symbols, interval, start)

    def closes_fn(self, symbols: list[str], start: date) -> pd.DataFrame:
        return self._daily.closes(symbols, start) if self._daily else rotation.yahoo_closes(symbols, start)


def pass_wants(session, now: datetime, live: bool | None = None) -> tuple[dict[str, Wanted], Wanted | None]:
    """What the bots of a pass at `now` will ask Yahoo for (PassPrices' `bars` and `daily`): the conditions of
    _process_dip and _process_rotation. A dip bot checks its watchlist and holdings; a rotation or dip bot looks at its
    universe every RISK_CHECK_MINUTES. Outside regular hours only the dip bots that trade then (dip.trades_extended)."""
    at = hours_at(now)
    if at is None:
        return {}, None
    extended_only = at[0] != "regular"
    today = ny_date(now)
    universes: set[str] = set()
    due: dict[int, tuple[str, date]] = {}  # a dip bot with a check due -> its bar interval, and from when it needs them
    kept = (Bot.status != "archived", Bot.strategy.in_((DIP, ROTATION)), *_which(live))
    for bot in session.scalars(select(Bot).where(*kept)):
        if extended_only and not dip.trades_extended(bot):
            continue
        try:
            if _watch_due(bot, now):
                universes.update(bot.universe or [])
            if bot.strategy == DIP and _check_due(bot, now):
                due[bot.id] = (bot.interval, dip.history_start(bot, today))
        except Exception:  # a broken bot must not stop the others (process_bot): its own turn in the pass reports it
            logger.debug("bot=%s left out of the pass's prices", bot.id, exc_info=True)
    symbols: dict[int, set[str]] = defaultdict(set)
    if due:
        for table in (WatchItem, Holding):
            for bot_id, symbol in session.execute(select(table.bot_id, table.symbol).where(table.bot_id.in_(due))).all():
                symbols[bot_id].add(symbol)
    bars: dict[str, Wanted] = {}
    for bot_id, (interval, start) in due.items():
        wanted, earliest = bars.get(interval, (set(), date.max))
        bars[interval] = (wanted | symbols[bot_id], min(earliest, start))
    return bars, (universes, today - timedelta(days=rotation.UNIVERSE_DAYS)) if universes else None


_alive_lock = threading.Lock()


def _alive(finished: int = 0) -> None:
    """A sign of life from the paper bots' pass: a lot of prices read, or a bot finished."""
    going = state.get("pass")
    if going is not None:
        with _alive_lock:  # the bots of a pass finish in several threads
            going["progress_at"] = utcnow()
            going["done"] += finished


def tick(now: datetime, signal_fn=get_signal, broker_factory=get_broker, live: bool | None = None) -> None:
    """One pass over the non-archived bots, a few in parallel (LLM decisions can take seconds each): the live account's
    (live=True), all the others (False), or every one, the real-money ones first (None). run_forever runs the first two
    side by side, so many paper bots sending a burst of orders never delay the live ones.
    Stock splits first, one bot after another: dip bots sharing a symbol must all have them before any compares with
    the account. Then what the bots need from Yahoo, read once for all of them (PassPrices). The pass reads Alpaca's
    prices and each account's positions once for all the bots too (shared_round): one request per bot and symbol would
    go over Alpaca's 200 a minute with ~100 bots. So are the paper account's buying power and its orders still working
    by our records (round_orders_since): a burst of dip buys sends them without waiting for their fills, and the next
    pass books them all from one read."""
    paper = live is not True  # the live bots' pass leaves the paper bots' progress alone: it is going on beside it
    alive = _alive if paper else lambda finished=0: None
    if paper:
        state["pass"] = {"started_at": utcnow(), "progress_at": utcnow(), "done": 0, "total": 0}
    try:
        try:
            splits.apply_all(now, live=live)
        except Exception:
            logger.exception("split pass failed")
        with SessionLocal() as session:
            ids = list(session.scalars(select(Bot.id).where(Bot.status != "archived", *_which(live))
                                       .order_by((Bot.broker == "alpaca-live").desc(), Bot.id)))
            symbols = round_symbols(session, live, now)
            orders_since = None if live else round_orders_since(session, now)
            bars, daily = pass_wants(session, now, live)
        if paper:
            state["pass"]["total"] = len(ids)
        prices = PassPrices(bars, daily, alive)

        def run(bot_id: int) -> None:
            process_bot(bot_id, now, signal_fn, broker_factory, prices.closes_fn, {"bars_fn": prices.bars_fn})
            alive(1)

        with shared_round(symbols, orders_since), ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(run, ids))
    finally:
        if paper:
            state["pass"] = None
    if live is not False:
        state["live_tick"] = utcnow()
    if live is not True:
        state["last_tick"] = utcnow()


def health(now: datetime) -> tuple[list[str], list[str]]:
    """How the loop is doing, for /health and the dashboard: (what's stuck: bots don't check or trade, what's slow: they
    do, but late). The paper bots' pass may take minutes: it is stuck only when no bot finished for STUCK_AFTER, when no
    pass is going and none finished lately (each one fails), or after GIVE_UP_AFTER whatever it is doing. The live bots'
    pass takes seconds and real money depends on it: late is stuck."""
    if not state["running"]:
        return ["the scheduler isn't running: the bots don't check or trade"], []
    stuck, slow = [], []
    late = max(STUCK_AFTER, timedelta(seconds=10 * settings.tick_seconds))
    error = f" (last error: {state['last_error']})" if state["last_error"] else ""
    going = state.get("pass")
    since = state["last_tick"] or state["started_at"]
    live_since = state.get("live_tick") or state["started_at"]

    def minutes(d: timedelta) -> int:
        return int(d.total_seconds() // 60)

    if going is not None and now - going["progress_at"] > late:
        stuck.append(f"the paper bots' pass has done nothing for {minutes(now - going['progress_at'])} minutes "
                     f"({going['done']} of {going['total']} bots done): it looks stuck, they don't check or trade{error}")
    elif since is not None and now - since > (late if going is None else GIVE_UP_AFTER):
        stuck.append(f"the scheduler hasn't finished a round for {minutes(now - since)} minutes: the paper bots don't "
                     f"check or trade{error}")
    elif going is not None and now - going["started_at"] > SLOW_AFTER:
        slow.append(f"the paper bots' pass has been running for {minutes(now - going['started_at'])} minutes "
                    f"({going['done']} of {going['total']} bots done): their checks and orders run late. It isn't stuck, "
                    "and the live bots have a pass of their own")
    if live_since is not None and now - live_since > late:
        stuck.append(f"the live bots' pass hasn't finished for {minutes(now - live_since)} minutes: the real-money bots "
                     f"don't check or trade{error}")
    return stuck, slow


def _pass(live: bool) -> None:
    try:
        tick(utcnow(), live=live)
    except Exception as e:
        state["last_error"] = f"{type(e).__name__}: {e}"[:300]
        logger.exception("scheduler tick failed")


async def run_forever() -> None:
    """Started by main.py on startup; cancelled on shutdown. Every TICK_SECONDS: a pass of the live account's bots (a
    few seconds), awaited; then a pass of all the others in the background, unless the last one is still going (a burst
    of paper orders, slow Yahoo downloads). The live bots' account check, prices and checks never wait behind it, and
    at a check moment their download goes first, or right after the lot being read (yahoo_cache.CHUNK)."""
    state["running"], state["started_at"] = True, utcnow()
    logger.info("scheduler started (tick every %ss)", settings.tick_seconds)
    others: asyncio.Future | None = None
    try:
        while True:
            await asyncio.to_thread(_pass, True)
            if others is None or others.done():
                others = asyncio.ensure_future(asyncio.to_thread(_pass, False))
            await asyncio.sleep(settings.tick_seconds)
    finally:
        if others is not None:
            others.cancel()  # its thread finishes the bot it is on, and the pass, on its own
        state["running"] = False
