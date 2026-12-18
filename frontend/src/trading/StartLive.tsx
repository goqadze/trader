// "Start live bot" in a paper bot's tested-setup popup: the new bot form of its kind, filled in with that tested setup
// (rules, watchlist or universe, capital) and the real-money broker picked. The new bot keeps the same tested setup,
// copied from the paper bot (setup_bot_id), so it works after the study is replaced and the paper bot then shows LIVE.
// The form still asks for the real-money yes and lets the capital and rules change before anything is created.

import { RocketOutlined } from "@ant-design/icons";
import { App as AntApp, Button, Tooltip } from "antd";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import DipBotForm, { type DipBotInitial } from "../dip/DipBotForm";
import { DIP_KIT } from "../dip/kit";
import { type DipBotCreate, type DipPresetConfig, pickRules } from "../dip/types";
import { ROTATION_KIT } from "../rotation/kit";
import type { RotationPresetConfig } from "../rotation/types";
import { tradingApi } from "./api";
import RotationBotForm, { type RotationBotInitial } from "./RotationBotForm";
import type { Bot, BotSetup, BrokerInfo, RotationBotCreate } from "./types";

// Where the new bot's tested setup comes from: the paper bot's copy, or a saved setup picked in the form instead
type Link = { setup_bot_id: number } | { setup_preset_id: number };

export function StartLiveButton({ bot, setup, onStarted }: { bot: Bot; setup: BotSetup; onStarted: () => void }) {
  const { message } = AntApp.useApp();
  const navigate = useNavigate();
  const [brokers, setBrokers] = useState<BrokerInfo[] | null>(null);
  const [open, setOpen] = useState(false);
  const [link, setLink] = useState<{ body: Link; name: string } | null>(null);
  const rotation = setup.strategy === "rotation";

  useEffect(() => {
    tradingApi.status().then((s) => setBrokers(s.brokers), () => setBrokers([]));
  }, []);

  const live = brokers?.find((b) => b.live);
  const usable = !!live?.available;

  const config = setup.config;
  const cash = config.initial_cash as number | null | undefined;
  const initial: DipBotInitial | RotationBotInitial = rotation
    ? (() => {
        const c = ROTATION_KIT.complete(config as unknown as RotationPresetConfig);
        return {
          name: setup.name, broker: live?.name, universe: c.symbols, top_n: c.top_n, lookback_months: c.lookback_months,
          skip_months: c.skip_months, abs_filter: c.abs_filter, fractional: c.fractional, ...(cash && { allocated_cash: cash }),
        };
      })()
    : (() => {
        const c = DIP_KIT.complete(config as unknown as DipPresetConfig);
        return { ...pickRules(c), name: setup.name, broker: live?.name, symbols: c.symbols, ...(cash && { allocated_cash: cash }) };
      })();

  const start = () => {
    setLink({ body: { setup_bot_id: bot.id }, name: setup.name });
    setOpen(true);
  };

  const created = (made: Bot) => {
    message.success(`Bot created: ${made.name}`);
    setOpen(false);
    onStarted();
    navigate(`/trading/${made.id}`);
  };

  const formProps = {
    open,
    fromSetup: link?.name,
    onUnlink: () => setLink(null),
    onLink: (p: { id: number; name: string; setup?: { name: string } | null }) =>
      setLink({ body: { setup_preset_id: p.id }, name: p.setup?.name ?? p.name }),
    brokers: brokers ?? [],
    onCancel: () => setOpen(false),
  };

  const why = brokers === null ? "Checking the brokers…" : !live ? "No real-money broker is set up" : !usable ? `Real money is off: ${live.reason}` : "";
  return (
    <>
      <Tooltip title={why || `Opens the new bot form with this setup on ${live?.label ?? "the live account"}: check the capital and confirm real money there`}>
        <Button danger icon={<RocketOutlined />} onClick={start} disabled={!usable}>Start live bot</Button>
      </Tooltip>
      {rotation ? (
        <RotationBotForm {...formProps} initial={initial as RotationBotInitial}
          onSubmit={async (body: RotationBotCreate) => created(await tradingApi.createRotationBot({ ...body, ...link?.body }))} />
      ) : (
        <DipBotForm {...formProps} initial={initial as DipBotInitial}
          onSubmit={async (body: DipBotCreate) => created(await tradingApi.createDipBot({ ...body, ...link?.body }))} />
      )}
    </>
  );
}
