"""Built-in paper broker: real live prices, simulated fills. No account or API key needed.

Fills use the same cost model as the backtest engine (slippage against you + a percentage fee), so
paper results are directly comparable to the backtest that justified the strategy.
"""

from collections.abc import Callable

import yfinance as yf

from ..market import to_utc
from .base import Broker, BrokerError, BrokerOrder, Quote


def yahoo_quote(symbol: str) -> Quote:
    """Last 1-minute bar from Yahoo Finance (free; can lag a little and has no uptime guarantee).

    Today's bars first. In the first seconds after the open Yahoo has none yet (and now and then it answers with
    nothing mid-session), so then the last bar of the past few days: its time shows how old it is, and a trade still
    refuses it as stale. Only when both come back empty is the symbol unknown or the feed down."""
    try:
        # Yahoo writes share classes with a dash (BRK-B); Alpaca and the bots with a dot (BRK.B)
        ticker = yf.Ticker(symbol.replace(".", "-"))
        for period in ("1d", "5d"):
            df = ticker.history(period=period, interval="1m", auto_adjust=True)
            last = df["Close"].dropna() if df is not None and not df.empty else None
            if last is not None and not last.empty:
                return Quote(price=float(last.iloc[-1]), at=to_utc(last.index[-1]))
    except Exception as e:  # yfinance raises many different things on network trouble
        raise BrokerError(f"quote failed for {symbol}: {e}") from e
    raise BrokerError(f"no price data for {symbol} (unknown symbol or data feed down)")


class PaperBroker(Broker):
    name = "paper"
    live = False

    def __init__(self, slippage_pct: float = 0.0005, fee_pct: float = 0.0,
                 price_source: Callable[[str], Quote] = yahoo_quote):
        self.slippage_pct = slippage_pct
        self.fee_pct = fee_pct
        self.price_source = price_source  # swappable so tests don't hit the network
        self._orders: dict[str, BrokerOrder] = {}  # in-memory only; paper orders fill instantly anyway

    def quote(self, symbol: str) -> Quote:
        return self.price_source(symbol)

    def submit(self, symbol: str, side: str, qty: float, client_order_id: str, notional: float | None = None,
               limit_price: float | None = None) -> BrokerOrder:
        # No limit orders here (supports_extended_hours is False): trader._submit never sends one
        # Fills at the price the bot sized the order with (its own slippage): no dollar amounts needed (supports_notional)
        q = self.quote(symbol)
        # Slippage always hurts: buys fill a touch above the price, sells a touch below (same as the backtest)
        fill = q.price * (1 + self.slippage_pct) if side == "BUY" else q.price * (1 - self.slippage_pct)
        fee = qty * fill * self.fee_pct
        order = BrokerOrder(status="filled", filled_qty=qty, avg_price=round(fill, 4), fee=round(fee, 2),
                            broker_order_id=f"paper-{client_order_id}")
        self._orders[client_order_id] = order
        return order

    def lookup(self, client_order_id: str, cached: bool = False) -> BrokerOrder | None:
        # Paper orders fill inside submit(), so an order left "new" in the DB never reached us
        return self._orders.get(client_order_id)

