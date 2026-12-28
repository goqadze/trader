"""Dip buyer bots: one bot watching a list of symbols, buying the ones that just fell and selling them once they're back.

The rules are the backtest's (backtest-service/app/engines/dip.py), so the bot trades what was tested. At every check --
the end of each 5/15/30/60-minute bar from the open (9:45, 10:00 ... 15:45 for 15 minutes), or once a day in the last
30 minutes before the close -- it goes through all its symbols:
  1. Exits, on fresh quotes: at or under a holding's stop (stop_pct below the buy) -> sell, and blacklist the symbol:
     no more buys until you re-enable it, or (with reenable_days, the backtest's "Blacklist lasts") until the first
     check that many trading days later. At or over its target (the price the fall started from, or rise_pct above
     the buy) -> sell. Held max_hold_days trading days (when set) -> sell.
  2. Where each symbol stands: its reference -- the highest close of the last `lookback` days (or hours) of bars, or
     the close at that window's start -- and how far under it the price is. Falling into the buy zone (drop_pct or
     more under; with drop_mode "price" or "volatility" each symbol's own fall, see `buy_fall`) is a "down" signal;
     an unheld dip that is back at its reference is an "up" signal.
  3. Buys (active bots only): symbols in the buy zone that aren't held, blacklisted, sold today or blocked by news
     today, deepest fall first, while slots are free. A slot = 1/max_positions of the equity, in whole shares (with
     `fractional`, fractions of one where the broker can split the symbol, $1 or more: sent as a dollar amount where
     the broker takes one, so a fill above the quote buys a little less instead of spending more), never more than
     the cash.
     With `news` on, bearish news blocks the buy for the rest of the day; with `trend_filter`, only symbols whose
     50-day average is above their 200-day one are bought.
     With `rebound` (wait for the turn) a fall into the buy zone isn't bought yet: the bot follows it -- the reference
     it fell from, its lowest price since -- and buys once the price is rebound_pct above that low (bearish turned
     bullish, a "rebound" signal) while still under the reference. Back at the reference first = that dip is over.
     Money added while it runs makes the slots bigger from the next buy on. Added with "top up" (bot.top_up), the
     first check that can buy first brings each holding up to a full slot at today's price (see `top_up`).
Every signal is saved (Signal) for your information, whatever the bot did about it: the dashboard can notify you.
Where it differs from the backtest: real quotes (Yahoo's bars for the window, Alpaca's SIP bars when Yahoo has none;
the broker's quote before each trade), real fills, and a check runs at the first scheduler tick after its moment
(within ~30 s). The stop is checked at each check, not held at the broker: a fast fall between checks fills lower. A
paused bot still checks its holdings' exits at each interval (no buys), like the other bots' stop-loss. So does a
check whose prices failed (Yahoo and Alpaca both): exits on the broker's quotes, no buys, and the check is tried again.
A real-money broker works the same way (main.py asks for confirm_live when the bot is created).

With `extended_hours` (Alpaca only, see trades_extended) the bot also checks outside regular hours, 23 hours a day five
days a week: pre-market from 04:00, after-hours to 20:00, overnight 20:00-04:00 (market.hours_at), every bar of its
interval but at least 15 and at most 60 minutes apart. Then:
  - the price is the broker's bid/ask midpoint on that part of the day's feed (overnight live; before the open and
    after the close the free SIP feed, 15 minutes late: price_delay), and a symbol whose bid/ask is more than 1% wide
    isn't traded then;
  - the reference is the same window of regular-hours bars, all of them closed by then;
  - orders are limit orders (trader.limit_for: 1% past the price overnight, 2% on the late prices), canceled if
    nothing fills them within minutes (trader.expire_limits); overnight only symbols the broker trades then;
  - time exits (max_hold_days) and top-ups wait for regular hours.
"today" is the trading day that part belongs to: overnight, the next one. The backtest has no such hours.

Like trader.py and rotation.py, every function takes `now`, and the price download (`bars_fn`), the news (`news_fn`),
the trend filter (`trend_fn`) and the daily moves (`moves_fn`) can be swapped, so tests replay any moment without the
network.
"""

import logging
import math
from datetime import date, datetime, timedelta

import pandas as pd
import yfinance as yf
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import alpaca_prices, notify, splits, yahoo_cache
from .brokers import EXTENDED_HOURS_BROKERS, Broker, BrokerError
from .config import settings
from .db import utcnow
from .decision_client import get_news
from .market import NY, hours_at, hours_window, ny_date, session_bounds, sessions_after, sessions_since, slot_window
from .models import DIP, Bot, Decision, Holding, Order, Signal, WatchItem
from .rotation import MIN_TRADE_OF_SLOT, _quote, yahoo_closes
from .schemas import DEFAULT_PRICE_TIERS
from .shares import MIN_FRACTIONAL_ORDER, affordable, dollars, fmt_qty
from .trader import (EXTENDED_LIMIT, _describe, bot_equity, holdings, limit_for, log_event, mark_to_market, open_orders,
                     others_hold, submit_order)

logger = logging.getLogger("trading-service")

INTERVAL_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "1d": 390}
YAHOO_INTERVALS = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}
YAHOO_INTRADAY_DAYS = 59  # Yahoo keeps 5-, 15- and 30-minute bars for 60 days (hourly ones for 730)
TREND_HISTORY_DAYS = 320  # calendar days of daily closes for the trend filter's 200-day average
MOVE_DAYS = 14  # drop_mode "volatility": a symbol's usual daily move is the average of its last 14 daily ranges
MOVE_HISTORY_DAYS = 40  # calendar days of daily bars for them
UNIT = {"days": "day", "hours": "hour"}
NOT_SENT = ("rejected", "canceled", "failed")  # an order that ended without a fill (or was never sent: trader._refusal)
EXTENDED_STEP = (15, 60)  # outside regular hours: a check every bar of the interval, at least / at most this many minutes
HOURS_TEXT = {"overnight": "Overnight", "pre": "Pre-market (prices 15 min late)", "after": "After-hours (prices 15 min late)"}


def trades_extended(bot: Bot) -> bool:
    """Does this bot check and trade outside regular hours too? Its owner's choice (extended_hours, confirmed again on a
    real-money bot: main.py), on a broker that trades then."""
    return bool(bot.extended_hours) and bot.strategy == DIP and bot.broker in EXTENDED_HOURS_BROKERS


# ---------------------------------------------------------------------------
# The window and the reference price
# ---------------------------------------------------------------------------

def window_bars(bot: Bot) -> int:
    """The window in bars of the check interval (a session has 390 minutes). The backtest's DipConfig.window_bars."""
    if bot.interval == "1d":
        return bot.lookback
    per_day = math.ceil(390 / INTERVAL_MINUTES[bot.interval])
    if bot.lookback_unit == "days":
        return bot.lookback * per_day
    return max(1, math.ceil(bot.lookback * 60 / INTERVAL_MINUTES[bot.interval]))


def window_label(bot: Bot) -> str:
    """'5-day high', '3-hour start' ... for the signals' messages."""
    return f"{bot.lookback}-{UNIT[bot.lookback_unit]} {'high' if bot.drop_from == 'high' else 'start'}"


def buy_fall(bot: Bot, reference: float | None, move: float | None = None) -> float | None:
    """The fall (0.03 = 3%) that puts a symbol whose reference price is `reference` in the buy zone, its usual daily
    move being `move` (drop_mode "volatility" only): drop_pct for every symbol; with "price", drop_pct times the share
    of the tier the reference is in (price_tiers: pricier stocks need a smaller fall); with "volatility", drop_atr
    times the daily move. None when it can't be told (no reference or daily move yet): not bought. The backtest's
    DipConfig.buy_fall: keep the two the same."""
    mode = bot.drop_mode or "percent"
    if mode == "price":
        if not reference:
            return None
        share = next(t["share"] for t in bot.price_tiers or DEFAULT_PRICE_TIERS if t.get("up_to") is None or reference < t["up_to"])
        return min(0.5, bot.drop_pct * share)
    if mode == "volatility":
        return None if move is None or not move > 0 else min(0.5, (bot.drop_atr or 1.5) * move)
    return bot.drop_pct


def _num(x: float) -> str:
    """3 -> '3', 2.5 -> '2.5', 1000 -> '1,000'."""
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def fall_label(bot: Bot) -> str:
    """'a 3% fall', 'a fall of 3% by price (under $100: 3%, ...)', 'a fall of 1.5x its usual daily move'."""
    mode = bot.drop_mode or "percent"
    if mode == "volatility":
        return f"a fall of {_num(bot.drop_atr or 1.5)}x its usual daily move"
    x = _num(bot.drop_pct * 100)
    if mode != "price":
        return f"a {x}% fall"
    tiers, parts, low = bot.price_tiers or DEFAULT_PRICE_TIERS, [], None
    for t in tiers:
        span = (f"under ${_num(t['up_to'])}" if low is None else f"${_num(low)}-{_num(t['up_to'])}") if t.get("up_to") \
            else f"${_num(low)} and up" if low is not None else "any price"
        parts.append(f"{span}: {_num(bot.drop_pct * t['share'] * 100)}%")
        low = t.get("up_to")
    return f"a fall of {x}% by price ({', '.join(parts)})"


def history_start(bot: Bot, today: date) -> date:
    """The first day the price download needs for a full window (Yahoo's 60-day limit on 5- to 30-minute bars)."""
    days = bot.lookback if bot.lookback_unit == "days" else math.ceil(bot.lookback / 6.5)
    start = today - timedelta(days=int(days * 7 / 5) + 10)
    if bot.interval in ("5m", "15m", "30m"):
        start = max(start, today - timedelta(days=YAHOO_INTRADAY_DAYS))
    return start


def yahoo_bars(symbols: list[str], interval: str, start: date) -> pd.DataFrame:
    """Closes from `start` to now, one column per symbol. Intraday intervals: regular-hours bars indexed by the moment
    each CLOSED (New York time; the last one still forming); "1d": daily closes indexed by day (today's = the latest
    price during market hours). A symbol Yahoo doesn't know comes back as an empty column.
    Callers at about the same moment share one download per symbol (yahoo_cache, BARS_TTL), reaching SHARE_DAYS further
    back than asked so that bots with a somewhat longer window share it too. A scheduler pass reads all its bots' symbols
    through here once, at its start (scheduler.PassPrices). What Yahoo doesn't give comes from Alpaca's SIP feed
    (alpaca_prices)."""
    wider = start - timedelta(days=SHARE_DAYS)
    if interval in ("5m", "15m", "30m"):  # not past Yahoo's limit
        wider = max(wider, ny_date(utcnow()) - timedelta(days=YAHOO_INTRADAY_DAYS))

    def fetch(need: list[str], begin: date) -> pd.DataFrame:
        return alpaca_prices.backed(lambda some, since: _download_bars(some, interval, since), need, interval, begin)

    return _bars[interval].closes(symbols, start, fetch, wider)


BARS_TTL = 120  # seconds: a live and a paper pass at one check moment share a download; so do Run now and previews
SHARE_DAYS = 7
_bars = {interval: yahoo_cache.Shared(BARS_TTL) for interval in INTERVAL_MINUTES}


def _download_bars(symbols: list[str], interval: str, start: date) -> pd.DataFrame:
    yahoo = {s: s.replace(".", "-") for s in symbols}  # Yahoo writes share classes with a dash (BRK-B)
    try:
        df = yf.download(list(yahoo.values()), start=start.isoformat(), interval=YAHOO_INTERVALS[interval], progress=False,
                         auto_adjust=True, prepost=False)
    except Exception as e:  # yfinance raises many different things on network trouble
        raise BrokerError(f"prices failed: {e}") from e
    if df is None or df.empty:
        raise BrokerError("no prices from Yahoo (unknown symbols or data feed down)")
    close = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": yahoo[symbols[0]]})
    close = close.rename(columns={y: s for s, y in yahoo.items()}).reindex(columns=symbols)
    if interval == "1d":
        close.index = pd.DatetimeIndex([pd.Timestamp(d.date()) for d in close.index])
    else:
        idx = close.index if close.index.tz is not None else close.index.tz_localize("UTC")
        close.index = idx.tz_convert(NY) + pd.Timedelta(minutes=INTERVAL_MINUTES[interval])
    return close.sort_index()


def stand(series: pd.Series | None, bot: Bot, moment: datetime, today: date, extended: bool = False,
          price_now: float | None = None) -> tuple[float | None, float | None]:
    """(reference, latest price) of one symbol at a check. The reference uses the bars that had closed before the
    current one, like the backtest's `references`: the highest of the last window_bars closes, or the first of them.
    None while there aren't that many (a new listing, or a feed gap). `extended` (a check outside regular hours): the
    price is `price_now`, the broker's then (None: it has none), and every regular-hours bar has closed before it."""
    if series is None:
        return None, price_now if extended else None
    s = series.dropna()
    if s.empty:
        return None, price_now if extended else None
    price = price_now if extended else float(s.iloc[-1])
    if bot.interval == "1d":
        hist = s[[d < today for d in s.index.date]]
    else:  # the bar that just closed is "now"; the window is the ones before it
        hist = s[s.index <= moment - timedelta(minutes=INTERVAL_MINUTES[bot.interval])]
    if not extended and len(hist) and hist.index[-1] == s.index[-1]:
        hist = hist.iloc[:-1]  # out of hours (a preview) the latest bar IS the price: it can't be its own reference
    window = hist.tail(window_bars(bot))
    if len(window) < window_bars(bot):
        return None, price
    return float(window.max() if bot.drop_from == "high" else window.iloc[0]), price


def daily_move(bars: pd.DataFrame) -> float | None:
    """A symbol's usual daily move from its daily bars (High, Low, Close) of the days before today: the average of the
    last MOVE_DAYS daily ranges (high to low, stretched to the previous close when the price gapped past it), each as a
    fraction of that day's close. None with fewer days. The backtest's daily_moves: keep the two the same."""
    b = bars.dropna()
    if len(b) < MOVE_DAYS:
        return None
    prev = b["Close"].shift(1)
    ranges = pd.concat([b["High"] - b["Low"], (b["High"] - prev).abs(), (b["Low"] - prev).abs()], axis=1).max(axis=1)
    return float((ranges / b["Close"]).tail(MOVE_DAYS).mean())


_move_cache: dict[tuple[str, date], float] = {}


def daily_moves(symbols: list[str], today: date) -> dict[str, float | None]:
    """Each symbol's usual daily move as of yesterday's close (see `daily_move`), from Yahoo's daily bars, once per
    symbol and day (one it couldn't tell is asked again at the next check)."""
    need = [s for s in symbols if (s, today) not in _move_cache]
    if need:
        yahoo = {s: s.replace(".", "-") for s in need}  # Yahoo writes share classes with a dash (BRK-B)
        try:
            df = yf.download(list(yahoo.values()), start=(today - timedelta(days=MOVE_HISTORY_DAYS)).isoformat(),
                             interval="1d", progress=False, auto_adjust=True)
        except Exception as e:  # yfinance raises many different things on network trouble
            raise BrokerError(f"daily bars failed: {e}") from e
        if df is None or df.empty:
            raise BrokerError("no daily bars from Yahoo (unknown symbols or data feed down)")
        if not isinstance(df.columns, pd.MultiIndex):  # one symbol: plain columns
            df.columns = pd.MultiIndex.from_product([df.columns, list(yahoo.values())[:1]])
        df = df[[d.date() < today for d in df.index]]  # today's bar is still forming
        if len(_move_cache) > 5000:
            _move_cache.clear()
        for s, y in yahoo.items():
            if y not in df.columns.get_level_values(1):
                continue
            move = daily_move(pd.DataFrame({f: df[(f, y)] for f in ("High", "Low", "Close")}))
            if move is not None:
                _move_cache[(s, today)] = move
    return {s: _move_cache.get((s, today)) for s in symbols}


_trend_cache: dict[tuple[str, date], bool] = {}


def uptrend(symbols: list[str], today: date) -> dict[str, bool]:
    """Was each symbol in a long-term uptrend at yesterday's close: its 50-day average above its 200-day one? (Fewer
    than 200 days of history: no.) The backtest's `uptrend`. Daily closes from Yahoo, once per symbol and day."""
    need = [s for s in symbols if (s, today) not in _trend_cache]
    if need:
        closes = yahoo_closes(need, today - timedelta(days=TREND_HISTORY_DAYS))
        closes = closes[[d < today for d in closes.index.date]]
        if len(_trend_cache) > 5000:
            _trend_cache.clear()
        for s in need:
            c = closes[s].dropna() if s in closes else pd.Series(dtype=float)
            _trend_cache[(s, today)] = bool(len(c) >= 200 and c.tail(50).mean() > c.tail(200).mean())
    return {s: _trend_cache[(s, today)] for s in symbols}


# ---------------------------------------------------------------------------
# When
# ---------------------------------------------------------------------------

def _moments(bot: Bot, day: date) -> list[datetime]:
    """The day's check moments (UTC), in order. Intraday intervals: the end of each bar from the open, before the close
    (an order can't go out at 16:00). "1d": the start of the close window (15:30). Empty on a non-trading day."""
    if bot.interval == "1d":
        w = slot_window(day, "close", settings.decision_minutes_after_open, settings.decision_minutes_before_close)
        return [] if w is None else [w[0]]
    bounds = session_bounds(day)
    if bounds is None:
        return []
    open_, close = bounds
    step = timedelta(minutes=INTERVAL_MINUTES[bot.interval])
    out, t = [], open_ + step
    while t < close:
        out.append(t)
        t += step
    return out


def _extended_moments(bot: Bot, day: date, part: str) -> list[datetime]:
    """The check moments (UTC) of one part of trading day `day` outside regular hours ("overnight", "pre", "after"):
    every bar of the interval from its start, EXTENDED_STEP minutes apart at least and at most."""
    w = hours_window(day, part)
    if w is None:
        return []
    low, high = EXTENDED_STEP
    step = timedelta(minutes=min(max(INTERVAL_MINUTES[bot.interval], low), high))
    out, t = [], w[0] + step
    while t < w[1]:
        out.append(t)
        t += step
    return out


def _day_moments(bot: Bot, day: date) -> list[datetime]:
    """All of trading day `day`'s check moments for this bot, in order: with extended_hours, its overnight (the evening
    before) and pre-market ones first and its after-hours ones last."""
    if not trades_extended(bot):
        return _moments(bot, day)
    return [*_extended_moments(bot, day, "overnight"), *_extended_moments(bot, day, "pre"), *_moments(bot, day),
            *_extended_moments(bot, day, "after")]


def check_moment(bot: Bot, now: datetime) -> datetime | None:
    """The check this moment belongs to: the latest of the moments of the part of the day `now` is in, at or before
    `now`, while that part lasts (regular hours; outside them only with trades_extended). None before the first one,
    when the market is closed, and on holidays."""
    at = hours_at(now)
    if at is None:
        return None
    part, day = at
    if part == "regular":
        moments = _moments(bot, day)
    elif trades_extended(bot):
        moments = _extended_moments(bot, day, part)
    else:
        return None
    past = [m for m in moments if m <= now]
    return past[-1] if past else None


def due(bot: Bot, now: datetime) -> bool:
    """Has a check moment passed that this bot hasn't checked since? Restart-safe: from Bot.last_decision_at. After a
    long outage it checks once, at the latest moment, not once per missed one."""
    moment = check_moment(bot, now)
    return moment is not None and (bot.last_decision_at is None or bot.last_decision_at < moment)


def next_check_at(bot: Bot, now: datetime) -> datetime | None:
    """When the scheduler next checks this bot (the dashboard shows it). None unless active: a paused bot still checks
    its holdings' exits, but buys nothing."""
    if bot.status != "active":
        return None
    if due(bot, now):
        return now
    day = ny_date(now)
    for _ in range(15):  # at most ~2 weeks of holidays in a row
        for m in _day_moments(bot, day):
            if m > now:
                return m
        day += timedelta(days=1)
    return None


# ---------------------------------------------------------------------------
# The watchlist
# ---------------------------------------------------------------------------

def watchlist(session: Session, bot: Bot) -> list[WatchItem]:
    return list(session.scalars(select(WatchItem).where(WatchItem.bot_id == bot.id).order_by(WatchItem.symbol)))


def end_fall(item: WatchItem) -> None:
    """Stop following a symbol's fall: bought, back up, sold or blacklisted."""
    item.dip_reference = item.armed_at = item.trough_price = item.trough_at = item.turned_at = None


def blacklist(session: Session, bot: Bot, item: WatchItem, now: datetime, reason: str, until: date | None = None) -> None:
    """No more buys of it until you re-enable it, or until the trading day `until` (a stop with reenable_days)."""
    item.status, item.blacklisted_at, item.blacklist_reason, item.reenable_on = "blacklisted", now, reason, until
    item.in_zone = False
    end_fall(item)
    log_event(session, bot.id, "risk", f"{item.symbol} blacklisted: {reason}. No more buys {until_text(until)}.", "warning", now)


def until_text(until: date | None) -> str:
    return f"until {until:%a %b} {until.day} (or until you re-enable it)" if until else "until you re-enable it"


def reenable(item: WatchItem) -> None:
    """Back on the watchlist: its dips may be bought again; a fall still under way is followed afresh."""
    item.status, item.blacklisted_at, item.blacklist_reason, item.reenable_on = "watching", None, None, None
    end_fall(item)


def signal(session: Session, bot: Bot, symbol: str, kind: str, now: datetime, message: str, outcome: str = "",
           price: float | None = None, reference: float | None = None, change: float | None = None) -> Signal:
    """Save a recommendation (see models.SIGNAL_KINDS). The dashboard lists them and can notify you."""
    s = Signal(bot_id=bot.id, symbol=symbol, kind=kind, created_at=now, message=message, outcome=outcome, price=price,
               reference_price=reference, change_pct=None if change is None else round(change * 100, 2))
    session.add(s)
    notify.dip_signal(session, bot, s)  # by email too, for those who chose the signals
    return s


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

def _pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def _zone_note(bot: Bot, fall: float | None, move: float | None) -> str:
    """' (a 1.0% fall at its price)', ' (1.5x its 1.4% daily move)': a symbol's own buy zone, for the messages."""
    if fall is None or bot.drop_mode not in ("price", "volatility"):
        return ""
    if bot.drop_mode == "price":
        return f" (a {fall:.1%} fall at its price)"
    return f" (a {fall:.1%} fall: {_num(bot.drop_atr or 1.5)}x its {move:.1%} daily move)"


def check(session: Session, bot: Bot, broker: Broker, now: datetime, kind: str, bars_fn=None, news_fn=None,
          trend_fn=None, moves_fn=None, splits_fn=None, hours: str | None = None) -> Decision | None:
    """One check of every symbol (see the module docstring): exits, then where each stands, then buys.

    kind: 'scheduled' (the interval), 'manual' (Run now while the market is open and the bot active), 'preview' (Run now
    otherwise: shows what it WOULD do; no order, no signal). A scheduled check that changed nothing leaves no Decision
    behind (a 15-minute bot checks 25 times a day): it returns None. Marks the check as done (last_decision_at) only
    once the prices came in, so a failed download is retried; its exits run anyway, on the broker's quotes.
    `hours`: a check outside regular hours ("pre", "after", "overnight"; see the module's doc), inside the broker's
    extended_hours() so its quotes are that part of the day's."""
    bars_fn, news_fn, trend_fn, moves_fn = bars_fn or yahoo_bars, news_fn or get_news, trend_fn or uptrend, moves_fn or daily_moves
    at = hours_at(now) if hours else None
    today = at[1] if at else ny_date(now)  # overnight: the next trading day
    late = broker.price_delay(hours) if hours else 0
    trade = kind != "preview"
    buying = trade and bot.status == "active"
    items = watchlist(session, bot)
    by_symbol = {i.symbol: i for i in items}
    held = {h.symbol: h for h in holdings(session, bot)}
    symbols = list(dict.fromkeys([*by_symbol, *held]))
    moment = check_moment(bot, now) or now

    decision: Decision | None = None

    def decide() -> Decision:  # created on first need: orders point at it
        nonlocal decision
        if decision is None:
            decision = Decision(bot_id=bot.id, session_date=today, kind=kind, action="HOLD", confidence=1.0, created_at=now)
            session.add(decision)
            session.flush()
        return decision

    failed = None
    try:
        closes = bars_fn(symbols, bot.interval, history_start(bot, today)) if symbols else pd.DataFrame()
    except Exception as e:  # BrokerError, or a malformed download: never buy on prices we couldn't read, but the
        # exits below go on, on the broker's quotes: a stop-loss mustn't wait for Yahoo
        closes = pd.DataFrame()
        failed = f"Prices failed, no buys this check (stops and targets checked on the broker's quotes): {e}"

    # Stock splits: the holdings' records follow them (a preview too: a split is a fact, not a decision); a symbol
    # splitting today is neither bought nor followed today (see splits.py)
    split_today = splits.apply(session, bot, today, splits_fn, now)

    if trade and not failed:  # a stop's blacklist that is over (reenable_days): watched again, as in the backtest
        for item in items:
            if item.status == "blacklisted" and item.reenable_on and item.reenable_on <= today:
                reenable(item)
                log_event(session, bot.id, "risk", f"{item.symbol} re-enabled: its blacklist after the stop-loss is over", now=now)

    now_prices: dict[str, float | None] = {}  # outside regular hours: the broker's price of each symbol (None: none) ...
    no_price: dict[str, str] = {}  # ... and why it has none (a bid/ask too wide, a stale price)
    if hours:
        for s in symbols:
            try:
                now_prices[s] = _quote(broker, s, now, fresh=trade, late=late).price
            except BrokerError as e:
                now_prices[s], no_price[s] = None, str(e)
    levels = {s: stand(closes[s] if s in closes else None, bot, moment, today, bool(hours), now_prices.get(s))
              for s in symbols}
    pending = {o.symbol for o in open_orders(session, bot)}
    lines: list[str] = []
    bought: list[str] = []
    sold: list[str] = []
    events = 0  # signals saved: a scheduled check that saved one is worth a Decision row
    moves: dict[str, float | None] = {}  # drop_mode "volatility": each symbol's usual daily move
    if bot.drop_mode == "volatility" and items and not failed:
        try:
            moves = moves_fn([i.symbol for i in items], today)
        except Exception as e:  # can't tell the daily moves: no new falls, the rest of the check goes on
            lines.append(f"Daily moves failed ({e}): no new buy zones this check")

    # 1. Exits, on fresh quotes
    for s, h in held.items():
        if s in pending:
            lines.append(f"{s}: an order is still pending at the broker")
            continue
        try:
            q = _quote(broker, s, now, fresh=trade, late=late)
        except BrokerError as e:
            lines.append(f"{s}: held, no quote to check its exits ({e})")
            continue
        h.last_price, h.last_price_at = q.price, q.at
        change = q.price / h.entry_price - 1 if h.entry_price else 0.0
        if h.stop_price is not None and q.price <= h.stop_price:
            reason = "stop-loss"
        elif h.target_price is not None and q.price >= h.target_price:
            reason = "target"
        elif bot.max_hold_days and not hours and sessions_since(ny_date(h.opened_at), today) >= bot.max_hold_days:
            reason = "time"  # outside regular hours it waits for them: nothing urgent about it
        else:
            lines.append(f"{s}: held {fmt_qty(h.shares)} sh, ${q.price:.2f} ({_pct(change)} from the buy); target "
                         f"${h.target_price or 0:.2f}, stop ${h.stop_price or 0:.2f}")
            continue
        if not trade:
            lines.append(f"{s}: would sell ({reason}) at ${q.price:.2f}, {_pct(change)} from the buy")
            continue
        if hours and (why := broker.extended_blocked(s, hours)):
            lines.append(f"{s}: {reason} at ${q.price:.2f} ({_pct(change)}), but {why}: sold in the next part of the "
                         "day that trades it")
            continue
        if split := _unrecorded_split(session, bot, broker, h, q.price, now):
            lines.append(split)
            continue
        order = submit_order(session, bot, broker, "SELL", h.shares, reason, now, decide(), symbol=s,
                             limit_price=limit_for("SELL", q.price, hours) if hours else None)
        done = _describe(order)
        if order.status in NOT_SENT:  # still held: the next check tries again
            lines.append(f"{s}: {reason} at ${q.price:.2f} ({_pct(change)}), but {done.rstrip('.')}. Still held: tried again at "
                         "the next check")
            continue
        sold.append(s)
        lines.append(f"{s}: {reason} at ${q.price:.2f} ({_pct(change)}): {done}")
        item = by_symbol.get(s)
        if item is not None:
            item.sold_on = today
            end_fall(item)
        events += 1
        if reason == "stop-loss":
            until = sessions_after(today, bot.reenable_days) if bot.reenable_days else None
            signal(session, bot, s, "stop", now, f"{s} fell to ${q.price:.2f}, under its stop ${h.stop_price:.2f} "
                   f"({_pct(change)} from the buy): sell", f"{done}. Blacklisted {until_text(until)}." if item else done,
                   q.price, h.reference_price, change)
            if item is not None:
                blacklist(session, bot, item, now, f"stop-loss at ${q.price:.2f} (stop ${h.stop_price:.2f})", until)
        elif reason == "target":
            signal(session, bot, s, "up", now, f"{s} is back at ${q.price:.2f}, its target ${h.target_price:.2f} "
                   f"({_pct(change)} from the buy): sell", done, q.price, h.reference_price, change)
        else:
            signal(session, bot, s, "time", now, f"{s} held {bot.max_hold_days} trading days without getting back "
                   f"({_pct(change)} from the buy): sell", done, q.price, h.reference_price, change)

    if failed:  # the check isn't done (last_decision_at stays): the scheduler tries it again
        if kind == "scheduled":
            log_event(session, bot.id, "error", failed, "error", now)
            if decision is None:
                session.commit()
                return None
        d = decide()
        d.action = "SELL" if sold else "HOLD"
        d.steps = lines
        d.reasoning = f"Sold {', '.join(sold)}." if sold else "No buys: no prices."
        d.outcome = failed
        session.commit()
        return d

    # 2. Where each watched symbol stands; falls that start or end
    rebound = bool(bot.rebound)  # NULL on bots from before the option: buy at once, as they always did
    up = 1 + (bot.rebound_pct or 0.01)
    zone: dict[str, bool] = {}
    entered: list[str] = []
    turned: dict[str, tuple[bool, float]] = {}  # waiting for the turn: symbol -> (first turn of its fall?, its low)
    unpriced: set[str] = set()  # outside regular hours, no price to trade on now: its state stays as the last check left it
    for item in items:
        s = item.symbol
        ref, price = levels[s]
        if hours and price is None:
            zone[s] = False
            unpriced.add(s)
            continue
        item.checked_at, item.last_price, item.reference_price = now, price, ref
        item.drop = round(1 - price / ref, 6) if ref and price else None
        item.buy_drop = buy_fall(bot, ref, moves.get(s))
        zone[s] = (item.drop is not None and item.buy_drop is not None and item.drop >= item.buy_drop - 1e-12
                   and s not in split_today)
        following = (item.status == "watching" and not (s in held and s not in sold) and price is not None
                     and s not in split_today)
        if trade:  # a preview changes no state: the next real check still sees a new fall as new
            if following and item.dip_reference:
                if item.trough_price is None or price < item.trough_price:
                    item.trough_price, item.trough_at = price, now
                if price >= item.dip_reference:  # back where the fall started before it was bought: that dip is over
                    events += 1
                    signal(session, bot, s, "up", now, f"{s} is back at ${price:.2f}, where its fall started "
                           f"(${item.dip_reference:.2f}): the dip is over",
                           f"Not bought: it never turned up {bot.rebound_pct:.1%} from its low first." if rebound
                           else "Not held: nothing to sell.", price, item.dip_reference, price / item.dip_reference - 1)
                    end_fall(item)
            if following and zone[s] and item.dip_reference is None:  # a new fall: follow it
                entered.append(s)
                item.dip_reference, item.armed_at, item.turned_at = ref, now, None
                item.trough_price, item.trough_at = price, now
            item.in_zone = zone[s]
        if rebound and following and item.dip_reference and item.trough_price:
            low = min(item.trough_price, price)
            if price >= low * up - 1e-9 and price < item.dip_reference:
                turned[s] = (item.turned_at is None, low)
                if trade and item.turned_at is None:
                    item.turned_at = now

    # 3. Buys, deepest fall first: falls in the buy zone, or with `rebound` the ones that just turned up
    def buy_reference(i: WatchItem) -> float | None:
        return i.dip_reference if rebound else i.reference_price

    def fall(i: WatchItem) -> float:
        ref = buy_reference(i)
        return 1 - i.last_price / ref if ref and i.last_price else 0.0

    notes: dict[str, str] = {s: "it splits today: not bought or followed before tomorrow" for s in split_today
                             if s in by_symbol and s not in held}
    notes.update({s: f"no price to trade on now ({no_price.get(s, 'none')})" for s in unpriced})
    candidates = sorted((i for i in items if i.status == "watching" and i.symbol not in held and i.symbol not in pending
                         and (i.symbol in turned if rebound else zone[i.symbol])), key=lambda i: -fall(i))
    in_use = len([s for s in held if s not in sold]) + len(pending - set(held))
    free = bot.max_positions - in_use
    budget = bot.cash
    topping = bool(bot.top_up) and any(s not in sold for s in held)
    paid = True  # the account could tell what it can pay
    if (candidates or topping) and buying:
        try:
            bp = broker.buying_power()  # a real account: never more than it can pay
        except BrokerError as e:
            bp, paid = 0.0, False
            lines.append(f"Buying power unknown ({e}): no buys this check")
        if bp is not None:
            budget = min(budget, bp)
    slot = bot_equity(session, bot, None) / bot.max_positions
    topped: list[str] = []
    if topping:  # money was added with "top up": the holdings get theirs first (see top_up)
        if trade and not buying:
            lines.append("Top-up of the holdings: waits until the bot is resumed")
        elif hours:
            lines.append("Top-up of the holdings: waits for regular hours")
        elif trade and not paid:
            lines.append("Top-up of the holdings: waits for the next check (buying power unknown)")
        else:  # a preview shows it; a check that can buy does it, once
            ups, spent, topped = top_up(session, bot, broker, now, held, set(sold) | pending, by_symbol, slot, budget,
                                        decide, send=trade)
            lines.extend(ups)
            budget -= spent
            if trade:
                bot.top_up = None
    elif bot.top_up and trade:
        bot.top_up = None  # nothing held any more: nothing to top up
    trend = None
    for item in candidates:
        s, ref = item.symbol, buy_reference(item)
        if not buying:
            notes[s] = "the bot is paused" if trade else f"would buy (a {fall(item):.1%} fall)" if free > 0 else "all slots in use"
            free -= 1
            continue
        if item.sold_on == today:
            notes[s] = "sold today: not bought again before tomorrow"
            continue
        if item.news_blocked_on == today:
            notes[s] = f"the news was {item.news_sentiment or 'bearish'} today"
            continue
        if free <= 0:
            notes[s] = f"all {bot.max_positions} slots in use"
            continue
        if why := broker.buy_blocked(s):  # e.g. a partnership on Alpaca live: no order, so no rejection email each check
            notes[s] = f"not bought: {why}"
            continue
        if hours and (why := broker.extended_blocked(s, hours)):  # e.g. not traded overnight
            notes[s] = f"not bought: {why}"
            continue
        if bot.trend_filter:
            if trend is None:
                try:
                    trend = trend_fn([c.symbol for c in candidates], today)
                except Exception as e:  # can't tell the trend: don't buy blind
                    trend = {}
                    lines.append(f"Trend filter failed ({e}): no buys this check")
            item.trend_ok = trend.get(s)
            if not item.trend_ok:
                notes[s] = "not in an uptrend (50-day average under the 200-day)"
                continue
        try:
            q = _quote(broker, s, now, late=late)
        except BrokerError as e:
            notes[s] = f"no fresh quote ({e})"
            continue
        if rebound:
            low = turned[s][1]
            if q.price < low * up - 1e-9 or q.price >= ref:
                notes[s] = f"${q.price:.2f} at the quote: not {bot.rebound_pct:.1%} up from its low ${low:.2f} under ${ref:.2f}"
                continue
        elif 1 - q.price / ref < item.buy_drop - 1e-12:
            notes[s] = f"back up to ${q.price:.2f} at the quote: no longer a {item.buy_drop:.1%} fall"
            continue
        if bot.news:
            verdict = news_fn(s, today, now)
            item.news_sentiment, item.news_at = str(verdict.get("sentiment") or "unavailable")[:16], now
            if item.news_sentiment == "bearish":
                item.news_blocked_on = today
                events += 1
                why = next((x for x in verdict.get("steps") or [] if x.startswith("News (")), "")
                signal(session, bot, s, "news", now, f"{s} fell {1 - q.price / ref:.1%}, but the news is bearish: the fall may "
                       f"have a reason. {why}".strip(), "Not bought today.", q.price, ref, q.price / ref - 1)
                notes[s] = "bearish news: not bought today"
                continue
        limit = limit_for("BUY", q.price, hours) if hours else None
        unit = (limit or q.price * (1 + bot.slippage_pct)) * (1 + bot.fee_pct)  # a limit buy may cost up to its limit
        split, whole_why = bool(bot.fractional), ""
        if split:
            try:
                split = broker.fractionable(s)
                whole_why = "" if split else f"; {s} can't be bought in fractions at {broker.name}"
            except BrokerError as e:
                split, whole_why = False, f"; fractions unknown ({e})"
        shares = affordable(min(slot, budget), unit, split)
        if shares <= 0:
            notes[s] = (f"a slot (${min(slot, budget):,.2f}) is under the $1 smallest fractional order" if split
                        else f"a slot (${min(slot, budget):,.0f}) can't buy one share at ${q.price:.2f}{whole_why}")
            continue
        order = submit_order(session, bot, broker, "BUY", shares, "dip", now, decide(), symbol=s, reference_price=ref,
                             notional=dollars(shares, unit, bot.fee_pct) if split else None, limit_price=limit)
        if order.status in NOT_SENT:  # not bought: the fall is still followed, the slot and the money still free
            notes[s] = f"not bought: {_describe(order)}"
            continue
        budget -= shares * unit
        free -= 1
        bought.append(s)
        news_note = f"; news {item.news_sentiment}" if bot.news else ""
        notes[s] = f"bought: {_describe(order)}{news_note}{whole_why}"

    # The signals: a fall that just started ("down"); with `rebound` its turn up ("rebound": the first one, or the one it
    # was bought on); without, a fall still on that was bought once a slot freed up
    if trade:
        for s in entered:
            item = by_symbol[s]
            message = (f"{s} is {item.drop:.1%} under its {window_label(bot)} ${item.reference_price:.2f} at ${item.last_price:.2f}: "
                       + ("fell into the buy zone" if rebound else "buy zone") + _zone_note(bot, item.buy_drop, moves.get(s)))
            outcome = (f"Waiting for it to turn up {bot.rebound_pct:.1%} from its low (${item.last_price * up:.2f} or more if it "
                       "falls no further)." if rebound else _sentence(notes.get(s, "not bought")))
            events += 1
            signal(session, bot, s, "down", now, message, outcome, item.last_price, item.reference_price, -item.drop)
        for item in candidates:
            s = item.symbol
            if rebound and (turned[s][0] or s in bought):
                low, ref = turned[s][1], buy_reference(item)
                later = "" if turned[s][0] else " (still up from its low)"
                events += 1
                signal(session, bot, s, "rebound", now, f"{s} turned up {item.last_price / low - 1:+.1%} from its low ${low:.2f} "
                       f"to ${item.last_price:.2f}{later}: bearish turned bullish, buy", _sentence(notes.get(s, "not bought")),
                       item.last_price, ref, item.last_price / ref - 1)
            elif not rebound and s in bought and s not in entered:
                events += 1
                signal(session, bot, s, "down", now, f"{s} is {item.drop:.1%} under its {window_label(bot)} "
                       f"${item.reference_price:.2f} at ${item.last_price:.2f} (still in the buy zone): buy zone",
                       _sentence(notes.get(s, "not bought")), item.last_price, item.reference_price, -item.drop)
        for s in bought:
            end_fall(by_symbol[s])
    for item in items:
        if item.symbol in held and item.symbol not in sold:
            continue
        if item.status == "blacklisted":
            lines.append(f"{item.symbol}: blacklisted ({item.blacklist_reason or 'by you'}) {until_text(item.reenable_on)}")
        elif item.symbol in unpriced:
            lines.append(f"{item.symbol}: {notes[item.symbol]}")
        elif item.drop is None:
            lines.append(f"{item.symbol}: not enough prices yet for a {window_label(bot)}")
        elif rebound and item.dip_reference and item.symbol not in notes:
            lines.append(f"{item.symbol}: ${item.last_price:.2f}, fell from ${item.dip_reference:.2f}; waiting for the turn: "
                         f"low ${item.trough_price or item.last_price:.2f}, buys at ${(item.trough_price or item.last_price) * up:.2f} or more")
        else:
            state = notes.get(item.symbol) or ("in the buy zone" if zone[item.symbol] else "watching")
            buy_at = (f"buy at ${item.reference_price * (1 - item.buy_drop):.2f} or under{_zone_note(bot, item.buy_drop, moves.get(item.symbol))}"
                      if item.buy_drop is not None else "no daily move yet: no buy zone")
            lines.append(f"{item.symbol}: ${item.last_price:.2f}, {-item.drop:+.1%} vs its {window_label(bot)} "
                         f"${item.reference_price:.2f} ({buy_at}): {state}")

    if trade:
        bot.last_decision_date, bot.last_decision_at = today, now
        mark_to_market(session, bot, bot.last_price or bot.allocated_cash, now)
    if kind == "scheduled" and decision is None and not events:
        session.commit()
        return None
    d = decide()
    d.action = "TRADE" if (bought or topped) and sold else "BUY" if bought or topped else "SELL" if sold else "HOLD"
    d.steps = [f"Buy {fall_label(bot)} under the {window_label(bot)}"
               + (f" once it turns up {bot.rebound_pct:.1%} from its low" if rebound else "") + "; sell at "
               f"{'the reference' if bot.target_mode == 'reference' else f'+{bot.rise_pct:.0%}'}, stop {bot.stop_pct:.0%}"
               + ("; fractions of a share" if bot.fractional else "")] + (
        [f"{HOURS_TEXT[hours]}: limit orders {EXTENDED_LIMIT[hours]:.0%} past the price"] if hours else []) + lines
    in_zone = [i.symbol for i in candidates]
    if bought or sold or topped:
        d.reasoning = _sentence("; ".join(filter(None, [f"bought {', '.join(bought)}" if bought else "",
                                                        f"topped up {', '.join(topped)}" if topped else "",
                                                        f"sold {', '.join(sold)}" if sold else ""])))
    else:
        waiting = [i.symbol for i in items if rebound and i.dip_reference and i.symbol not in turned]
        why = "; ".join(f"{s}: {notes[s]}" for s in in_zone if s in notes)
        d.reasoning = (f"{'Turned up' if rebound else 'In the buy zone'}: {', '.join(in_zone)}, not bought ({why})." if in_zone
                       else f"Waiting for the turn: {', '.join(waiting)}." if waiting
                       else "Nothing in the buy zone, nothing to sell.")
    d.outcome = ("Preview only (market closed or bot paused): no order sent. " if kind == "preview" else "") + d.reasoning
    session.commit()
    return d


SPLIT_MATCH = 0.35  # how close the account's share ratio and the price ratio must be to call it a split
MIN_SPLIT = 1.2  # the smallest share ratio taken for a split (the smallest in practice: 5-for-4, 1.25x the shares)


def _unrecorded_split(session: Session, bot: Bot, broker: Broker, h: Holding, price: float, now: datetime) -> str | None:
    """Before an exit on a real account: is this a split the split data doesn't show yet (splits.py)? Then the account
    holds a different number of shares than the bots' records, by about the same ratio as the price moved from the
    buy (10x the shares at a tenth of the price; a share bought by hand doesn't move the price). Not sold at levels
    from before the split: the bot pauses and says so; the split is applied once the data has it (asked again at the
    next check). Not a split: more shares at a higher price, or fewer at a lower one (a split moves them opposite ways);
    and any difference while an order for the symbol works on the account (another bot's sale filling as we look).
    Returns the line for the check, or None (the exit goes ahead)."""
    try:
        have = broker.position_qty(h.symbol)
    except BrokerError:
        return None
    view = others_hold(session, bot, h.symbol)
    records = h.shares + (view[0] if view else 0.0)
    if have is None or records <= 0 or not h.entry_price or have <= 0:
        return None  # the simulator (no account), or nothing to compare
    shares_ratio, price_ratio = have / records, h.entry_price / price
    split_like = shares_ratio >= MIN_SPLIT and price_ratio > 1 or shares_ratio <= 1 / MIN_SPLIT and price_ratio < 1
    if not split_like or abs(shares_ratio / price_ratio - 1) > SPLIT_MATCH:
        return None
    try:
        if broker.order_working(h.symbol):  # asked only now: one request, and only when the shares look split
            return None  # the account is moving under us: its count says nothing (the next check compares again)
    except BrokerError:
        pass  # can't tell: a pause costs less than selling at levels from before a split
    splits.forget(h.symbol)
    if bot.status == "active":
        bot.status = "paused"
        log_event(session, bot.id, "reconcile", f"{h.symbol}: the account holds {fmt_qty(have)} shares where the bots' records "
                  f"say {fmt_qty(records)}, and it trades at ${price:,.2f} after a buy at ${h.entry_price:,.2f}: a split the "
                  "split data doesn't show yet. Not sold at its levels from before it. Paused: the split is applied as "
                  "soon as the data has it; resume once the holding looks right.", "error", now)
    return (f"{h.symbol}: ${price:.2f} and {fmt_qty(have)} shares in the account against {fmt_qty(records)} recorded: "
            "a split not in the data yet; not sold")


def top_up(session: Session, bot: Bot, broker: Broker, now: datetime, held: dict[str, Holding], skip: set[str],
           by_symbol: dict[str, WatchItem], slot: float, budget: float, decide, send: bool) -> tuple[list[str], float, list[str]]:
    """Money was added with "top up" (POST /bots/{id}/capital): bring each holding up to a full slot -- 1/max_positions
    of the equity now, the size a new buy gets -- at today's price, so the positions already open get their share of it
    too, like a rotation bot's top-up. The holding's exit levels follow its new average buy: the stop stop_pct under it,
    the target still the price its fall started from (or rise_pct above the new average); its days held still count
    from the first buy. Left as they are: holdings in `skip` (sold this check, an order pending), ones no longer on the
    watchlist or blacklisted, and ones less than MIN_TRADE_OF_SLOT of a slot short of it (the top-up would mostly pay
    slippage). Never more than `budget`. send=False (a preview): says what it would buy.
    Returns (one line per holding, what it spent or would spend, the symbols topped up)."""
    lines: list[str] = []
    spent = 0.0
    topped: list[str] = []
    for s, h in sorted(held.items()):
        if s in skip:
            continue
        item = by_symbol.get(s)
        if item is None or item.status != "watching":
            lines.append(f"{s}: not topped up ({'no longer on the watchlist' if item is None else 'blacklisted'})")
            continue
        try:
            q = _quote(broker, s, now, fresh=send)
        except BrokerError as e:
            lines.append(f"{s}: not topped up, no fresh quote ({e})")
            continue
        value = h.shares * q.price
        short = slot - value
        if short < max(MIN_TRADE_OF_SLOT * slot, MIN_FRACTIONAL_ORDER):
            lines.append(f"{s}: not topped up, already a full slot (${value:,.2f} of ${slot:,.2f})")
            continue
        unit = q.price * (1 + bot.slippage_pct) * (1 + bot.fee_pct)
        split, whole_why = bool(bot.fractional), ""
        if split:
            try:
                split = broker.fractionable(s)
                whole_why = "" if split else f"; {s} can't be bought in fractions at {broker.name}"
            except BrokerError as e:
                split, whole_why = False, f"; fractions unknown ({e})"
        shares = affordable(min(short, budget - spent), unit, split)
        if shares <= 0:
            lines.append(f"{s}: not topped up, ${min(short, budget - spent):,.2f} of the ${short:,.2f} it is short "
                         f"{'is under the $1 smallest fractional order' if split else f'buys no whole share at ${q.price:.2f}'}"
                         f"{whole_why}")
            continue
        spent += shares * unit
        if not send:
            lines.append(f"{s}: would top up {fmt_qty(shares)} sh at ${q.price:.2f} (${shares * unit:,.2f}): "
                         f"${value:,.2f} -> a full slot of ${slot:,.2f}{whole_why}")
            continue
        order = submit_order(session, bot, broker, "BUY", shares, "top-up", now, decide(), symbol=s,
                             reference_price=h.reference_price, notional=dollars(shares, unit, bot.fee_pct) if split else None)
        if order.status in NOT_SENT:
            spent -= shares * unit
            lines.append(f"{s}: not topped up: {_describe(order)}")
            continue
        topped.append(s)
        after = (f"; now {fmt_qty(h.shares)} sh, average ${h.entry_price:.2f}, stop ${h.stop_price:.2f}, target "
                 f"${h.target_price:.2f}" if order.status in ("filled", "partially_filled") and h.entry_price else "")
        lines.append(f"{s}: topped up to a full slot of ${slot:,.2f} (was ${value:,.2f}): {_describe(order)}{after}{whole_why}")
    if send:
        log_event(session, bot.id, "order", "Top-up after adding capital: " + ("; ".join(lines) or "nothing to top up"), now=now)
    return lines, spent, topped


def sell_one(session: Session, bot: Bot, broker: Broker, symbol: str, now: datetime) -> Order:
    """Sell one holding at market now (manual). The symbol stays on the watchlist, not blacklisted: it can be bought
    again from tomorrow."""
    h = session.scalar(select(Holding).where(Holding.bot_id == bot.id, Holding.symbol == symbol))
    if h is None or h.shares <= 0:
        raise ValueError(f"not holding {symbol}")
    item = session.scalar(select(WatchItem).where(WatchItem.bot_id == bot.id, WatchItem.symbol == symbol))
    if item is not None:
        item.sold_on = ny_date(now)
        end_fall(item)
    return submit_order(session, bot, broker, "SELL", h.shares, "manual", now, symbol=symbol)
