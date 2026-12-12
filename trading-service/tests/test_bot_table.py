"""The overview's bot table, a page at a time (GET /bots/table): filtered by broker, kind and sector, sorted by a column
on the server, with what the page shows of every bot (counts per broker, totals, kind and sector choices, Halt all's
counts), and the history of the archived bots (GET /bots/archived)."""

from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_bot
from fastapi.testclient import TestClient

from app import main
from app.db import utcnow
from app.market import ny_date
from app.models import DIP, ROTATION, Bot, EquitySnapshot, Event, Holding, Order, WatchItem

PERIODS = {"practice": ["2025-04-09", "2026-01-08"], "exam": ["2026-01-09", "2026-10-09"],
           "stress": ["2024-07-09", "2025-04-08"]}


def setup(code: str, score: float, periods: dict = PERIODS) -> dict:
    """A tested setup's copy as a bot keeps it (main._setup_snapshot): its windows' returns 10, 20, -10 → All 18.8%."""
    return {"test_id": 1, "code": code, "name": f"{code} test", "study_id": 1, "study": "Sweep", "strategy": "dip",
            "score": score, "periods": periods, "config": {},
            "results": {"practice": {"total_return_pct": 10}, "exam": {"total_return_pct": 20}, "stress": {"total_return_pct": -10}},
            "started_at": "2026-10-15T12:00:00"}


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def bots(session) -> dict[str, int]:
    """Seven bots, oldest first (ids 1-7): their returns, positions, stars, setups, accounts and sectors differ."""
    a = make_bot(session, symbol="AAPL", rating=2, setup=setup("T1", 5.0))  # Tech; 0%
    b = make_bot(session, symbol="XOM", rating=5, cash=9_000.0, shares=10, cost_basis=1_000.0, last_price=120.0)  # +2%, +$200
    c = make_bot(session, symbol="NVDA", broker="alpaca-paper", cash=9_500.0,  # -5%; a setup without an All (two windows)
                 setup=setup("T2", -1.0, {p: PERIODS[p] for p in ("practice", "exam")}))
    d = make_bot(session, symbol="DIP", strategy=DIP, broker="alpaca-paper", cash=9_000.0, universe=["XOM", "CVX", "AAPL"],
                 drop_pct=0.05, lookback=1, lookback_unit="days", interval="1d", max_positions=2)  # Energy + Tech; -1%, -$100
    session.add(Holding(bot_id=d.id, symbol="XOM", shares=10, cost_basis=1_000.0, last_price=90.0))
    session.add_all([WatchItem(bot_id=d.id, symbol=s) for s in ("XOM", "CVX", "AAPL")])
    e = make_bot(session, symbol="AAPL", broker="alpaca-live", rating=2, setup=setup("T1", 5.0))  # real money; 0%
    f = make_bot(session, symbol="MSFT", status="archived")
    g = make_bot(session, symbol="KO", status="paused")  # Defensive; 0%
    session.commit()
    return {k: v.id for k, v in zip("abcdefg", (a, b, c, d, e, f, g))}


def table(client, **params) -> dict:
    r = client.get("/bots/table", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def ids(client, **params) -> list[int]:
    return [b["id"] for b in table(client, **params)["items"]]


def test_the_table_is_sorted_by_any_column_on_the_server(client, bots):
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    assert ids(client) == [g, e, d, c, b, a]  # newest first; archived ones only when asked for
    assert ids(client, sort="ret", order="desc") == [b, g, e, a, d, c]  # ties keep the newest-first order
    assert ids(client, sort="ret", order="asc") == [c, d, g, e, a, b]
    assert ids(client, sort="pos", order="desc") == [b, g, e, c, a, d]
    assert ids(client, sort="rating", order="desc") == [b, e, a, g, d, c]
    assert ids(client, sort="id", order="asc") == [a, b, c, d, e, g]
    assert ids(client, sort="score", order="desc") == [e, a, c, g, d, b]  # no tested setup: last either way
    assert ids(client, sort="score", order="asc") == [c, e, a, g, d, b]
    assert ids(client, sort="all", order="desc") == [e, a, g, d, c, b]  # c's setup has no All
    assert ids(client, sort="all", order="asc") == [e, a, g, d, c, b]

    # The page's numbers are the bots' own (the ones the sort used)
    page = table(client, sort="ret", order="desc")["items"]
    assert [x["return_pct"] for x in page] == [2.0, 0.0, 0.0, 0.0, -1.0, -5.0]
    dip = next(x for x in page if x["id"] == d)
    assert (dip["equity"], dip["unrealized_pnl"], [w["symbol"] for w in dip["watchlist"]]) == (9_900.0, -100.0, ["AAPL", "CVX", "XOM"])
    assert table(client, sort="all")["items"][0]["setup"]["all"] == pytest.approx(18.8)
    assert client.get("/bots/table", params={"sort": "name"}).status_code == 422


def test_sorted_by_how_far_the_return_beats_buy_and_hold(client, bots, session):
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    # b made the most (+2%) but XOM rose 20% (18 points behind holding it); w made +5% in cash while T fell 10% (15
    # ahead); the other bots' symbols didn't move. n has no buy & hold yet: last either way.
    w = make_bot(session, symbol="T", cash=10_500.0, last_price=90.0).id
    n = make_bot(session, symbol="NEW", benchmark_price=None).id
    assert ids(client, sort="ret", order="desc")[:2] == [w, b]
    assert ids(client, sort="beat", order="desc") == [w, g, e, a, d, c, b, n]  # ties keep the newest-first order
    assert ids(client, sort="beat", order="asc") == [b, c, d, g, e, a, w, n]

    # The page's two numbers give what it was sorted by
    page = table(client, sort="beat", order="desc")["items"]
    assert [round(x["return_pct"] - x["buy_hold_return_pct"], 2) for x in page[:-1]] == [15.0, 0, 0, 0, -1.0, -5.0, -18.0]
    assert page[-1]["buy_hold_return_pct"] is None


def test_sorted_by_the_last_week_and_month(client, bots, session):
    """1W and 1M: how each bot did since the close a week (a month) ago, a bot younger than that since its start. b
    started 40 days ago and was worth $10,500 ten days ago, $10,200 now: down 2.86% in the week, up 2% in the month (from
    its start: it has no point from before then). The others started today: their week and month are their return."""
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    today = ny_date(utcnow())
    bot = session.get(Bot, b)
    bot.created_at = utcnow() - timedelta(days=40)
    ten = today - timedelta(days=10)
    session.add(EquitySnapshot(bot_id=b, day=ten, equity=10_500.0, cash=9_000.0, shares=10, price=150.0, benchmark=11_000.0,
                               updated_at=datetime(ten.year, ten.month, ten.day, 20, tzinfo=timezone.utc)))
    session.commit()

    assert ids(client, sort="week", order="desc") == [g, e, a, d, b, c]  # ties keep the newest-first order
    assert ids(client, sort="week", order="asc") == [c, b, d, g, e, a]
    assert ids(client, sort="month", order="desc") == [b, g, e, a, d, c]

    page = {x["id"]: x for x in table(client, sort="week")["items"]}
    assert page[b]["week"] == dict(pct=-2.86, gain=-300.0, buy_hold_pct=9.09, since=ten.isoformat(), from_start=False)
    assert page[b]["month"] == dict(pct=2.0, gain=200.0, buy_hold_pct=20.0, since=ny_date(bot.created_at).isoformat(),
                                    from_start=True)
    assert page[c]["week"] == page[c]["month"] == dict(pct=-5.0, gain=-500.0, buy_hold_pct=0.0, since=today.isoformat(),
                                                        from_start=True)


def sells(session, bot_id: int, *pnls: float | None, side: str = "SELL") -> None:
    """Orders with these profits or losses (None: a sell not filled yet, nothing booked)."""
    session.add_all([Order(bot_id=bot_id, side=side, symbol="AAPL", qty=1, reason="signal", status="filled", pnl=p,
                           client_order_id=f"w-{bot_id}-{side}-{i}") for i, p in enumerate(pnls)])
    session.commit()


def test_sorted_by_win_rate(client, bots, session):
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    sells(session, a, 5.0, -2.0, 1.0)  # 2 of 3
    sells(session, b, 3.0)  # 1 of 1
    sells(session, c, -1.0, -1.0)  # 0 of 2: a real 0%, not "no trades"
    sells(session, d, 4.0, 0.0)  # 1 of 2: breaking even isn't a win
    sells(session, e, 4.0, None)  # 1 of 1: the unfilled sell doesn't count
    sells(session, g, 9.0, 9.0, side="BUY")  # no sell yet, whatever its buys say
    assert ids(client, sort="win", order="desc") == [e, b, a, d, c, g]  # ties keep the newest-first order
    assert ids(client, sort="win", order="asc") == [c, d, a, e, b, g]  # none closed: last either way

    # The page's numbers are what it was sorted by, and the bot's own page and GET /bots say the same
    page = table(client, sort="win", order="desc")["items"]
    assert [(x["win_rate_pct"], x["closed_trades"]) for x in page] == [
        (100.0, 1), (100.0, 1), (66.7, 3), (50.0, 2), (0.0, 2), (None, 0)]
    one = client.get(f"/bots/{a}").json()
    assert (one["win_rate_pct"], one["closed_trades"]) == (66.7, 3)
    assert {x["id"]: (x["win_rate_pct"], x["closed_trades"]) for x in client.get("/bots").json()} == {
        x["id"]: (x["win_rate_pct"], x["closed_trades"]) for x in page}


def test_equal_win_rates_put_the_most_trades_first(client, bots, session):
    """Whichever way the column is sorted, and by the percent the table shows: 9 of 13 (69.2%) and 11 of 16 (68.8%) both
    show 69%, 5 of 8 (62.5%) and 17 of 27 (63.0%) both show 63%."""
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    sells(session, a, 1.0)
    sells(session, b, 1.0, 1.0, 1.0)
    sells(session, c, 1.0, 1.0)
    sells(session, d, -1.0)
    sells(session, e, -1.0, -1.0, -1.0)
    newer = make_bot(session, symbol="F").id  # as many trades as a: the newest first, like every other tie
    sells(session, newer, 1.0)
    fewer, more = make_bot(session, symbol="T").id, make_bot(session, symbol="KO").id
    sells(session, fewer, *[1.0] * 9, *[-1.0] * 4)
    sells(session, more, *[1.0] * 11, *[-1.0] * 5)
    half, most = make_bot(session, symbol="PG").id, make_bot(session, symbol="PEP").id
    sells(session, half, *[1.0] * 5, *[-1.0] * 3)
    sells(session, most, *[1.0] * 17, *[-1.0] * 10)

    assert ids(client, sort="win", order="desc") == [b, c, newer, a, more, fewer, most, half, e, d, g]
    assert ids(client, sort="win", order="asc") == [e, d, most, half, more, fewer, b, c, newer, a, g]  # none closed: last

    page = table(client, sort="win", order="desc")["items"]
    assert [(x["win_rate_pct"], x["closed_trades"]) for x in page] == [
        (100.0, 3), (100.0, 2), (100.0, 1), (100.0, 1), (68.8, 16), (69.2, 13), (63.0, 27), (62.5, 8), (0.0, 3), (0.0, 1), (None, 0)]
    assert ids(client, sort="rating", order="desc") == [b, e, a, most, half, more, fewer, newer, g, d, c]  # other columns' ties: the newest first


def test_the_win_rate_counts_every_trade_not_a_page_of_orders(client, session, bots):
    """GET /bots/{id}/orders gives the newest 200, which once decided the bot page's number: here those all won."""
    a = bots["a"]
    sells(session, a, *[-1.0] * 100, *[1.0] * 200)
    assert len(client.get(f"/bots/{a}/orders").json()) == 200
    one = client.get(f"/bots/{a}").json()
    assert (one["win_rate_pct"], one["closed_trades"]) == (66.7, 300)


def test_pages_and_a_page_past_the_end(client, bots):
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    assert ids(client, limit=2) == [g, e]
    assert ids(client, limit=2, offset=2) == [d, c]
    t = table(client, limit=2, offset=10)  # fewer bots than that: the last page
    assert ([x["id"] for x in t["items"]], t["offset"], t["total"]) == ([b, a], 4, 6)
    assert table(client, broker="nope", offset=50)["offset"] == 0
    assert client.get("/bots/table", params={"limit": 0}).status_code == 422


def test_a_broker_and_sectors_narrow_it_and_the_totals_are_the_brokers(client, bots):
    a, b, c, d, e, f, g = (bots[k] for k in "abcdefg")
    t = table(client)
    assert (t["broker"], t["total"], t["brokers"]) == ("all", 6, {"paper": 3, "alpaca-paper": 2, "alpaca-live": 1})
    assert t["totals"] == {"capital": 60_000.0, "added": 0.0, "withdrawn": 0.0, "equity": 59_600.0, "pnl": -400.0,
                           "active": 5, "count": 6, "archived": 1, "archived_pnl": 0.0}
    assert t["sectors"] == {"Tech": 3, "Energy": 2, "Chips": 1, "Defensive": 1}  # the most common first
    assert (t["active"], t["active_live"]) == (5, 1)  # for Halt all: every account
    assert [x["id"] for x in t["brief"]] == [g, e, d, c, b, a] and t["brief"][2]["strategy"] == DIP

    paper = table(client, broker="alpaca-paper")
    assert ([x["id"] for x in paper["items"]], paper["broker"], paper["total"]) == ([d, c], "alpaca-paper", 2)
    assert paper["totals"] == {"capital": 20_000.0, "added": 0.0, "withdrawn": 0.0, "equity": 19_400.0, "pnl": -600.0,
                               "active": 2, "count": 2, "archived": 0, "archived_pnl": 0.0}  # f is on the simulator
    assert paper["sectors"] == {"Chips": 1, "Energy": 1, "Tech": 1}  # that broker's bots only
    assert (paper["active"], paper["brokers"]["paper"]) == (5, 3)  # still every account's
    assert table(client, broker="nope")["broker"] == "all"  # a broker with no bots: all of them

    assert ids(client, sector="Energy") == [d, b]
    assert ids(client, sector=["Energy", "Chips"]) == [d, c, b]  # any of them
    assert ids(client, sector="Energy", sort="ret", order="desc") == [b, d]
    assert table(client, sector="Energy")["totals"]["count"] == 6  # the cards don't follow the table's filter

    archived = table(client, include_archived=True)
    assert (archived["total"], archived["brokers"]["paper"]) == (7, 4)
    assert [x["id"] for x in archived["items"]] == [g, f, e, d, c, b, a]
    assert archived["totals"] == t["totals"]  # an archived bot is in the list, not in the totals (counted apart)


def test_the_bot_filter_shows_dip_buyers_rotations_or_single_symbol_bots(client, bots, session):
    a, b, c, d, e, g = (bots[k] for k in "abcdeg")
    r = make_bot(session, symbol="ROT", strategy=ROTATION, broker="alpaca-paper", universe=["SPY", "TLT"], top_n=1).id
    t = table(client)
    assert t["kinds"] == {"symbol": 5, "dip": 1, "rotation": 1} and list(t["kinds"])[0] == "symbol"  # the most common first
    assert ids(client, kind="dip") == [d]
    assert ids(client, kind="rotation") == [r]
    assert ids(client, kind=["dip", "rotation"]) == [r, d]  # any of them
    assert ids(client, kind="symbol") == [g, e, c, b, a]
    assert ids(client, kind="symbol", sector="Energy") == [b]  # and the sector filter too
    assert ids(client, kind="rotation", sort="id", order="asc", limit=1) == [r]
    assert table(client, kind="rotation")["totals"]["count"] == 7  # the cards don't follow the table's filter
    assert table(client, kind="rotation")["total"] == 1
    assert table(client, broker="alpaca-paper")["kinds"] == {"rotation": 1, "dip": 1, "symbol": 1}  # that broker's bots
    assert client.get("/bots/table", params={"kind": "stock"}).status_code == 422


def test_the_search_finds_bots_by_name_number_setup_or_symbol(client, bots, session):
    """The search box above the table: every word typed, in any order and any case, in the bot's name, its tested
    setup's code or watchlist, or a symbol it trades, watches or holds; "#7" is bot 7 only. Like the kind and sector
    filters it narrows the table and its count, not the cards."""
    a, b, c, d, e, f, g = (bots[k] for k in "abcdefg")
    dip_rules = dict(strategy=DIP, symbol="DIP", drop_pct=0.03, lookback=5, lookback_unit="days", interval="1d", max_positions=2)
    gas = make_bot(session, name="s3 Pick 2 · N0901 Gas · 3% in 5d · back · stop 12%", universe=["EQT", "AR"],
                   setup=setup("N0901", 4.0) | {"watchlist": "Gas"}, **dip_rules).id
    session.add_all([WatchItem(bot_id=gas, symbol=s) for s in ("EQT", "AR", "RRC")])  # RRC: added after the start
    session.commit()
    cons = make_bot(session, name="Consumer dips", universe=["PG"], setup=setup("D2771", 2.0) | {"watchlist": "Staples"}, **dip_rules).id
    rot = make_bot(session, name="bonds", symbol="ROT", strategy=ROTATION, universe=["SPY", "TLT"], top_n=1).id

    assert ids(client, q="N0901") == [gas]  # the setup's code, in its name
    assert ids(client, q="gas n0901") == ids(client, q="  STOP 12%  ") == [gas]  # any order, any case, every word
    assert ids(client, q="d2771") == ids(client, q="staples") == [cons]  # the setup's code and watchlist, not in its name
    assert ids(client, q="rrc") == [gas]  # a symbol on its watchlist
    assert ids(client, q="tlt") == [rot]  # a rotation's universe
    assert ids(client, q="xom") == [d, b]  # d watches and holds it, b trades it; newest first as always
    assert ids(client, q="aapl") == [e, d, a]
    assert ids(client, q="aapl", sort="id", order="asc") == [a, d, e]  # and sorted like the rest
    assert ids(client, q="gas xom") == []  # every word, not any
    assert len(ids(client, q="")) == len(ids(client, q="   ")) == 9

    # "#" and a number: that bot only, not the ones whose number starts with it
    assert str(rot).startswith(str(a)) and rot != a
    assert ids(client, q=f"#{a}") == [a]
    assert ids(client, q=f"#{rot}") == [rot]

    # With the other filters, the broker and the archived bots
    assert ids(client, q="xom", kind="symbol") == [b]
    assert ids(client, q="aapl", broker="alpaca-live") == [e]
    assert ids(client, q="msft") == []
    assert ids(client, q="msft", include_archived=True) == [f]

    # The table's count and pages follow it; the cards and the filters' choices are still the broker's
    t = table(client, q="aapl", limit=2)
    assert ([x["id"] for x in t["items"]], t["total"]) == ([e, d], 3)
    assert (t["totals"]["count"], t["kinds"]) == (9, {"symbol": 5, "dip": 3, "rotation": 1})
    assert table(client, q="aapl", limit=2, offset=50)["offset"] == 2  # past the end: the last page
    assert client.get("/bots/table", params={"q": "x" * 201}).status_code == 422


def test_archived_bots_keep_what_they_made_or_lost_in_the_cards_and_a_history(client, session):
    """Archiving hands a bot's cash back to the account, so the running bots' totals drop its loss: the cards count
    the shown broker's archived bots apart, and GET /bots/archived lists them, the earliest archived first, with a
    running total."""
    early, late = datetime(2026, 10, 16, 20, tzinfo=timezone.utc), datetime(2026, 10, 20, 20, tzinfo=timezone.utc)
    old = make_bot(session, name="script", broker="alpaca-live", status="archived", allocated_cash=100.0, cash=100.0,
                   created_at=datetime(2026, 10, 10, tzinfo=timezone.utc))  # no "archived" event: by when it was made
    lost = make_bot(session, name="defensive", broker="alpaca-live", status="archived", allocated_cash=400.0, cash=357.08)
    # Money added and taken out: put in 120 + 30, came out 135 left + 10 taken out earlier
    topped = make_bot(session, name="grid", broker="alpaca-live", status="archived", allocated_cash=120.0,
                      added_cash=30.0, withdrawn_cash=10.0, cash=135.0)
    paper = make_bot(session, name="paper", broker="alpaca-paper", status="archived", allocated_cash=400.0, cash=420.0)
    running = make_bot(session, name="running", broker="alpaca-live", allocated_cash=200.0, cash=190.0)
    session.add_all([Event(bot_id=topped.id, created_at=early, kind="archived", message="Archived by user"),
                     # Alpaca's fee of its last day, booked after the archive (fees.py): not when it was archived
                     Event(bot_id=topped.id, created_at=late + timedelta(days=1), kind="fee", message="REG fee $0.01"),
                     Event(bot_id=lost.id, created_at=late, kind="archived", message="Archived by user")])
    session.commit()
    # Archived on the dashboard now: the last one
    news = make_bot(session, name="news", broker="alpaca-live", status="paused", allocated_cash=126.0, cash=117.21).id
    assert client.post(f"/bots/{news}/archive").status_code == 200

    live = table(client, broker="alpaca-live")["totals"]
    assert (live["capital"], live["pnl"], live["count"]) == (200.0, -10.0, 1)  # the running bot only
    assert (live["archived"], live["archived_pnl"]) == (4, -56.71)  # 0 - 5 - 42.92 - 8.79
    assert table(client, broker="alpaca-live", include_archived=True)["totals"] == live
    assert {k: table(client)["totals"][k] for k in ("archived", "archived_pnl")} == {"archived": 5, "archived_pnl": -36.71}

    r = client.get("/bots/archived", params={"broker": "alpaca-live"})
    assert r.status_code == 200, r.text
    h = r.json()
    assert [(x["id"], x["put_in"], x["came_out"], x["result"], x["running"]) for x in h["items"]] == [
        (old.id, 100.0, 100.0, 0.0, 0.0), (topped.id, 150.0, 145.0, -5.0, -5.0),
        (lost.id, 400.0, 357.08, -42.92, -47.92), (news, 126.0, 117.21, -8.79, -56.71)]
    assert h["result"] == -56.71
    assert h["items"][0]["archived_at"] is None and h["items"][2]["archived_at"].startswith("2026-10-20T20:00")
    assert running.id not in [x["id"] for x in h["items"]]
    assert [x["id"] for x in client.get("/bots/archived", params={"broker": "alpaca-paper"}).json()["items"]] == [paper.id]
    everything = client.get("/bots/archived").json()
    assert (len(everything["items"]), everything["result"]) == (5, -36.71)
    assert client.get("/bots/archived", params={"broker": "paper"}).json() == {"items": [], "result": 0.0}
