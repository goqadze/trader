// Types mirroring trading-service's API (trading-service/app/schemas.py).

import type { DipInterval, DropMode, PriceTier, WatchItem } from "../dip/types";
import type { StrategyId } from "../strategies";

/** When a bot checks on a decision day: 30 min before the close, 30 min after the open, or both. */
export type DecideAt = "close" | "open" | "both";
export type BotStatus = "active" | "paused" | "archived";

/** The tunable knobs; same names as the backtest RunConfig so a tested setup deploys 1:1. */
export interface StrategyParams {
  strategy: StrategyId;
  min_confidence: number;
  rebalance_days: number;
  decide_at: DecideAt; // when a decision day decides; backtests can replay all three
  position_pct: number;
  stop_pct: number;
  target_pct: number;
  fee_pct: number;
  slippage_pct: number;
  max_drawdown_pct: number;
}

export interface BotCreate extends StrategyParams {
  name?: string;
  symbol: string;
  broker: string;
  allocated_cash: number;
  confirm_live?: boolean;
}

export type BotUpdate = Partial<StrategyParams> & { name?: string };

/** A momentum rotation bot's strategy: one bot holding the strongest few of a universe (trading-service rotation.py). */
export const ROTATION = "momentum_rotation" as const;
/** A dip buyer's strategy: one bot watching a list of symbols, buying falls and selling them back up (trading-service dip.py). */
export const DIP = "dip_buyer" as const;

/** A rotation bot: the backtest's rotation settings (same names) plus the bot's broker and capital. */
export interface RotationBotCreate {
  name?: string;
  broker: string;
  confirm_live?: boolean; // a real-money broker: you said yes to real orders
  allocated_cash: number;
  universe: string[];
  top_n: number;
  lookback_months: number;
  skip_months: number;
  abs_filter: boolean;
  fractional: boolean; // fractions of a share where the broker can split the symbol
  fee_pct: number;
  slippage_pct: number;
  max_drawdown_pct: number;
  setup_test_id?: number; // started from this Test results test: the bot keeps a copy of it
  setup_preset_id?: number; // or from a saved setup that keeps one (SavedSetup.setup)
  setup_bot_id?: number; // or another bot's copy (a paper bot's setup started live)
}

/** A rotation bot changes only these: its universe and rules are fixed for its life. */
export type RotationBotUpdate = Partial<Pick<RotationBotCreate, "name" | "fee_pct" | "slippage_pct" | "max_drawdown_pct" | "fractional">>;

/** One symbol a rotation or dip bot holds. */
export interface Holding {
  symbol: string;
  shares: number;
  cost_basis: number;
  last_price: number | null;
  last_price_at: string | null;
  value: number;
  weight_pct: number; // of the bot's equity
  unrealized_pnl: number;
  opened_at: string | null;
  // Dip bots only: the exit levels, set from the buy's fill
  entry_price: number | null;
  reference_price: number | null; // the price the fall started from
  target_price: number | null;
  stop_price: number | null;
  on_watchlist: boolean; // false: removed from the watchlist, held until it exits
}

/** The tested setup a bot was started from (Test results' "Start a bot"), copied when the bot was made: it stays when
 *  the study is replaced (trading-service schemas.BotSetup). */
export interface BotSetup {
  test_id: number;
  code: string;
  name: string;
  study_id: number;
  study: string;
  strategy: "dip" | "rotation";
  watchlist: string;
  score: number | null; // the weaker of its practice and exam returns
  all: number | null; // its full windows back to back, the grid's All (null where the grid has no All column)
  all_buy_hold?: number | null; // buy & hold's All: holding the watchlist over the same windows back to back
  pick: number | null; // the study's pick number (1 = its best)
  note: string;
  extra: string | null; // a filter tested on top of the rules, which the bot doesn't have
  periods: Record<string, [string, string]>; // the study's windows, in the grid's order
  results: Record<string, SetupNumbers>; // window -> how it did
  config: Record<string, unknown>; // the tested rules (a DipPresetConfig or RotationPresetConfig)
  started_at: string; // when the bot was made from it, or switched to it
  switched?: boolean; // a running bot was switched to it (Edit, a saved setup), not made from it
}

/** A window's numbers a bot keeps from its tested setup (main.SETUP_NUMBERS): percents, trades as counts. */
export interface SetupNumbers {
  total_return_pct?: number | null;
  buy_hold_return_pct?: number | null;
  max_drawdown_pct?: number | null;
  buy_hold_max_drawdown_pct?: number | null;
  num_trades?: number | null;
  win_rate_pct?: number | null;
  stop_exits?: number | null;
}

export interface Bot extends Omit<StrategyParams, "strategy"> {
  strategy: StrategyId | typeof ROTATION | typeof DIP;
  id: number;
  name: string;
  symbol: string;
  broker: string;
  live: boolean;
  status: BotStatus;
  sectors: string[]; // sector badges, biggest first (trading-service sectors.py)
  sectors_auto: boolean; // worked out from its symbols; false = set by hand
  sectors_from_symbols: string[]; // what its symbols say, even when set by hand
  rating: number; // the owner's stars, 0 (not rated) to 5 (trading/rating.tsx)
  setup?: BotSetup | null; // the tested setup it was started from (Test results); null = not from a test
  setup_live?: number[]; // the other live (real-money) bots started from that setup, archived ones left out
  allocated_cash: number; // the starting capital
  added_cash: number | null; // money added since (Add money); null = none
  withdrawn_cash?: number | null; // money taken out since (Take money out); null = none
  withdrawing?: number | null; // a withdrawal whose sales are still working at the broker
  capital: number; // what was put in: allocated_cash + added_cash (money taken out doesn't lower it)
  cash: number;
  shares: number;
  entry_price: number | null;
  cost_basis: number;
  stop_price: number | null;
  target_price: number | null;
  realized_pnl: number;
  peak_equity: number;
  benchmark_price: number | null;
  last_price: number | null;
  last_price_at: string | null;
  last_decision_date: string | null;
  last_decision_at: string | null;
  created_at: string;
  next_decision_at: string | null; // null = paused/archived: no scheduled decisions
  equity: number;
  return_pct: number; // (equity + withdrawn_cash) / capital - 1, in %: taking money out doesn't move it
  unrealized_pnl: number;
  buy_hold_return_pct: number | null;
  closed_trades: number; // sells that booked a profit or loss (a rotation bot's trims and a withdrawal's sales count too)
  win_rate_pct: number | null; // the % of those that made money (null = none closed yet)
  pending_order: boolean; // a market order is still working at the broker
  stop_at_broker: boolean; // the stop-loss rests at the broker as a real order (Alpaca), so it works while this app is off
  // How it did over the last week and month (the bot table's 1W and 1M; absent elsewhere)
  week?: BotChange | null;
  month?: BotChange | null;
  // Rotation bots only (null / empty on the others). Their benchmark_price / last_price are what the universe held in
  // equal parts since the start is worth, beginning at allocated_cash.
  universe: string[] | null;
  top_n: number | null;
  lookback_months: number | null;
  skip_months: number | null;
  abs_filter: boolean | null;
  holdings: Holding[];
  rebalancing: boolean; // a rebalance's orders are still going out (sells first, then the buys)
  // Dip buyers only (null / empty on the others). Their `universe` is the starting watchlist: the benchmark holds it.
  interval: DipInterval | null;
  drop_pct: number | null;
  drop_mode: DropMode | null; // null on dip bots from before the option: "percent"
  price_tiers: PriceTier[] | null; // null: the default tiers
  drop_atr: number | null;
  lookback: number | null;
  lookback_unit: "days" | "hours" | null;
  drop_from: "high" | "start" | null;
  target_mode: "reference" | "percent" | null;
  rise_pct: number | null;
  max_positions: number | null;
  max_hold_days: number | null;
  reenable_days?: number | null; // dip bots: a stop's blacklist lasts this many trading days; 0 / null = until you re-enable it
  news: boolean | null;
  trend_filter: boolean | null;
  rebound: boolean | null; // null on dip bots from before the option: they buy at once
  rebound_pct: number | null;
  fractional: boolean | null; // dip and rotation bots; null on bots from before the option: whole shares
  extended_hours?: boolean | null; // dip bots on Alpaca: also trades pre-market, after-hours and overnight (23/5), with limit orders
  top_up?: boolean | null; // dip bots: money was added with "top up"; its next check that can buy tops up the holdings
  watchlist: WatchItem[];
}

/** More money for a running bot (POST /bots/{id}/capital). */
export interface CapitalAdd {
  amount: number;
  top_up?: boolean; // dip bots: bring each holding up to a full slot at the next check that can buy
  confirm_live?: boolean; // required on a real-money bot
}

/** Money out of a running bot (POST /bots/{id}/withdraw): its cash first, then the same share of each holding. */
export interface CapitalWithdraw {
  amount: number;
  confirm_live?: boolean; // required on a real-money bot
}

/** What a withdrawal would do now, at the bot's last prices (GET /bots/{id}/withdraw?amount=): nothing is sent. */
export interface WithdrawalPlan {
  amount: number;
  most: number; // the most it can give now (a bot keeps $100)
  equity: number;
  cash: number;
  from_cash: number; // the part its cash covers
  part: number; // the share of the holdings' worth the sales raise (0-1)
  raises: number; // what the sales would bring in all
  left_in_cash: number; // its cash afterwards: what whole shares raise beyond the amount
  sales: { symbol: string; held: number; qty: number; price: number; raises: number; whole: boolean }[];
  problem: string | null; // why it would be refused now; null = it would go ahead
}

export interface Decision {
  id: number;
  created_at: string;
  session_date: string;
  kind: "scheduled" | "manual" | "preview";
  action: "BUY" | "SELL" | "HOLD" | "ROTATE" | "TRADE"; // ROTATE: a rotation bot changed what it holds; TRADE: a dip check bought and sold
  confidence: number;
  sentiment: string;
  reasoning: string;
  steps: string[];
  price: number | null;
  outcome: string;
}

export interface Order {
  id: number;
  decision_id: number | null;
  created_at: string;
  updated_at: string;
  side: "BUY" | "SELL";
  symbol: string | null; // null on orders from before it was stored: the bot's symbol
  // stop = the stop-loss resting at the broker until the price falls to it; limit = an order outside regular hours,
  // which fills at limit_price or better and is cancelled if still open after 5 minutes
  order_type: "market" | "stop" | "limit";
  stop_price: number | null;
  limit_price?: number | null;
  qty: number; // with notional: only the estimate at the quote (filled_qty is what it bought)
  notional?: number | null; // a fractional BUY sent as dollars: the broker worked out the shares at the fill
  // rotation: in or out; rebalance: a trim or top-up; dip: a dip bot's buy; time: held its max days
  reason: "signal" | "stop-loss" | "target" | "manual" | "rotation" | "rebalance" | "dip" | "time";
  status: "new" | "submitted" | "filled" | "partially_filled" | "canceled" | "rejected" | "failed";
  client_order_id: string;
  broker_order_id: string | null;
  filled_qty: number;
  avg_price: number | null;
  fee: number;
  pnl: number | null;
  error: string | null;
}

export interface Snapshot {
  day: string;
  equity: number;
  cash: number;
  shares: number;
  price: number;
  benchmark?: number | null; // buy & hold's value that day, money added and taken out included
  // Money added and taken out moves the equity without being a gain (trading-service performance.points): what was
  // put in and not taken out by the time that day's equity was measured, and the gain over it
  put_in?: number | null;
  gain?: number | null;
  benchmark_gain?: number | null;
}

/** One fall from a high and the climb back, in % so money moved on the way isn't a gain or a loss (performance.drawdowns). */
export interface Drawdown {
  peak_day: string; // the high it fell from (the bot's start when it fell from the first day on)
  bottom_day: string;
  recovered_day: string | null; // null: still below that high
  depth_pct: number; // negative
  loss: number; // dollars lost from the high to the bottom, negative
  days: number; // calendar days from the high to the recovery, or to the last day while still below
}

export interface Drawdowns {
  worst: Drawdown[]; // the deepest first, up to 5
  now_pct: number; // how far below its high it is now (0 = at a high)
  buy_hold_max_pct: number | null;
}

/** The bot table's sortable columns (trading-service schemas.BotSort). */
export type BotSort = "id" | "rating" | "score" | "all" | "ret" | "beat" | "week" | "month" | "pos" | "win";

/** How a bot did over a recent window, from a day's close to now (trading-service schemas.ChangeOut): its return line's
 * change, so money added or taken out on the way isn't a gain or a loss. */
export interface BotChange {
  pct: number;
  gain: number; // in dollars
  buy_hold_pct: number | null; // buy & hold over the same days (null: no buy & hold price)
  since: string; // the close it is measured from (YYYY-MM-DD): the last trading day on or before a week (a month) ago
  from_start: boolean; // measured from its start (`since` = the day it started): the bot is younger than the window
}
// The Bot column's filter (schemas.BotKind): a dip buyer, a momentum rotation, a single-symbol bot
export type BotKind = "dip" | "rotation" | "symbol";

export interface BotTableQuery {
  broker: string; // "all" or a broker's name
  archived: boolean;
  kinds: BotKind[]; // any of these kinds ([] = every bot)
  sectors: string[]; // any of these badges ([] = every bot)
  q: string; // the search box: every word in the bot's name, #id, tested setup or symbols ("" = every bot)
  sort: BotSort | null; // null = newest first
  order: "asc" | "desc";
  offset: number;
  limit: number;
}

/** One archived bot in the history of the archived bots (trading-service schemas.ArchivedBot). */
export interface ArchivedBot {
  id: number;
  name: string;
  broker: string;
  strategy: Bot["strategy"];
  symbol: string;
  created_at: string;
  archived_at: string | null; // null: no "archived" event (archived by a script)
  put_in: number; // the starting capital plus money added
  came_out: number; // its cash at the end plus money taken out while it ran
  result: number; // came_out - put_in
  running: number; // the results of it and every bot archived before it, added up
}

/** The shown broker's archived bots, the earliest archived first (GET /bots/archived). */
export interface ArchivedBots {
  items: ArchivedBot[];
  result: number;
}

/** One page of the overview's bot table and what the page shows of all the bots (trading-service schemas.BotTableOut). */
export interface BotTable {
  items: Bot[];
  total: number; // the bots the broker, kind and sector filters leave
  offset: number; // where this page starts (moved back when the filters left fewer bots)
  broker: string; // the broker shown: "all", or the one asked for when it has bots
  brokers: Record<string, number>; // bots per broker
  sectors: Record<string, number>; // the shown broker's sector badges -> bots, the most common first
  kinds: Partial<Record<BotKind, number>>; // the shown broker's bots per kind, the most common first
  totals: {
    capital: number; added: number; withdrawn: number; equity: number; pnl: number; active: number; count: number;
    archived: number; archived_pnl: number; // the shown broker's archived bots, left out of the numbers above, and what they made or lost
  };
  active: number; // active bots on every account (Halt all)
  active_live: number;
  brief: Pick<Bot, "id" | "strategy" | "symbol">[]; // every bot listed, for the activity feed
}

export interface TradingEvent {
  id: number;
  bot_id: number | null;
  created_at: string;
  level: "info" | "warning" | "error";
  kind: string;
  message: string;
}

export interface BrokerInfo {
  name: string;
  label: string;
  live: boolean;
  available: boolean;
  reason: string;
  extended_hours?: boolean; // its dip bots may trade outside regular hours (Alpaca paper and live)
}

export interface TradingStatus {
  now: string;
  market_open: boolean;
  // The part of the trading week: regular, pre (04:00-09:30), after (16:00-20:00), overnight (20:00-04:00 New York);
  // null while nothing trades. Outside regular hours only dip bots trading 23/5 trade.
  hours?: "regular" | "pre" | "after" | "overnight" | null;
  session_open: string | null;
  session_close: string | null;
  next_decision_at: string;
  decision_minutes_before_close: number;
  decision_minutes_after_open: number;
  risk_check_minutes: number;
  scheduler_enabled: boolean;
  scheduler_running: boolean;
  scheduler_last_tick: string | null;
  scheduler_live_tick: string | null;
  scheduler_state: "ok" | "slow" | "stuck";
  scheduler_note: string;
  live_trading_allowed: boolean;
  brokers: BrokerInfo[];
}

/** One real broker account and how much of its own money no bot holds (trading-service GET /accounts, AccountOut). */
export interface AccountInfo {
  broker: string;
  label: string;
  live: boolean;
  cash: number | null; // the account's cash, today's unsettled trades included; null = couldn't be read
  buying_power: number | null; // Alpaca's buying power and non-margin buying power, as it gives them
  non_marginable_buying_power: number | null;
  spendable: number | null; // what the bots may spend now: the smallest of cash and those two (never margin)
  bots_cash: number; // the cash of its bots that aren't archived
  bots: number;
  free: number | null; // cash - bots_cash
  open_buys: number; // buy orders sent but not filled yet (they hold back buying power, not cash)
  error: string;
  checked_at: string | null;
}

/** The real account's own money, written down by hand (POST /accounts/{broker}/money, MoneyIn). */
export interface MoneyIn {
  kind: "start" | "deposit" | "withdrawal";
  amount: number;
  day?: string; // YYYY-MM-DD; none: the first bot's day for the start, today otherwise
  note?: string;
}

/** One line of a real account's money history: how much its free cash moved (LedgerMove). */
export interface LedgerMove {
  id: number | null; // written down by hand, so it can be deleted
  at: string;
  kind: MoneyIn["kind"] | "new_bot" | "add" | "take_out" | "archived" | "fee";
  bot_id: number | null;
  bot_name: string | null;
  amount: number; // into free cash; negative: out of it
  free_after: number; // free cash by the records after this line
  note: string;
}

/** A real account's money from its start (trading-service GET /accounts/{broker}/ledger, ledger.py). */
export interface Ledger {
  broker: string;
  label: string;
  start: number | null; // null: not written down yet
  deposits: number;
  withdrawals: number;
  capital: number; // start + deposits - withdrawals
  added: number; // moves inside the account: Add money and money taken out of its bots
  taken_out: number;
  running_result: number;
  archived_result: number;
  fees: number; // Alpaca's fees in all (those booked to a bot are already in its result)
  fees_no_bot: number;
  result: number;
  result_pct: number | null;
  expected: number | null; // capital + result
  bots_equity: number;
  free_cash: number | null; // null: the account couldn't be read (error says why)
  equity: number | null; // bots_equity + free_cash
  difference: number | null; // equity - expected
  error: string;
  checked_at: string | null;
  first_bot_day: string | null;
  moves: LedgerMove[]; // the earliest first
}

/** One line of a bot's money history: money going into the bot or out of it (BotMove). */
export interface BotMove {
  at: string;
  kind: "start" | "add" | "take_out" | "archived";
  amount: number; // into the bot; negative: out of it
  net_after: number; // put in less taken out, after this line
  note: string;
}

/** A bot's money from its start (trading-service GET /bots/{id}/ledger, ledger.of_bot). */
export interface BotLedger {
  bot_id: number;
  start: number;
  added: number;
  taken_out: number;
  net: number; // start + added - taken_out
  equity: number; // an archived bot's: the cash that went back to the account
  result: number; // equity - net
  fees: number; // Alpaca's fees booked to it, already in the result
  archived: boolean;
  moves: BotMove[]; // the earliest first
}

// --- Email alerts (trading-service notify.py, /email-alerts) ---

export type NotifyCategory = "trades" | "risk" | "problems" | "signals" | "report";

export interface EmailAlertsSave {
  enabled: boolean;
  recipients: string[];
  categories: NotifyCategory[];
  live_only: NotifyCategory[]; // of those, wanted from real-money (LIVE) bots only
}

export interface EmailAlerts extends EmailAlertsSave {
  smtp_configured: boolean; // SMTP_HOST set in trading-service/.env: without it nothing is sent
  smtp_server: string; // "smtp.gmail.com:587 (starttls)"
  sender: string;
  dashboard_url: string; // where the emails' links point
  available: { key: NotifyCategory; label: string; description: string }[];
}

/** One email alert: queued with its event, then sent by a background loop (several at once go out as one email). */
export interface EmailAlert {
  id: number;
  created_at: string;
  bot_id: number | null;
  category: NotifyCategory | "test";
  kind: string;
  subject: string;
  body: string;
  status: "pending" | "sent" | "failed" | "skipped";
  attempts: number;
  next_attempt_at: string | null;
  sent_at: string | null;
  error: string | null;
  bot_name: string | null; // whose alert it is (null: not about one bot)
  broker: string | null; // its account: "alpaca-live" = real money
}
