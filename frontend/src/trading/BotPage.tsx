import {
  ArrowLeftOutlined, CaretRightOutlined, DollarOutlined, EditOutlined, InboxOutlined, MinusCircleOutlined, PauseOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import {
  Alert, App as AntApp, Button, Card, Col, Descriptions, Empty, Grid, Row, Space, Statistic, Table, Tabs, Tag, Tooltip, Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  CartesianGrid, Legend, Line, LineChart, ReferenceDot, ReferenceLine, ResponsiveContainer, Tooltip as RTooltip, XAxis, YAxis,
} from "recharts";
import AddMoney from "./AddMoney";
import { tradingApi } from "./api";
import BotForm from "./BotForm";
import { BotMoneyHistory } from "./BotMoney";
import { useConfirm } from "./confirm";
import { BotRating } from "./rating";
import { SectorBadges } from "./sectors";
import { SetupButton } from "./setup";
import {
  ACTION_COLOR, ORDER_STATUS_COLOR, SENTIMENT_COLOR, STATUS_COLOR, botTitle, checkTimes, frac, holdsMany, isDip, isRotation, localTime, pct,
  pnlColor, slotTimes, usd, winRate,
} from "./format";
import { DipEditForm, DipHoldingsCard, DipParamsCard, SignalsList, WatchlistCard } from "../dip/DipParts";
import { strategyInfo, strategyName, type StrategyId } from "../strategies";
import { HoldingsCard, RotationEditForm, RotationParamsCard } from "./RotationParts";
import { MarketStatus } from "./TradingPage";
import type { Bot, BotUpdate, Decision, Drawdown, Drawdowns, Order, RotationBotUpdate, Snapshot, TradingEvent } from "./types";
import { usePolling } from "./usePolling";
import WithdrawMoney from "./WithdrawMoney";

const MUTED = "#8b98b5";
const KPI = { height: "100%" };

// ---------------------------------------------------------------------------
// History tables
// ---------------------------------------------------------------------------

const KIND_LABEL: Record<string, { color: string; label: string; tip: string }> = {
  scheduled: { color: "blue", label: "scheduled", tip: "The daily decision made by the scheduler" },
  manual: { color: "purple", label: "manual", tip: "Run now while the market was open (could trade)" },
  preview: { color: "default", label: "preview", tip: "Run now while closed or paused: shows what the bot would do, sent nothing" },
};

const decisionColumns: ColumnsType<Decision> = [
  { title: "When", dataIndex: "created_at", width: 150, render: (v: string) => localTime(v) },
  {
    title: "Type", dataIndex: "kind", width: 100,
    render: (k: string) => <Tooltip title={KIND_LABEL[k]?.tip}><Tag color={KIND_LABEL[k]?.color}>{KIND_LABEL[k]?.label ?? k}</Tag></Tooltip>,
  },
  { title: "Signal", dataIndex: "action", width: 80, render: (a: string) => <Tag color={ACTION_COLOR[a]}>{a}</Tag> },
  { title: "Conf.", dataIndex: "confidence", width: 65, render: (c: number) => c.toFixed(2) },
  { title: "News", dataIndex: "sentiment", width: 95, render: (s: string) => (s ? <Tag color={SENTIMENT_COLOR[s] ?? "default"}>{s}</Tag> : "") },
  { title: "Price", dataIndex: "price", width: 90, align: "right", render: (p: number | null) => usd(p) },
  { title: "What the bot did", dataIndex: "outcome", ellipsis: { showTitle: true } },
];

const REASON_COLOR: Record<string, string> = {
  "stop-loss": "red", target: "green", manual: "purple", rotation: "geekblue", rebalance: "blue", dip: "cyan", time: "gold",
  "top-up": "lime", withdrawal: "magenta",
};
const REASON_TIP: Record<string, string> = {
  rotation: "A rotation bot moving into or out of this symbol",
  rebalance: "A rotation bot trimming or topping up a symbol it keeps, back to an equal part",
  dip: "A dip buyer buying a fall",
  time: "A dip buyer selling a position held its maximum number of days",
  "top-up": "A dip buyer bringing a holding up to a full slot with money you added",
  withdrawal: "Part of a holding sold to raise money you took out of the bot",
};

/** `symbol`: the bot's symbol, for orders saved before each order stored its own. */
const orderColumns = (symbol: string): ColumnsType<Order> => [
  { title: "When", dataIndex: "created_at", width: 150, render: (v: string) => localTime(v) },
  { title: "Side", dataIndex: "side", width: 70, render: (s: string) => <Tag color={s === "BUY" ? "green" : "red"}>{s}</Tag> },
  { title: "Symbol", dataIndex: "symbol", width: 85, render: (s: string | null) => s ?? symbol },
  {
    title: "Type", dataIndex: "order_type", width: 120,
    render: (t: string, o) => (t === "stop"
      ? <Tooltip title="Stop order held at the broker: becomes a market sell if the price trades at or below this level">stop @ {usd(o.stop_price)}</Tooltip>
      : t === "limit"
        // Outside regular hours Alpaca takes limit orders only
        ? <Tooltip title={`Sent outside regular hours: fills at ${usd(o.limit_price ?? null)} or better, cancelled if still open after 5 minutes`}>limit @ {usd(o.limit_price ?? null)}</Tooltip>
        : "market"),
  },
  { title: "Reason", dataIndex: "reason", width: 100, render: (r: string) => <Tooltip title={REASON_TIP[r]}><Tag color={REASON_COLOR[r] ?? "default"}>{r}</Tag></Tooltip> },
  {
    title: "Qty", key: "qty", width: 80, align: "right",
    render: (_, o) => (o.notional != null ? (
      // Sent as dollars: the shares are what the dollars bought at the fill (none yet while it waits)
      <Tooltip title={`Sent as $${o.notional.toFixed(2)}: the broker works the shares out at the fill, so it never costs more`}>
        <div style={{ lineHeight: 1.25 }}>{o.filled_qty || "—"}<div style={{ fontSize: 11, color: MUTED }}>${o.notional.toFixed(2)}</div></div>
      </Tooltip>
    ) : o.filled_qty && o.filled_qty !== o.qty ? `${o.filled_qty}/${o.qty}` : o.qty),
  },
  { title: "Fill price", dataIndex: "avg_price", width: 100, align: "right", render: (p: number | null) => usd(p) },
  { title: "Fee", dataIndex: "fee", width: 70, align: "right", render: (f: number) => usd(f) },
  { title: "P&L", dataIndex: "pnl", width: 100, align: "right", render: (p: number | null) => <span style={{ color: pnlColor(p) }}>{p == null ? "" : usd(p)}</span> },
  {
    title: "Status", dataIndex: "status", width: 120,
    render: (s: string, o) => (o.order_type === "stop" && (s === "new" || s === "submitted")
      // A stop order stays open for as long as the position is held: "resting", not stuck
      ? <Tooltip title="Waiting at the broker; fills by itself if the price falls to the stop"><Tag color="blue">resting</Tag></Tooltip>
      : <Tooltip title={o.error}><Tag color={ORDER_STATUS_COLOR[s]}>{s.replace("_", " ")}</Tag></Tooltip>),
  },
  { title: "Order id", dataIndex: "client_order_id", ellipsis: true, render: (v: string) => <Typography.Text copyable={{ text: v }} style={{ color: MUTED, fontSize: 12 }}>{v}</Typography.Text> },
];

const LEVEL_COLOR: Record<string, string> = { info: "default", warning: "orange", error: "red" };
const eventColumns: ColumnsType<TradingEvent> = [
  { title: "When", dataIndex: "created_at", width: 150, render: (v: string) => localTime(v) },
  { title: "Type", dataIndex: "kind", width: 100, render: (k: string, e) => <Tag color={LEVEL_COLOR[e.level]}>{k}</Tag> },
  { title: "Message", dataIndex: "message" },
];

/** Expanded decision row: the agent's full explanation and step-by-step trail. */
function DecisionDetail({ d }: { d: Decision }) {
  return (
    <div style={{ padding: "4px 8px" }}>
      <Typography.Paragraph style={{ marginBottom: 8 }}><b>Outcome:</b> {d.outcome}</Typography.Paragraph>
      {d.reasoning && <Typography.Paragraph style={{ marginBottom: 8 }}><b>Reasoning:</b> {d.reasoning}</Typography.Paragraph>}
      {d.steps.length > 0 && (
        <ol style={{ margin: 0, paddingLeft: 20, color: MUTED, fontSize: 12 }}>
          {d.steps.map((s, i) => <li key={i}>{s}</li>)}
        </ol>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Gain chart + worst drawdowns
// ---------------------------------------------------------------------------

const MOVE = "#e0b341"; // a day money was added or taken out
const shortDay = (day: string) => new Date(`${day}T12:00:00`).toLocaleDateString("en-US", { month: "short", day: "numeric" });
const heldLabel = (bot: Bot) =>
  isRotation(bot) ? `All ${bot.universe?.length} held equally` : isDip(bot) ? `Starting ${bot.universe?.length} held equally` : "Buy & hold";

interface GainPoint { day: string; bot: number; buyhold: number | null; equity: number; put_in: number; moved: number }

/** The chart's hover box: the day's gains and the money behind them. */
function GainTip({ active, payload, held }: { active?: boolean; payload?: { payload: GainPoint }[]; held: string }) {
  const p = active ? payload?.[0]?.payload : undefined;
  if (!p) return null;
  return (
    <div style={{ background: "#182031", border: "1px solid #2a3550", padding: "8px 10px", fontSize: 12, maxWidth: 260 }}>
      <div style={{ color: "#e6ebf5", marginBottom: 4 }}>{p.day}</div>
      <div><span style={{ color: "#4f8cff" }}>Bot</span> <span style={{ color: pnlColor(p.bot) }}>{usd(p.bot)}</span></div>
      {p.buyhold != null && <div><span style={{ color: MUTED }}>{held}</span> <span style={{ color: pnlColor(p.buyhold) }}>{usd(p.buyhold)}</span></div>}
      <div style={{ color: MUTED, marginTop: 4 }}>Equity {usd(p.equity)} of {usd(p.put_in)} put in</div>
      {p.moved !== 0 && <div style={{ color: MOVE }}>{p.moved > 0 ? `${usd(p.moved)} added` : `${usd(-p.moved)} taken out`}</div>}
    </div>
  );
}

/** What the bot made or lost in dollars per trading day (its equity less the money put in by then, so adding or taking
 *  out money doesn't move it) vs. simply buying the stock with the same money (a rotation bot: its whole universe in
 *  equal parts, the rotation backtest's benchmark; buy & hold buys and sells it with each move of money). */
function GainCard({ bot, snapshots, orders }: { bot: Bot; snapshots: Snapshot[]; orders: Order[] }) {
  const phone = Grid.useBreakpoint().sm === false;
  const held = heldLabel(bot);
  const data: GainPoint[] = [];
  let before = bot.allocated_cash;
  for (const s of snapshots) {
    const putIn = s.put_in ?? before;
    data.push({ day: s.day, bot: s.gain ?? s.equity - putIn, buyhold: s.benchmark_gain ?? null, equity: s.equity, put_in: putIn,
                moved: Math.round((putIn - before) * 100) / 100 });
    before = putIn;
  }
  // Mark filled trades on the curve (orders are timestamped; snapshots are New York trading days)
  const nyDay = (iso: string) => new Date(iso).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  const markers = orders
    .filter((o) => o.filled_qty > 0)
    .map((o) => ({ o, point: data.find((d) => d.day === nyDay(o.created_at)) }))
    .filter((m) => m.point);

  return (
    <Card title={`Gain vs. ${held.toLowerCase()}`} size="small" style={{ height: "100%" }}>
      {data.length < 2 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="The chart fills in as the bot runs: one point per trading day, updated every few minutes while the market is open." />
      ) : (
        <>
          <div style={{ color: MUTED, fontSize: 12, marginBottom: 8 }}>
            Its equity less the money put in by then, so adding or taking out money doesn't move the lines
            {data.some((d) => d.moved) && <> (<span style={{ color: MOVE }}>yellow</span>: a day money moved)</>}.
          </div>
          <ResponsiveContainer width="100%" height={260}>
            <LineChart data={data}>
              <CartesianGrid stroke="#2a3550" />
              <XAxis dataKey="day" tick={{ fill: MUTED, fontSize: 11 }} minTickGap={40} />
              <YAxis tick={{ fill: MUTED, fontSize: 11 }} width={70} domain={["auto", "auto"]} tickFormatter={(v: number) => usd(v, 0)} />
              <RTooltip content={<GainTip held={held} />} />
              <Legend />
              <ReferenceLine y={0} stroke="#3a4766" />
              {data.filter((d) => d.moved).map((d) => (
                <ReferenceLine key={d.day} x={d.day} stroke={MOVE} strokeDasharray="3 3"
                  label={phone ? undefined : { value: `${d.moved > 0 ? "+" : "-"}${usd(Math.abs(d.moved), 0)}`, position: "insideTopRight", fill: MOVE, fontSize: 11 }} />
              ))}
              <Line type="monotone" dataKey="bot" name={bot.name} stroke="#4f8cff" dot={false} strokeWidth={2} isAnimationActive={false} />
              <Line type="monotone" dataKey="buyhold" name={held} stroke={MUTED} dot={false} strokeDasharray="5 4" isAnimationActive={false} />
              {markers.map(({ o, point }) => (
                <ReferenceDot key={o.id} x={point!.day} y={point!.bot} r={5} fill={o.side === "BUY" ? "#33c088" : "#ef5b6b"} stroke="none" />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </>
      )}
    </Card>
  );
}

const ddColumns: ColumnsType<Drawdown> = [
  { title: "High → bottom", dataIndex: "peak_day", render: (v: string, d) => <span style={{ whiteSpace: "nowrap" }}>{shortDay(v)} → {shortDay(d.bottom_day)}</span> },
  { title: "Drop", dataIndex: "depth_pct", align: "right", render: (v: number) => <span style={{ color: pnlColor(v) }}>{pct(v, 1)}</span> },
  { title: "Lost", dataIndex: "loss", align: "right", render: (v: number) => <span style={{ color: pnlColor(v) }}>{usd(v)}</span> },
  { title: "Back by", dataIndex: "recovered_day", render: (v: string | null) => (v ? shortDay(v) : <Tag color="orange" style={{ marginInlineEnd: 0 }}>not yet</Tag>) },
  { title: "Days", dataIndex: "days", align: "right", render: (v: number, d) => (d.recovered_day ? v : `${v} so far`) },
];

/** The bot's worst falls from a high (trading-service performance.drawdowns), with buy & hold's worst and the breaker. */
function DrawdownsCard({ bot, dd }: { bot: Bot; dd?: Drawdowns }) {
  return (
    <Card size="small" style={{ height: "100%" }} title={
      <Tooltip title={"Each fall of the bot's return from a high, until it was back at that high. Measured in % from its daily "
        + "points, so money added or taken out is neither a gain nor a loss. Lost: the dollars it lost from the high to the "
        + "bottom. Days: calendar days below that high."}>
        Worst drawdowns
      </Tooltip>
    }>
      {!dd ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} /> : (
        <>
          <Space size={[16, 4]} wrap style={{ fontSize: 12, marginBottom: 8 }}>
            <span>Now: {dd.now_pct < 0 ? <span style={{ color: pnlColor(dd.now_pct) }}>{pct(dd.now_pct, 1)} from its high</span> : "at its high"}</span>
            {dd.buy_hold_max_pct != null && <span style={{ color: MUTED }}>{heldLabel(bot)}: worst {pct(dd.buy_hold_max_pct, 1)}</span>}
            <Tooltip title="The breaker pauses the bot when its equity falls this far below its highest, checked every few minutes (money added or taken out moves that high with it), so it can see a fall the daily points miss.">
              <span style={{ color: MUTED }}>Breaker: {bot.max_drawdown_pct ? `pauses at -${frac(bot.max_drawdown_pct)}` : "off"}</span>
            </Tooltip>
          </Space>
          <Table<Drawdown>
            rowKey="peak_day" size="small" columns={ddColumns} dataSource={dd.worst} pagination={false} scroll={{ x: 400 }}
            locale={{ emptyText: "No fall from a high yet." }}
          />
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

/** One bot (one symbol + one parameter set): live position, controls, and its full trading history. */
export default function BotPage() {
  const id = Number(useParams().id);
  const { message, modal } = AntApp.useApp();
  const confirm = useConfirm();
  const [editOpen, setEditOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [takeOpen, setTakeOpen] = useState(false);
  const [moneyOpen, setMoneyOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  // One poll for everything on the page, so all panels show the same moment
  const page = usePolling(
    () => Promise.all([
      tradingApi.getBot(id), tradingApi.decisions(id), tradingApi.orders(id), tradingApi.events(id), tradingApi.equity(id),
      tradingApi.botSignals(id), // only dip bots have any
      tradingApi.drawdowns(id),
    ]),
    15_000,
    [id],
  );
  const status = usePolling(tradingApi.status, 30_000);
  const [bot, decisions = [], orders = [], events = [], snapshots = [], signals = [], drawdowns] = page.data ?? [];

  // Why is it paused? Show the most recent event that paused it (user, breaker, reconcile, halt)
  const pauseReason = useMemo(
    () => events.find((e) => e.kind === "paused" || e.kind === "risk" || e.kind === "reconcile"),
    [events],
  );

  if (page.error && !bot) {
    return <Alert type="error" showIcon message="Couldn't load this bot" description={page.error} action={<Link to="/">Back</Link>} />;
  }
  if (!bot) return <Card loading />;

  const marketOpen = status.data?.market_open ?? false;

  /** Run an action, show the server's message on failure, refresh the page either way. */
  const act = async (name: string, fn: () => Promise<unknown>, ok?: string) => {
    setBusy(name);
    try {
      await fn();
      if (ok) message.success(ok);
    } catch (e) {
      message.error(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
      page.reload();
    }
  };

  const rotation = isRotation(bot);
  const dip = isDip(bot);
  const many = holdsMany(bot);
  const holding = many ? bot.holdings.length > 0 : bot.shares > 0;
  // Run now trades (not a preview) while the bot is active and it is its trading time: regular hours, or for a dip bot
  // trading 23/5 any part of the trading week (trading-service run_now decides the same way)
  const extendedNow = dip && !!bot.extended_hours && !marketOpen && !!status.data?.hours;
  const trades = bot.status === "active" && (marketOpen || extendedNow);
  const runNow = () =>
    act("run", async () => {
      const d = await tradingApi.runNow(bot.id);
      modal.info({
        title: `${d.kind === "preview" ? "Preview" : dip ? "Check" : "Decision"}: ${d.action}${many ? "" : ` (confidence ${d.confidence.toFixed(2)})`}`,
        content: <DecisionDetail d={d} />,
        width: 640,
      });
    });

  const save = async (body: BotUpdate | RotationBotUpdate | object) => {
    await tradingApi.updateBot(bot.id, body as BotUpdate);
    message.success("Parameters saved");
    setEditOpen(false);
    page.reload();
  };

  const stopsWhat = rotation ? "rebalance" : dip ? "dip" : "decision";
  const pause = () => confirm({
    title: "Pause this bot?",
    content: rotation
      ? "No rebalances until you resume it. It keeps holding what it has (Close all positions sells it)."
      : dip
      ? "No buys until you resume it. Its holdings still sell at their target or stop at each check."
      : "No new decisions until you resume it. Stop-loss and take-profit still protect an open position.",
    okText: "Pause",
    bot,
    onOk: () => act("pause", () => tradingApi.pause(bot.id), "Paused"),
  });
  const resume = () => confirm({
    title: "Resume this bot?",
    content: `${rotation ? "It rebalances again at the next month end" : dip ? "It can buy again from its next check" : "It decides again at its next decision time and can trade on it"}. `
      + "The drawdown breaker starts counting again from today's equity.",
    okText: "Resume",
    bot,
    onOk: () => act("resume", () => tradingApi.resume(bot.id), "Resumed"),
  });
  const closeAll = () => confirm({
    title: many && bot.holdings.length > 1
      ? `Sell all ${bot.holdings.length} holdings at market now?`
      : many ? `Sell all ${bot.holdings[0]?.shares} ${bot.holdings[0]?.symbol} at market now?` : `Sell all ${bot.shares} ${bot.symbol} at market now?`,
    content: bot.status === "active"
      ? `Sold at the going price. It may buy again at its next ${stopsWhat}: pause it first to stay in cash.`
      : "Sold at the going price. It stays paused.",
    okText: "Sell now",
    danger: true,
    bot,
    onOk: () => act("close", () => tradingApi.closePosition(bot.id), many ? "Sell orders sent" : "Sell order sent"),
  });
  const archive = () => confirm({
    title: "Archive this bot?",
    content: "It stops for good and is hidden from the list. Its history is kept.",
    okText: "Archive",
    danger: true,
    bot,
    onOk: () => act("archive", () => tradingApi.archive(bot.id), "Archived"),
  });

  const distance = (level: number | null) =>
    level != null && bot.last_price ? pct(((level - bot.last_price) / bot.last_price) * 100) : "—";

  return (
    <>
      <Link to="/" style={{ color: MUTED }}><ArrowLeftOutlined /> All bots</Link>

      {/* ---------- Header: identity + controls ---------- */}
      <Row justify="space-between" align="middle" gutter={[16, 12]} style={{ margin: "8px 0 16px" }}>
        {/* The title side wraps its own tags; the buttons stay on the right until the row can't fit both */}
        <Col flex="1 1 420px" style={{ minWidth: 0 }}>
          <Space align="center" wrap>
            <Typography.Title level={3} style={{ margin: 0 }}>{botTitle(bot)}</Typography.Title>
            <span style={{ color: MUTED }}>{bot.name}</span>
            <BotRating bot={bot} onChanged={page.reload} size={16} />
            <Tag color={STATUS_COLOR[bot.status]}>{bot.status}</Tag>
            <Tag color={bot.live ? "red" : "blue"}>{bot.live ? "LIVE — real money" : bot.broker === "paper" ? "PAPER (simulated)" : bot.broker}</Tag>
            <SectorBadges bot={bot} onChanged={page.reload} />
            <SetupButton bot={bot} />
            {bot.pending_order && <Tag color="processing">order pending</Tag>}
            {bot.rebalancing && !bot.pending_order && <Tag color="processing">rebalancing</Tag>}
            {bot.withdrawing != null && (
              <Tooltip title={`Taking ${usd(bot.withdrawing)} out: its sales are still working at the broker. Settled once they have finished`}>
                <Tag color="processing">withdrawal settling</Tag>
              </Tooltip>
            )}
            {bot.top_up && (
              <Tooltip title="You added money with top up: its next check that can buy brings each holding up to a full slot">
                <Tag color="processing">top-up at the next check</Tag>
              </Tooltip>
            )}
          </Space>
          <div style={{ marginTop: 4 }}><MarketStatus status={status.data} bot={bot} /></div>
        </Col>
        {bot.status !== "archived" && (
          <Col flex="0 1 auto">
            <Space wrap>
              <Tooltip
                title={trades
                  ? rotation
                    ? "Rebalance now and trade towards the result. The month-end rebalance still happens."
                    : dip
                    ? `Check every symbol now: sell what reached its target or stop, buy what is in the buy zone${extendedNow ? ", with limit orders (outside regular hours)" : ""}.`
                    : "Decide now and trade on the result. Counts as today's next scheduled check."
                  : "Market closed or bot paused: shows what the bot would do, sends no order"}
              >
                <Button icon={<ThunderboltOutlined />} loading={busy === "run"} onClick={runNow}>
                  {trades
                    ? rotation ? "Rebalance now" : dip ? "Check now" : "Run now"
                    : rotation ? "Preview rebalance" : dip ? "Preview check" : "Preview decision"}
                </Button>
              </Tooltip>
              {bot.status === "active" ? (
                <Button icon={<PauseOutlined />} loading={busy === "pause"} onClick={pause}>Pause</Button>
              ) : (
                <Button type="primary" icon={<CaretRightOutlined />} loading={busy === "resume"} onClick={resume}>Resume</Button>
              )}
              <Tooltip title={dip ? "More money for this bot: bigger slots, and a top-up of what it holds if you like" : "More money for this bot"}>
                <Button icon={<DollarOutlined />} onClick={() => setAddOpen(true)}>Add money</Button>
              </Tooltip>
              <Tooltip title="Money out of this bot: from its cash first, then the same share of each holding">
                <Button icon={<MinusCircleOutlined />} disabled={bot.pending_order} onClick={() => setTakeOpen(true)}>Take money out</Button>
              </Tooltip>
              <Tooltip title={!holding ? "No open position" : !marketOpen ? "Orders only during market hours" : ""}>
                <Button danger loading={busy === "close"} disabled={!holding || !marketOpen || bot.pending_order} onClick={closeAll}>
                  {many ? "Close all positions" : "Close position"}
                </Button>
              </Tooltip>
              <Button icon={<EditOutlined />} onClick={() => setEditOpen(true)}>Edit</Button>
              <Tooltip title={holding ? "Close the position first" : ""}>
                <Button icon={<InboxOutlined />} loading={busy === "archive"} disabled={holding || bot.pending_order} onClick={archive}>Archive</Button>
              </Tooltip>
            </Space>
          </Col>
        )}
      </Row>

      {bot.status === "paused" && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }}
          message={rotation
            ? "Paused: no rebalances. It keeps holding what it has; use Close all positions to go to cash."
            : dip
            ? "Paused: no buys. Its holdings still sell at their target or stop at each check."
            : "Paused: no new decisions. Stop-loss and take-profit still protect any open position."}
          description={pauseReason ? `${localTime(pauseReason.created_at)}: ${pauseReason.message}` : undefined} />
      )}
      {page.error && <Alert type="error" showIcon message={`Refresh failed: ${page.error}`} style={{ marginBottom: 16 }} />}

      {/* ---------- KPIs (one height, as the Equity card has a line more) ---------- */}
      <Row gutter={[16, 16]}>
        <Col xs={12} md={8} xl={4}><Card size="small" style={KPI}><Statistic title="Equity" value={usd(bot.equity)} />
          <Tooltip title={bot.added_cash || bot.withdrawn_cash
            ? `${usd(bot.allocated_cash)} at the start${bot.added_cash ? `, ${usd(bot.added_cash)} added since` : ""}${bot.withdrawn_cash ? `, ${usd(bot.withdrawn_cash)} taken out (the return counts it)` : ""}`
            : undefined}>
            <span style={{ color: MUTED, fontSize: 12 }}>
              of {usd(bot.capital, 0)} {bot.added_cash || bot.withdrawn_cash ? "put in" : "allocated"}
              {bot.withdrawn_cash ? `, ${usd(bot.withdrawn_cash, 0)} taken out` : ""}
            </span>
          </Tooltip>
          <div>
            <Button type="link" size="small" style={{ padding: 0, height: "auto", fontSize: 12 }} onClick={() => setMoneyOpen(true)}>Money history</Button>
          </div>
        </Card></Col>
        <Col xs={12} md={8} xl={4}>
          <Card size="small" style={KPI}>
            <Statistic title="Return" value={pct(bot.return_pct)} valueStyle={{ color: pnlColor(bot.return_pct) }} />
            <span style={{ color: MUTED, fontSize: 12 }}>
              {rotation ? `all ${bot.universe?.length} held equally` : dip ? `starting ${bot.universe?.length} held equally` : "buy & hold"} {pct(bot.buy_hold_return_pct)}
            </span>
          </Card>
        </Col>
        <Col xs={12} md={8} xl={4}><Card size="small" style={KPI}><Statistic title="Realized P&L" value={usd(bot.realized_pnl)} valueStyle={{ color: pnlColor(bot.realized_pnl) }} /><span style={{ color: MUTED, fontSize: 12 }}>closed trades</span></Card></Col>
        <Col xs={12} md={8} xl={4}><Card size="small" style={KPI}><Statistic title="Unrealized P&L" value={usd(bot.unrealized_pnl)} valueStyle={{ color: pnlColor(bot.unrealized_pnl) }} /><span style={{ color: MUTED, fontSize: 12 }}>{many ? "open positions" : "open position"}</span></Card></Col>
        <Col xs={12} md={8} xl={4}><Card size="small" style={KPI}><Statistic title="Cash" value={usd(bot.cash)} /><span style={{ color: MUTED, fontSize: 12 }}>uninvested</span></Card></Col>
        <Col xs={12} md={8} xl={4}>
          <Card size="small" style={KPI}>
            <Statistic title="Win rate" value={winRate(bot)} />
            <span style={{ color: MUTED, fontSize: 12 }}>
              {/* a rotation bot's trims count too: each sale books its slice of the cost as P&L */}
              {bot.closed_trades} {rotation ? "sale" : "closed trade"}{bot.closed_trades === 1 ? "" : "s"}
            </span>
          </Card>
        </Col>
      </Row>

      {/* ---------- Position + parameters ---------- */}
      {dip ? (
        <>
          <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
            <Col xs={24} xl={14}><DipHoldingsCard bot={bot} marketOpen={marketOpen} onChanged={page.reload} /></Col>
            <Col xs={24} xl={10}><DipParamsCard bot={bot} onEdit={() => setEditOpen(true)} onChanged={page.reload} /></Col>
          </Row>
          <WatchlistCard bot={bot} onChanged={page.reload} />
        </>
      ) : rotation ? (
        <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
          <Col xs={24} lg={13}><HoldingsCard bot={bot} /></Col>
          <Col xs={24} lg={11}><RotationParamsCard bot={bot} closeTime={slotTimes(status.data).close} onEdit={() => setEditOpen(true)} /></Col>
        </Row>
      ) : (
        <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
          <Col xs={24} lg={12}>
            <Card title="Position" size="small" style={{ height: "100%" }}>
              {bot.shares > 0 ? (
                <Descriptions column={2} size="small">
                  <Descriptions.Item label="Shares">{bot.shares}</Descriptions.Item>
                  <Descriptions.Item label="Entry">{usd(bot.entry_price)}</Descriptions.Item>
                  <Descriptions.Item label="Last price">{usd(bot.last_price)}</Descriptions.Item>
                  <Descriptions.Item label="Cost basis">{usd(bot.cost_basis)}</Descriptions.Item>
                  <Descriptions.Item label="Stop-loss">
                    <Space size={6} wrap>
                      <span style={{ whiteSpace: "nowrap" }}>
                        <span style={{ color: "#ef5b6b" }}>{usd(bot.stop_price)}</span>&nbsp;<span style={{ color: MUTED }}>({distance(bot.stop_price)})</span>
                      </span>
                      {bot.stop_at_broker ? (
                        <Tooltip title="A real stop order waits at the broker, so it fires even while this app or your computer is off">
                          <Tag color="green" style={{ marginInlineEnd: 0 }}>held at broker</Tag>
                        </Tooltip>
                      ) : (
                        <Tooltip title={`Checked by this app every ${status.data?.risk_check_minutes ?? 5} min during market hours, so only while it is running`}>
                          <Tag style={{ marginInlineEnd: 0 }}>checked by app</Tag>
                        </Tooltip>
                      )}
                    </Space>
                  </Descriptions.Item>
                  <Descriptions.Item label="Take-profit"><span style={{ color: "#33c088" }}>{usd(bot.target_price)}</span>&nbsp;<span style={{ color: MUTED }}>({distance(bot.target_price)})</span></Descriptions.Item>
                </Descriptions>
              ) : (
                <Space direction="vertical" size={2}>
                  <span>Flat, holding cash.</span>
                  <span style={{ color: MUTED }}>Last price {usd(bot.last_price)} · updated {localTime(bot.last_price_at)}</span>
                </Space>
              )}
            </Card>
          </Col>
          <Col xs={24} lg={12}>
            <Card title="Parameters" size="small" style={{ height: "100%" }} extra={<Button size="small" type="link" onClick={() => setEditOpen(true)}>Edit</Button>}>
              <Descriptions column={3} size="small">
                <Descriptions.Item label="Strategy" span={3}>
                  <Tooltip title={strategyInfo(bot.strategy)?.summary}>{strategyName(bot.strategy)}</Tooltip>
                </Descriptions.Item>
                <Descriptions.Item label="Min conf.">{bot.min_confidence}</Descriptions.Item>
                <Descriptions.Item label="Every">{bot.rebalance_days} trading day{bot.rebalance_days === 1 ? "" : "s"}</Descriptions.Item>
                <Descriptions.Item label="Check at">{checkTimes(bot.decide_at, slotTimes(status.data))}</Descriptions.Item>
                <Descriptions.Item label="Position">{frac(bot.position_pct)} of cash</Descriptions.Item>
                <Descriptions.Item label="Stop">{frac(bot.stop_pct)}</Descriptions.Item>
                <Descriptions.Item label="Target">{frac(bot.target_pct)}</Descriptions.Item>
                <Descriptions.Item label="Breaker">{bot.max_drawdown_pct ? `${frac(bot.max_drawdown_pct)} drawdown` : "off"}</Descriptions.Item>
                <Descriptions.Item label="Slippage">{frac(bot.slippage_pct)}</Descriptions.Item>
                <Descriptions.Item label="Fee">{frac(bot.fee_pct)}</Descriptions.Item>
              </Descriptions>
            </Card>
          </Col>
        </Row>
      )}

      <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
        <Col xs={24} xl={15}><GainCard bot={bot} snapshots={snapshots} orders={orders} /></Col>
        <Col xs={24} xl={9}><DrawdownsCard bot={bot} dd={drawdowns} /></Col>
      </Row>

      {/* ---------- History ---------- */}
      <Card size="small" style={{ marginTop: 16 }}>
        <Tabs
          items={[
            ...(dip ? [{
              key: "signals",
              label: `Signals (${signals.length})`,
              children: <SignalsList signals={signals} />,
            }] : []),
            {
              key: "decisions",
              label: `Decisions (${decisions.length})`,
              children: (
                <Table<Decision>
                  rowKey="id" size="small" columns={decisionColumns} dataSource={decisions}
                  pagination={{ pageSize: 20, hideOnSinglePage: true }} scroll={{ x: 800 }}
                  expandable={{ expandedRowRender: (d) => <DecisionDetail d={d} /> }}
                  locale={{ emptyText: dip
                    ? "No trades yet. A check only leaves a decision here when it buys or sells (or when you run one)."
                    : "No decisions yet. The first one happens at the next decision time, or use Preview decision." }}
                />
              ),
            },
            {
              key: "orders",
              label: `Orders (${orders.length})`,
              children: (
                <Table<Order>
                  rowKey="id" size="small" columns={orderColumns(bot.symbol)} dataSource={orders}
                  pagination={{ pageSize: 20, hideOnSinglePage: true }} scroll={{ x: 900 }}
                  locale={{ emptyText: "No orders yet." }}
                />
              ),
            },
            {
              key: "events",
              label: `Audit log (${events.length})`,
              children: (
                <Table<TradingEvent>
                  rowKey="id" size="small" columns={eventColumns} dataSource={events}
                  pagination={{ pageSize: 20, hideOnSinglePage: true }}
                />
              ),
            },
          ]}
        />
      </Card>

      <BotMoneyHistory bot={bot} open={moneyOpen} onClose={() => setMoneyOpen(false)} />
      <AddMoney bot={bot} open={addOpen} onClose={() => setAddOpen(false)}
        onAdded={() => { message.success("Money added"); setAddOpen(false); page.reload(); }} />
      <WithdrawMoney bot={bot} open={takeOpen} onClose={() => setTakeOpen(false)}
        onDone={(after) => {
          const taken = (after.withdrawn_cash ?? 0) - (bot.withdrawn_cash ?? 0);
          message.success(after.withdrawing != null ? "Selling now: the withdrawal settles once the sales have filled" : `Took out ${usd(taken)}`);
          setTakeOpen(false);
          page.reload();
        }} />
      {dip ? (
        <DipEditForm open={editOpen} bot={bot} onCancel={() => setEditOpen(false)} onSaved={() => { message.success("Rules saved"); setEditOpen(false); page.reload(); }} />
      ) : rotation ? (
        <RotationEditForm open={editOpen} bot={bot} onCancel={() => setEditOpen(false)} onSubmit={save} />
      ) : (
        <BotForm
          open={editOpen}
          editing
          initial={{ ...bot, strategy: bot.strategy as StrategyId }}
          brokers={status.data?.brokers ?? []}
          times={slotTimes(status.data)}
          onCancel={() => setEditOpen(false)}
          onSubmit={save}
        />
      )}
    </>
  );
}
