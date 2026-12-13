import type { Tone } from "@/components/ui/tone";
import {
  dateMs,
  decimal,
  formatBps,
  formatDateTime,
  formatPrice,
  formatSize,
  formatUsd,
  toNumber,
} from "@/lib/format";
import type {
  PaperAccountPerformanceResponse,
  PaperClosedTrade,
  PaperCopyFill,
  PaperExperimentRules,
  PaperPosition,
  PaperTradingAccount,
  PaperTradingSummaryResponse,
} from "@/types/paper";
import type {
  TradingAccount,
  TradingAccountsResponse,
  TradingClosedTrade,
  TradingPosition,
} from "@/types/trading";

import {
  actionLabel,
  formatCloseType,
  isLiveExchangeSource,
  reasonTitle,
  sourceDisplayName,
  walletHref,
} from "./labels";
import {
  buildLiveAccountNotice,
  buildLiveExecutionRows,
  displayLivePositions,
  liveAccountEquity,
  liveReconciliationIsStale,
} from "./live";
import { buildExperimentNotice, experimentRuleDetail, timeLimitDueAt } from "./experiments";
import { buildParityNotice } from "./parity";
import { buildPolicyMixNotice, policySegmentRows } from "./policy";
import { buildLiveSourceRows, buildPaperSourceRows, buildSourceLabels, sumNumbers } from "./sources";
import type {
  AccountNotice,
  AccountOption,
  AccountSummary,
  AccountView,
  ClosedTradeRow,
  ExecutionRow,
  MarketRow,
  PositionRow,
} from "./types";

/** Paper accounts first, then live accounts that are not mirrors of a paper account. */
export function buildAccountOptions(
  summary: PaperTradingSummaryResponse,
  tradingAccounts: TradingAccountsResponse,
): AccountOption[] {
  const paperKeys = new Set(
    tradingAccounts.accounts.filter((account) => account.accountType === "paper").map((account) => account.key),
  );
  return [
    ...summary.accounts.map<AccountOption>((account) => ({
      accountType: "paper",
      key: account.key,
      label: account.label,
      paper: account,
    })),
    ...tradingAccounts.accounts
      .filter((account) => account.accountType === "live" && !paperKeys.has(account.key))
      .map<AccountOption>((account) => ({ accountType: "live", key: account.key, label: account.label, live: account })),
  ];
}

/** The badge that says what kind of account this is wherever accounts are listed. */
export function accountKind(summary: Pick<AccountSummary, "accountType" | "experiment">): {
  label: string;
  tone: Tone;
} {
  if (summary.accountType === "live") {
    return { label: "Live", tone: "negative" };
  }
  return summary.experiment ? { label: "Experiment", tone: "warning" } : { label: "Paper", tone: "neutral" };
}

export function paperAccountSummary(account: PaperTradingAccount): AccountSummary {
  const grossRealized = decimal(account.realizedPnlUsd);
  const fees = decimal(account.feeUsd);
  const funding = decimal(account.fundingUsd);
  const netRealized = grossRealized - fees + funding;
  const unrealized = toNumber(account.unrealizedPnlUsd);
  const startingBalance = decimal(account.startingBalanceUsd);
  const totalPnl = unrealized === null ? null : toNumber(account.totalPnlUsd) ?? netRealized + unrealized;
  const state = !account.enabled
    ? "stopped"
    : account.ledgerBlockedAt || account.valuationIssue || unrealized === null
      ? "exit_only"
      : paperEntriesPaused(account)
        ? "entries_paused"
        : account.exitOnlyAt ? "exit_only" : "trading";
  return {
    accountType: "paper",
    equityUsd: account.valuationBasis === "marked"
      ? toNumber(account.equityUsd)
      : unrealized === null ? null : decimal(account.equityUsd) + unrealized,
    experiment: Boolean(account.experiment),
    feeUsd: fees,
    fundingUsd: funding,
    grossRealizedPnlUsd: grossRealized,
    key: account.key,
    label: account.label,
    netRealizedPnlUsd: netRealized,
    openMarginUsd: decimal(account.openMarginUsd),
    openNotionalUsd: decimal(account.openNotionalUsd),
    openPositionCount: account.openPositionCount,
    returnLabel: "Return on starting balance",
    returnPct: toNumber(account.totalPnlPct) ?? (startingBalance > 0 && totalPnl !== null ? totalPnl / startingBalance : null),
    state,
    stateDetail: !account.enabled ? "Account stopped." : account.ledgerBlockedAt
      ? "Cash requires reconciliation. New entries are blocked and positions can still close."
      : account.valuationIssue
        ? `${account.valuationIssue}. Position increases require fresh marks.`
      : unrealized === null
        ? "Waiting for complete marks."
      : paperEntriesPaused(account)
        ? "Paused by the loss limit over a rolling 24 hours. Entries resume by themselves when the loss is back inside it."
        : account.exitOnlyAt
          ? `Loss limit reached${account.exitOnlyReason ? `: ${exitOnlyReasonLabel(account.exitOnlyReason)}` : ""}. Positions can close, no new entries.`
          : account.enabled
            ? "Copying new trades from the active sources."
            : "Stopped. No trades are copied until the account is started.",
    stateLabel:
      state === "entries_paused"
        ? "Entries paused"
        : state === "exit_only"
          ? "Exit only"
          : state === "trading"
            ? "Trading"
            : "Stopped",
    stateTone: state === "trading" ? "positive" : state === "stopped" ? "neutral" : "warning",
    totalPnlUsd: totalPnl,
    unrealizedPnlUsd: unrealized,
  };
}

export function liveAccountSummary(
  account: TradingAccount,
  positions: TradingPosition[],
  tradingAccounts: Pick<TradingAccountsResponse, "liveTradingEnabled" | "riskLimits" | "updatedAt">,
): AccountSummary {
  const display = displayLivePositions(positions.filter((position) => position.accountKey === account.key));
  const grossRealized = decimal(account.realizedPnlUsd);
  const fees = decimal(account.feeUsd);
  const funding = decimal(account.fundingUsd);
  const netRealized = grossRealized - fees + funding;
  const unrealized = sumNumbers(display.map((position) => position.unrealizedPnlUsd));
  const stale = liveReconciliationIsStale(
    account,
    tradingAccounts.riskLimits.reconciliationMaxSnapshotAgeSeconds,
    tradingAccounts.updatedAt,
  );
  const snapshotPaused = account.status === "enabled" && (account.reconciliationStatus !== "complete" || stale);
  const lossPaused = account.status === "enabled" && Boolean(account.entryPauseReason);
  const paused = snapshotPaused || lossPaused;
  const state =
    account.status === "exit_only"
      ? "exit_only"
      : account.status === "disabled"
        ? "disabled"
        : paused
          ? "entries_paused"
          : "trading";
  return {
    accountType: "live",
    equityUsd: liveAccountEquity(account),
    experiment: false,
    feeUsd: fees,
    fundingUsd: funding,
    grossRealizedPnlUsd: grossRealized,
    key: account.key,
    label: account.label,
    netRealizedPnlUsd: netRealized,
    openMarginUsd: sumNumbers(display.map((position) => position.marginUsd)),
    openNotionalUsd: sumNumbers(display.map((position) => position.currentNotionalUsd ?? position.notionalUsd)),
    openPositionCount: display.length,
    returnLabel: account.performanceTrackingStartedAt
      ? "Time-weighted return since tracking started"
      : "Starts after the first complete reconciliation",
    returnPct: toNumber(account.timeWeightedReturnPct),
    state,
    stateDetail: !tradingAccounts.liveTradingEnabled
      ? "Live trading is turned off on the server (LIVE_TRADING_ENABLED=false)."
      : state === "trading"
        ? "Sending real orders for new copy trades."
        : state === "entries_paused"
          ? snapshotPaused
            ? "New entries paused until the exchange snapshot is complete and fresh."
            : "Paused by the loss limit over a rolling 24 hours. Entries resume by themselves when the loss is back inside it."
          : state === "exit_only"
            ? "Positions can close, no new entries."
            : "Disabled. No orders are sent.",
    stateLabel:
      state === "trading"
        ? "Trading"
        : state === "entries_paused"
          ? "Entries paused"
          : state === "exit_only"
            ? "Exit only"
            : "Disabled",
    stateTone: state === "trading" ? "positive" : state === "disabled" ? "neutral" : "warning",
    totalPnlUsd: netRealized + unrealized,
    unrealizedPnlUsd: unrealized,
  };
}

export function accountSummaryFor(option: AccountOption, tradingAccounts: TradingAccountsResponse) {
  return option.accountType === "paper"
    ? paperAccountSummary(option.paper)
    : liveAccountSummary(option.live, tradingAccounts.positions, tradingAccounts);
}

/** `paperPerformance` holds the round trips of a paper account; it is ignored for other accounts. */
export function buildAccountView(
  summary: PaperTradingSummaryResponse,
  tradingAccounts: TradingAccountsResponse,
  option: AccountOption,
  paperPerformance: PaperAccountPerformanceResponse | null = null,
): AccountView {
  return option.accountType === "paper"
    ? buildPaperAccountView(
        summary,
        option.paper,
        paperPerformance?.accountKey === option.key ? paperPerformance : null,
      )
    : buildLiveAccountView(summary, tradingAccounts, option.live);
}

const EXIT_ONLY_REASON_LABELS: Record<string, string> = {
  hard_stop_drawdown: "hard stop drawdown from the peak",
  max_daily_loss: "loss limit over a rolling 24 hours",
  max_drawdown: "drawdown limit from the peak",
  max_weekly_loss: "loss limit over a rolling 7 days",
};

const DAILY_LOSS_RULE = "max_daily_loss";

/** The rolling 24 hour limit only pauses the entries of a running account and lifts by itself. */
export function paperEntriesPaused(account: PaperTradingAccount): boolean {
  return account.enabled && Boolean(account.exitOnlyAt) && account.exitOnlyReason === DAILY_LOSS_RULE;
}

/** Readable name of the rule that made a paper account exit-only. */
export function exitOnlyReasonLabel(reason: string): string {
  return EXIT_ONLY_REASON_LABELS[reason] ?? reason;
}

function buildPaperAccountView(
  summary: PaperTradingSummaryResponse,
  account: PaperTradingAccount,
  performance: PaperAccountPerformanceResponse | null,
): AccountView {
  const positions = summary.positions.filter((position) => position.accountKey === account.key);
  const notices: AccountNotice[] = [];
  // First, so nobody reads an experiment's results as a forecast for live.
  const experimentNotice = buildExperimentNotice(account.experiment);
  if (experimentNotice) {
    notices.push(experimentNotice);
  }
  if (paperEntriesPaused(account)) {
    notices.push({
      detail:
        "Open positions still follow their sources out. Entries resume by themselves when the loss over the last 24 hours is back inside the limit. Resume trading lifts the pause now and measures the 24 hour limit from that moment.",
      title: "New entries paused: the 24 hour loss limit is reached",
      tone: "warning",
    });
  } else if (account.exitOnlyAt) {
    notices.push({
      detail: `${account.exitOnlyReason ? `Reason: ${exitOnlyReasonLabel(account.exitOnlyReason)}. ` : ""}Open positions still follow their sources out. Resume trading takes new entries again and measures the breached limit from that moment; the other limits keep measuring.`,
      title: "Exit only: a loss limit stopped new entries",
      tone: "warning",
    });
  }
  if (summary.marketDataStatus === "partial" || summary.marketDataStatus === "unavailable") {
    notices.push({
      detail: "Unrealized PnL and closing prices may be missing or stale for some positions.",
      title: summary.marketDataStatus === "partial" ? "Some market prices are missing" : "Market prices are unavailable",
      tone: "warning",
    });
  }
  const policyNotice = buildPolicyMixNotice(performance);
  if (policyNotice) {
    notices.push(policyNotice);
  }
  return {
    accountKey: account.key,
    accountType: "paper",
    capitalBalances: [],
    cashFlowsVersion: null,
    closedTrades: (performance?.closedTrades ?? [])
      .map(paperClosedTradeRow)
      .sort((left, right) => dateMs(right.closedAt) - dateMs(left.closedAt)),
    executions: summary.recentFills
      .filter((fill) => fill.accountKey === account.key)
      .map(paperExecutionRow)
      .sort((left, right) => dateMs(right.at) - dateMs(left.at)),
    marketRows: buildMarketRows(positions),
    notices,
    policySegments: policySegmentRows(performance?.policySegments ?? []),
    positions: positions
      .map((position) => paperPositionRow(position, account.experiment ?? null))
      .sort(compareRowsOldestFirst),
    sources: buildPaperSourceRows(summary, account.key),
    summary: paperAccountSummary(account),
  };
}

function buildLiveAccountView(
  summary: PaperTradingSummaryResponse,
  tradingAccounts: TradingAccountsResponse,
  account: TradingAccount,
): AccountView {
  const sourceLabels = buildSourceLabels(summary, tradingAccounts);
  const accountPositions = tradingAccounts.positions.filter((position) => position.accountKey === account.key);
  const display = displayLivePositions(accountPositions);
  const fills = tradingAccounts.recentFills.filter((fill) => fill.accountKey === account.key);
  const orders = tradingAccounts.recentOrders.filter((order) => order.accountKey === account.key);
  const notices: AccountNotice[] = [];
  // First, so nobody reads live results without knowing live differs from paper.
  const parityNotice = buildParityNotice(tradingAccounts.copyParity);
  if (parityNotice) {
    notices.push(parityNotice);
  }
  if (!tradingAccounts.liveTradingEnabled) {
    notices.push({
      detail: "Set LIVE_TRADING_ENABLED=true in .env and restart the services before starting a live account.",
      title: "Live trading is turned off on the server",
      tone: "neutral",
    });
  }
  const notice = buildLiveAccountNotice(
    account,
    tradingAccounts.riskLimits.reconciliationMaxSnapshotAgeSeconds,
    tradingAccounts.updatedAt,
  );
  if (notice) {
    notices.push(notice);
  }
  return {
    accountKey: account.key,
    accountType: "live",
    capitalBalances: account.capitalBalances,
    cashFlowsVersion: account.lastReconciledAt ?? account.updatedAt,
    closedTrades: tradingAccounts.closedTrades
      .filter((trade) => trade.accountKey === account.key)
      .map((trade) => liveClosedTradeRow(trade, sourceLabels))
      .sort((left, right) => dateMs(right.closedAt) - dateMs(left.closedAt)),
    executions: buildLiveExecutionRows(fills, orders, sourceLabels),
    marketRows: buildMarketRows(display),
    notices,
    policySegments: [],
    positions: display.map((position) => livePositionRow(position, sourceLabels)).sort(compareRowsOldestFirst),
    sources: buildLiveSourceRows({
      account,
      fills,
      liveTradingEnabled: tradingAccounts.liveTradingEnabled,
      orders,
      positions: accountPositions,
      summary,
      tradingAccounts,
    }),
    summary: liveAccountSummary(account, tradingAccounts.positions, tradingAccounts),
  };
}

function paperPositionRow(position: PaperPosition, experiment: PaperExperimentRules | null): PositionRow {
  return {
    accountKey: position.accountKey,
    accountType: "paper",
    addFillCount: position.addFillCount,
    pendingClose: Boolean(position.manualCloseRequestedAt),
    closeDisabledReason: position.markPrice === null ? "No market price yet, so the position cannot be closed." : null,
    closeFillCount: position.closeFillCount,
    coin: position.coin,
    entryExecutionDelayMs: position.entryExecutionDelayMs,
    entryPrice: position.entryPrice,
    experimentDetail: paperPositionExperimentDetail(position, experiment),
    fundingUsd: toNumber(position.fundingUsd),
    id: position.id,
    isExchange: false,
    leverage: position.leverage,
    marginMode: position.marginMode ?? null,
    marginUsd: decimal(position.marginUsd),
    markPrice: position.markPrice,
    notionalUsd: decimal(position.currentNotionalUsd ?? position.notionalUsd),
    openedAt: position.openedAt,
    priceUpdatedAt: position.priceUpdatedAt ?? position.updatedAt,
    realizedPnlUsd: decimal(position.realizedPnlUsd),
    side: position.side,
    size: position.size,
    sourceHref: walletHref(position.sourceWallet),
    sourceLabel: sourceDisplayName(position.sourceLabel, position.sourceWallet),
    sourceWallet: position.sourceWallet,
    unrealizedPnlPct: toNumber(position.unrealizedPnlPct),
    unrealizedPnlUsd: toNumber(position.unrealizedPnlUsd),
  };
}

/** What an experiment's rules do to one paper position: a late join, a running time limit. */
export function paperPositionExperimentDetail(
  position: Pick<PaperPosition, "joinedPreexisting" | "sourceRetainedAt">,
  experiment: PaperExperimentRules | null,
): string | null {
  const due = timeLimitDueAt(position.sourceRetainedAt, experiment);
  const details = [
    position.joinedPreexisting ? "joined the source's earlier position" : null,
    due ? `source reduce only, time limit closes it ${formatDateTime(due)}` : null,
  ].filter(Boolean);
  return details.length > 0 ? `Experiment: ${details.join("; ")}` : null;
}

function livePositionRow(position: TradingPosition, sourceLabels: Map<string, string>): PositionRow {
  const isExchange = isLiveExchangeSource(position.sourceWallet);
  return {
    accountKey: position.accountKey,
    accountType: "live",
    addFillCount: position.addFillCount,
    closeDisabledReason: null,
    closeFillCount: position.closeFillCount,
    coin: position.coin,
    entryExecutionDelayMs: position.entryExecutionDelayMs,
    entryPrice: position.entryPrice,
    experimentDetail: null,
    fundingUsd: decimal(position.fundingUsd),
    id: position.id,
    isExchange,
    leverage: position.leverage,
    marginMode: position.marginMode,
    marginUsd: decimal(position.marginUsd),
    markPrice: position.markPrice,
    notionalUsd: decimal(position.currentNotionalUsd ?? position.notionalUsd),
    openedAt: position.openedAt,
    priceUpdatedAt: position.priceUpdatedAt ?? position.lastReconciledAt,
    realizedPnlUsd: decimal(position.realizedPnlUsd),
    side: position.side,
    size: position.size,
    sourceHref: walletHref(position.sourceWallet),
    sourceLabel: isExchange
      ? "No attributed source"
      : sourceDisplayName(sourceLabels.get(position.sourceWallet.toLowerCase()), position.sourceWallet),
    sourceWallet: position.sourceWallet,
    unrealizedPnlPct: toNumber(position.unrealizedPnlPct),
    unrealizedPnlUsd: toNumber(position.unrealizedPnlUsd),
  };
}

function paperClosedTradeRow(trade: PaperClosedTrade): ClosedTradeRow {
  return {
    closeTypeLabel: formatCloseType(trade.closeType),
    closedAt: trade.closedAt,
    coin: trade.coin,
    durationMs: trade.durationMs,
    entryPrice: trade.entryPrice,
    exitPrice: trade.exitPrice,
    feeUsd: decimal(trade.feeUsd),
    flags: [
      ...(trade.isSourceLiquidation ? [{ label: "Source liquidated", tone: "negative" as const }] : []),
      ...(trade.isPaperLiquidation ? [{ label: "Paper liquidation", tone: "negative" as const }] : []),
      ...(trade.isTimeLimitClose ? [{ label: "Time limit", tone: "warning" as const }] : []),
    ],
    fundingUsd: decimal(trade.fundingUsd),
    id: trade.id,
    netPnlUsd: decimal(trade.netPnlUsd),
    notionalUsd: toNumber(trade.notionalUsd),
    openedAt: trade.openedAt,
    realizedPnlUsd: decimal(trade.realizedPnlUsd),
    side: trade.side,
    size: trade.size,
    sourceHref: walletHref(trade.sourceWallet),
    sourceLabel: sourceDisplayName(trade.sourceLabel, trade.sourceWallet),
    sourceWallet: trade.sourceWallet,
  };
}

export function liveClosedTradeRow(trade: TradingClosedTrade, sourceLabels: Map<string, string>): ClosedTradeRow {
  const isExchange = isLiveExchangeSource(trade.sourceWallet);
  return {
    closeTypeLabel: "Close",
    closedAt: trade.closedAt,
    coin: trade.coin,
    durationMs: trade.durationMs,
    entryPrice: trade.entryPrice,
    exitPrice: trade.exitPrice,
    feeUsd: decimal(trade.feeUsd),
    flags: trade.isLiquidation ? [{ label: "Liquidated", tone: "negative" }] : [],
    fundingUsd: decimal(trade.fundingUsd),
    id: trade.id,
    netPnlUsd: decimal(trade.netPnlUsd),
    notionalUsd: toNumber(trade.exitNotionalUsd),
    openedAt: trade.openedAt,
    realizedPnlUsd: decimal(trade.realizedPnlUsd),
    side: trade.side,
    size: trade.size,
    sourceHref: walletHref(trade.sourceWallet),
    sourceLabel: isExchange
      ? "Exchange position"
      : sourceDisplayName(trade.sourceLabel ?? sourceLabels.get(trade.sourceWallet.toLowerCase()), trade.sourceWallet),
    sourceWallet: trade.sourceWallet,
  };
}

function paperExecutionRow(fill: PaperCopyFill): ExecutionRow {
  const skipped = fill.action === "skip" || Boolean(fill.skippedReason);
  const details = [
    fill.skippedReason ? reasonTitle(fill.skippedReason) : null,
    fill.priceDriftBps
      ? `adverse drift ${formatBps(fill.priceDriftBps)}${fill.maxPriceDriftBps ? ` (max ${formatBps(fill.maxPriceDriftBps)})` : ""}`
      : null,
    fill.minOrderAdjusted && fill.originalNotionalUsd
      ? `raised to the minimum order from ${formatUsd(fill.originalNotionalUsd)}`
      : null,
    experimentRuleDetail(fill.experimentRule),
  ].filter(Boolean);
  return {
    action: actionLabel(fill.action),
    at: fill.filledAt,
    coin: fill.coin,
    detail: details.length > 0 ? details.join(", ") : null,
    feeUsd: decimal(fill.feeUsd),
    id: `paper:${fill.id}`,
    notionalDetail: fill.marginUsd ? `${formatUsd(fill.marginUsd)} margin` : null,
    notionalUsd: fill.notionalUsd,
    price: fill.price ?? fill.observedPrice,
    priceDetail: [
      fill.sourcePrice ? `source ${formatPrice(fill.sourcePrice)}` : null,
      fill.size ? `size ${formatSize(fill.size)}` : null,
    ]
      .filter(Boolean)
      .join(", ") || null,
    realizedPnlUsd: skipped ? null : decimal(fill.realizedPnlUsd),
    result: skipped
      ? { label: "Skipped", tone: "warning" }
      : fill.minOrderAdjusted
        ? { label: "Filled, min size", tone: "positive" }
        : { label: "Filled", tone: "positive" },
    side: fill.side,
    sourceHref: walletHref(fill.sourceWallet),
    sourceLabel: sourceDisplayName(fill.sourceLabel, fill.sourceWallet),
    sourceWallet: fill.sourceWallet,
  };
}

export function buildMarketRows(positions: Array<PaperPosition | TradingPosition>): MarketRow[] {
  const rows = new Map<string, MarketRow>();
  for (const position of positions) {
    const row = rows.get(position.coin) ?? {
      coin: position.coin,
      longCount: 0,
      longNotionalUsd: 0,
      marginUsd: 0,
      notionalUsd: 0,
      positionCount: 0,
      shortCount: 0,
      shortNotionalUsd: 0,
      unrealizedPnlUsd: 0,
    };
    const notional = decimal(position.currentNotionalUsd ?? position.notionalUsd);
    row.positionCount += 1;
    row.marginUsd += decimal(position.marginUsd);
    row.notionalUsd += notional;
    row.unrealizedPnlUsd += decimal(position.unrealizedPnlUsd);
    if (position.side === "long") {
      row.longCount += 1;
      row.longNotionalUsd += notional;
    } else {
      row.shortCount += 1;
      row.shortNotionalUsd += notional;
    }
    rows.set(position.coin, row);
  }
  return Array.from(rows.values()).sort((left, right) => right.notionalUsd - left.notionalUsd);
}

export function compareRowsOldestFirst(
  left: Pick<PositionRow, "accountKey" | "coin" | "id" | "openedAt" | "side" | "sourceWallet">,
  right: Pick<PositionRow, "accountKey" | "coin" | "id" | "openedAt" | "side" | "sourceWallet">,
) {
  return (
    dateMs(left.openedAt) - dateMs(right.openedAt) ||
    [left.accountKey, left.sourceWallet, left.coin, left.side, left.id]
      .join("|")
      .localeCompare([right.accountKey, right.sourceWallet, right.coin, right.side, right.id].join("|"))
  );
}

export function latestUpdatedAt(summary: PaperTradingSummaryResponse, tradingAccounts: TradingAccountsResponse) {
  return dateMs(tradingAccounts.updatedAt) > dateMs(summary.updatedAt) ? tradingAccounts.updatedAt : summary.updatedAt;
}
