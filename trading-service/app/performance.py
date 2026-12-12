"""A bot's equity history with the money added and taken out set apart: the bot page's gain chart and its worst
drawdowns.

Each day's equity point (EquitySnapshot) is in dollars, so Add money makes it jump up and a withdrawal makes it fall,
though neither is a gain or a loss: the money only changes pockets. Two ways take them out:

- The gain in dollars: equity - what was put in and not taken out by then. Adds and withdrawals don't move it; its last
  point is the Money history's result. Buy & hold's gain is the same with its value, which buys and sells its basket
  with each move (trader.add_capital, withdraw.take_out).
- The return in %, each day's gain against what the bot had that day, chained (a "time-weighted" return). A drawdown is
  a fall of this line from a high: how much the bot's rules lost, whatever money came or went on the way. In dollars it
  would look smaller after a withdrawal and bigger after an add.

A move is counted in the first point measured after it (the point's updated_at), so an add made after the day's last
update is in the next day's point, as is the money. The money of a day's move was in the bot for part of that day only:
its return counts it for half of it (the "simple Dietz" rule).

The bot table's 1W and 1M columns are the same return line over the last week and month (Recent, change)."""

import calendar
from collections.abc import Sequence
from datetime import date, timedelta
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .market import ny_date
from .models import Bot, EquitySnapshot, MoneyMove
from .schemas import ChangeOut, DrawdownOut, DrawdownsOut, SnapshotOut

TOP = 5  # the drawdowns the bot page lists


def points(session: Session, bot: Bot) -> list[SnapshotOut]:
    """The bot's equity points, the earliest first, each with what was put in by then and the gains over it."""
    snaps = list(session.scalars(select(EquitySnapshot).where(EquitySnapshot.bot_id == bot.id).order_by(EquitySnapshot.day)))
    moves = sorted(session.execute(select(MoneyMove.at, MoneyMove.amount).where(MoneyMove.bot_id == bot.id)).all())
    return _points(bot, snaps, moves)


def _points(bot: Bot, snaps: Sequence, moves: Sequence) -> list[SnapshotOut]:
    """points() from rows already read: the snapshots by day, and every money move of the bot by time (.at, .amount),
    the earliest included even when the snapshots start later (what was put in by then counts them all)."""
    out, put_in, i = [], bot.allocated_cash, 0
    for s in snaps:
        while i < len(moves) and moves[i].at <= s.updated_at:
            put_in += moves[i].amount
            i += 1
        # Days from before buy & hold kept its value: no money had been added yet, so the starting capital alone
        bench = s.benchmark if s.benchmark is not None else (
            round(bot.allocated_cash * s.price / bot.benchmark_price, 2) if bot.benchmark_price else None)
        out.append(SnapshotOut(day=s.day, equity=s.equity, cash=s.cash, shares=s.shares, price=s.price, benchmark=bench,
                               put_in=round(put_in, 2), gain=round(s.equity - put_in, 2),
                               benchmark_gain=None if bench is None else round(bench - put_in, 2)))
    return out


def _falls(line: list[tuple[date, float, float]]) -> list[DrawdownOut]:
    """Every fall of `line` (day, level, gain in dollars) from a high, until it's back at that high or the line ends."""
    out: list[DrawdownOut] = []
    peak, low = line[0], None

    def fall(back: date | None) -> DrawdownOut:
        return DrawdownOut(peak_day=peak[0], bottom_day=low[0], recovered_day=back,
                           depth_pct=round((low[1] / peak[1] - 1) * 100, 2), loss=round(low[2] - peak[2], 2),
                           days=((back or line[-1][0]) - peak[0]).days)

    for p in line[1:]:
        if p[1] >= peak[1]:
            if low is not None:
                out.append(fall(p[0]))
                low = None
            peak = p
        elif low is None or p[1] < low[1]:
            low = p
    if low is not None:
        out.append(fall(None))
    return [d for d in out if d.depth_pct < 0]  # a fall too small to show as -0.01%


def _levels(value: float, put_in: float, rows: Sequence[tuple[float, float]]) -> list[float]:
    """The return line (module docstring) after a point worth `value` with `put_in` put in by then (1.0 there), at each
    next point (value, put_in): each day's gain against what the bot had that day, chained, the money moved that day
    counted for half of it. The bot's equity or buy & hold's value: both got the same money on the same days."""
    out, level = [], 1.0
    for v, p in rows:
        moved = p - put_in
        base = value + moved / 2
        if base > 0:  # never 0 in practice: a withdrawal leaves money in the bot
            level *= 1 + (v - value - moved) / base
        out.append(level)
        value, put_in = v, p
    return out


def drawdowns(bot: Bot, pts: list[SnapshotOut]) -> DrawdownsOut:
    """The bot's worst falls from a high on its return line (module docstring), and buy & hold's deepest over the same
    days. The line starts at the bot's start, so a bot that lost from its first day has fallen from what it started with."""
    start = ny_date(bot.created_at)
    levels = _levels(bot.allocated_cash, bot.allocated_cash, [(p.equity, p.put_in) for p in pts])
    line = [(start, 1.0, 0.0)] + [(p.day, lv, p.gain) for p, lv in zip(pts, levels)]
    level = line[-1][1]
    falls = _falls(line)
    high = max(x[1] for x in line)
    held = None
    if bot.benchmark_price and pts:
        # Buy & hold's units change only with the money moved, so its return is its price's
        held = min([d.depth_pct for d in _falls([(start, bot.benchmark_price, 0.0)] + [(p.day, p.price, 0.0) for p in pts])],
                   default=0.0)
    return DrawdownsOut(worst=sorted(falls, key=lambda d: d.depth_pct)[:TOP], now_pct=round((level / high - 1) * 100, 2),
                        buy_hold_max_pct=held)


class Point(NamedTuple):
    """A point of the line the 1W and 1M columns are read from: the bot's equity, buy & hold's value (None: no buy & hold
    price) and what was put in and not taken out by then."""

    day: date
    equity: float
    benchmark: float | None
    put_in: float


def month_before(day: date) -> date:
    """The same day a month earlier (the earlier month's last day when it is shorter: March 31 -> February 28)."""
    y, m = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def change(line: list[Point], since: date) -> ChangeOut:
    """How the bot did from the close of `since` to the line's last point (now): from the last point on or before that
    day, a bot started after it from its start (the line's first point, before it bought anything). On its return line,
    like the bot page's drawdowns, so money added or taken out on the way is neither a gain nor a loss."""
    i = max((k for k, p in enumerate(line) if p.day <= since), default=0)
    first, now = line[i], line[-1]

    def pct(rows: list[tuple[float, float]]) -> float:
        return round(((_levels(*rows[0], rows[1:]) or [1.0])[-1] - 1) * 100, 2)

    held = line[i:]
    bh = pct([(p.benchmark, p.put_in) for p in held]) if all(p.benchmark is not None for p in held) else None
    return ChangeOut(pct=pct([(p.equity, p.put_in) for p in held]), buy_hold_pct=bh, since=first.day, from_start=i == 0,
                     gain=round((now.equity - now.put_in) - (first.equity - first.put_in), 2))


class Recent:
    """The bot table's 1W and 1M columns for every bot at once (it sorts by them): the equity points of the last month
    and the one each bot's month is measured from, and every bot's money moves, in three reads."""

    COLUMNS = (EquitySnapshot.bot_id, EquitySnapshot.day, EquitySnapshot.equity, EquitySnapshot.cash,
               EquitySnapshot.shares, EquitySnapshot.price, EquitySnapshot.benchmark, EquitySnapshot.updated_at)

    def __init__(self, session: Session, today: date):
        self.today = today
        self.since = {"week": today - timedelta(days=7), "month": month_before(today)}
        first = self.since["month"]
        # Each bot's last point on or before a month ago (a long weekend, or a bot that stopped updating, leaves a gap)
        last = (select(EquitySnapshot.bot_id, func.max(EquitySnapshot.day).label("day"))
                .where(EquitySnapshot.day <= first).group_by(EquitySnapshot.bot_id).subquery())
        start = select(*self.COLUMNS).join(last, (EquitySnapshot.bot_id == last.c.bot_id) & (EquitySnapshot.day == last.c.day))
        rows = [*session.execute(start), *session.execute(select(*self.COLUMNS).where(EquitySnapshot.day > first))]
        self.snaps: dict[int, list] = {}
        for r in sorted(rows, key=lambda r: r.day):
            self.snaps.setdefault(r.bot_id, []).append(r)
        self.moves: dict[int, list] = {}
        for m in session.execute(select(MoneyMove.bot_id, MoneyMove.at, MoneyMove.amount)
                                 .where(MoneyMove.bot_id.is_not(None)).order_by(MoneyMove.at)):
            self.moves.setdefault(m.bot_id, []).append(m)

    def of(self, bot: Bot, equity: float, benchmark: float | None) -> dict[str, ChangeOut]:
        """The bot's week and month up to now: its line from its start through its points to `equity` and buy & hold's
        value (`benchmark`) as the Return column has them now, with every move made so far."""
        moves = self.moves.get(bot.id, [])
        start = Point(ny_date(bot.created_at), bot.allocated_cash, bot.allocated_cash if bot.benchmark_price else None,
                      bot.allocated_cash)
        now = Point(self.today, equity, benchmark, round(bot.allocated_cash + sum(m.amount for m in moves), 2))
        line = [start, *(Point(p.day, p.equity, p.benchmark, p.put_in)
                         for p in _points(bot, self.snaps.get(bot.id, []), moves)), now]
        return {k: change(line, since) for k, since in self.since.items()}
