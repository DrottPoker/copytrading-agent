import { dateMs, decimal, formatPercent, formatUsd, toNumber } from "@/lib/format";
import type { PaperAccountPerformanceResponse, PaperTradeStats } from "@/types/paper";

import type { ClosedTradeRow, MarketRow } from "./types";

export type PerformancePoint = {
  closedAt: string;
  coin: string;
  id: string;
  timestamp: number;
  tradeValue: number;
  value: number;
};

/** One marked-to-market equity sample with its PnL and its distance below the running peak. */
export type EquityPoint = {
  at: string;
  /** BTC price when the sample was taken; null where the snapshot did not keep it. */
  btcPrice: number | null;
  drawdownPct: number;
  drawdownUsd: number;
  equityUsd: number;
  isLive: boolean;
  /** Long and short exposure at mark; null where the snapshot did not keep it. */
  longUsd: number | null;
  /** Long minus short over equity: positive leans long, negative short. */
  netExposurePct: number | null;
  pnlUsd: number;
  shortUsd: number | null;
  timestamp: number;
};

/** Net exposure at one equity sample, with BTC's change since the first sample shown. */
export type ExposurePoint = {
  at: string;
  btcChangePct: number | null;
  btcPrice: number | null;
  equityUsd: number;
  longUsd: number;
  netExposurePct: number;
  netUsd: number;
  shortUsd: number;
  timestamp: number;
};

/** Which way the account leans: long minus short exposure, against equity. */
export type NetExposureView = {
  lean: "long" | "short" | "flat";
  longUsd: number;
  /** Net exposure over equity, signed like the lean; null without equity. */
  pct: number | null;
  shortUsd: number;
  usd: number;
};

/** Win and loss sums and streaks of closed trades. */
export type TradeSummary = {
  bestTradeUsd: number;
  currentStreak: { count: number; kind: "win" | "loss" | null };
  grossLossUsd: number;
  grossProfitUsd: number;
  longestLossStreak: number;
  longestWinStreak: number;
  lossCount: number;
  netPnlUsd: number;
  tradeCount: number;
  winCount: number;
  worstTradeUsd: number;
};

export type PerformanceAnalytics = TradeSummary & {
  averageLossUsd: number;
  averageWinUsd: number;
  currentDrawdownPct: number | null;
  currentDrawdownUsd: number | null;
  /** Equity drawdown for paper accounts, cumulative closed trade PnL for live accounts. */
  drawdownBasis: "equity" | "closed_trades";
  expectancyUsd: number;
  maxDrawdownPct: number | null;
  maxDrawdownUsd: number;
  payoffRatio: number | null;
  profitFactor: number | null;
  recoveryFactor: number | null;
  winRate: number | null;
};

/** Orders closed trades by close time and accumulates their net PnL. */
export function buildPerformanceTimeline(trades: ClosedTradeRow[]): PerformancePoint[] {
  let cumulative = 0;
  return [...trades]
    .sort((left, right) => dateMs(left.closedAt) - dateMs(right.closedAt))
    .map((trade) => {
      cumulative += trade.netPnlUsd;
      return {
        closedAt: trade.closedAt,
        coin: trade.coin,
        id: trade.id,
        timestamp: dateMs(trade.closedAt),
        tradeValue: trade.netPnlUsd,
        value: cumulative,
      };
    });
}

/**
 * Net PnL of the closed trades over time: a level that steps at every close.
 * `knownFrom` is null when every trade since the reset is listed, so the level
 * starts at zero; otherwise the level is known from the oldest listed close on.
 */
export type ClosedPnlSeries = {
  knownFrom: number | null;
  /** Oldest first; `value` is the level from that close on. */
  steps: Array<{ timestamp: number; value: number }>;
};

/**
 * The closed trade level behind the equity curve. The server lists only the
 * newest trades, while `closedNetUsd` and `tradeCount` cover all of them, so the
 * listed steps are lifted by the net PnL of the trades that are not listed.
 */
export function buildClosedPnlSeries(
  trades: PerformancePoint[],
  { closedNetUsd, tradeCount }: { closedNetUsd: number; tradeCount: number },
): ClosedPnlSeries {
  const listedNetUsd = trades.length > 0 ? trades[trades.length - 1].value : 0;
  const complete = tradeCount <= trades.length;
  const baseUsd = complete ? 0 : closedNetUsd - listedNetUsd;
  return {
    knownFrom: complete ? null : (trades[0]?.timestamp ?? Infinity),
    steps: trades.map((trade) => ({ timestamp: trade.timestamp, value: baseUsd + trade.value })),
  };
}

/** The closed trade level at a time, or null before the level is known. */
export function closedPnlAt(series: ClosedPnlSeries, timestamp: number): number | null {
  if (series.knownFrom !== null && timestamp < series.knownFrom) {
    return null;
  }
  let value = 0;
  for (const step of series.steps) {
    if (step.timestamp > timestamp) {
      break;
    }
    value = step.value;
  }
  return value;
}

export function summarizeTrades(values: number[]): TradeSummary {
  const wins = values.filter((value) => value > 0);
  const losses = values.filter((value) => value < 0);
  let direction = 0;
  let streak = 0;
  let longestWinStreak = 0;
  let longestLossStreak = 0;
  for (const value of values) {
    const current = value > 0 ? 1 : value < 0 ? -1 : 0;
    if (current === 0) {
      continue;
    }
    streak = current === direction ? streak + 1 : 1;
    direction = current;
    if (current > 0) {
      longestWinStreak = Math.max(longestWinStreak, streak);
    } else {
      longestLossStreak = Math.max(longestLossStreak, streak);
    }
  }
  return {
    bestTradeUsd: values.length > 0 ? Math.max(...values) : 0,
    currentStreak: { count: direction === 0 ? 0 : streak, kind: direction > 0 ? "win" : direction < 0 ? "loss" : null },
    grossLossUsd: Math.abs(losses.reduce((total, value) => total + value, 0)),
    grossProfitUsd: wins.reduce((total, value) => total + value, 0),
    longestLossStreak,
    longestWinStreak,
    lossCount: losses.length,
    netPnlUsd: values.reduce((total, value) => total + value, 0),
    tradeCount: values.length,
    winCount: wins.length,
    worstTradeUsd: values.length > 0 ? Math.min(...values) : 0,
  };
}

export function tradeSummaryFromStats(stats: PaperTradeStats): TradeSummary {
  return {
    bestTradeUsd: decimal(stats.bestTradeUsd),
    currentStreak: { count: stats.currentStreakCount, kind: stats.currentStreakKind },
    grossLossUsd: decimal(stats.grossLossUsd),
    grossProfitUsd: decimal(stats.grossProfitUsd),
    longestLossStreak: stats.longestLossStreak,
    longestWinStreak: stats.longestWinStreak,
    lossCount: stats.lossCount,
    netPnlUsd: decimal(stats.netPnlUsd),
    tradeCount: stats.tradeCount,
    winCount: stats.winCount,
    worstTradeUsd: decimal(stats.worstTradeUsd),
  };
}

/** Gross profit over gross loss: Infinity without losses, null without trades. */
export function profitFactor(grossProfitUsd: number, grossLossUsd: number): number | null {
  if (grossLossUsd > 0) {
    return grossProfitUsd / grossLossUsd;
  }
  return grossProfitUsd > 0 ? Infinity : null;
}

function tradeRatios(summary: TradeSummary) {
  const averageWinUsd = summary.winCount > 0 ? summary.grossProfitUsd / summary.winCount : 0;
  const averageLossUsd = summary.lossCount > 0 ? -summary.grossLossUsd / summary.lossCount : 0;
  return {
    averageLossUsd,
    averageWinUsd,
    expectancyUsd: summary.tradeCount > 0 ? summary.netPnlUsd / summary.tradeCount : 0,
    payoffRatio: averageLossUsd < 0 ? averageWinUsd / Math.abs(averageLossUsd) : null,
    profitFactor: profitFactor(summary.grossProfitUsd, summary.grossLossUsd),
    winRate: summary.tradeCount > 0 ? summary.winCount / summary.tradeCount : null,
  };
}

/** Closed trade statistics with the drawdown of the cumulative closed PnL, used by live accounts. */
export function calculatePerformance(points: PerformancePoint[]): PerformanceAnalytics {
  const values = points.map((point) => point.tradeValue);
  const summary = summarizeTrades(values);
  let peak = 0;
  let running = 0;
  let maxDrawdownUsd = 0;
  for (const value of values) {
    running += value;
    peak = Math.max(peak, running);
    maxDrawdownUsd = Math.max(maxDrawdownUsd, peak - running);
  }
  return {
    ...summary,
    ...tradeRatios(summary),
    currentDrawdownPct: null,
    currentDrawdownUsd: null,
    drawdownBasis: "closed_trades",
    maxDrawdownPct: null,
    maxDrawdownUsd,
    recoveryFactor: maxDrawdownUsd > 0 ? summary.netPnlUsd / maxDrawdownUsd : null,
  };
}

/**
 * Equity samples since the last reset plus the current marked equity, with each
 * sample's distance below the highest equity before it.
 */
export function buildEquitySeries(
  performance: PaperAccountPerformanceResponse,
  current: { at: string; equityUsd: number } | null,
): EquityPoint[] {
  const startingBalance = decimal(performance.startingBalanceUsd);
  const samples = performance.equityPoints.map((point) => ({
    at: point.recordedAt,
    btcPrice: toNumber(point.btcPrice),
    equityUsd: decimal(point.equityUsd),
    isLive: false,
    longUsd: toNumber(point.longNotionalUsd),
    shortUsd: toNumber(point.shortNotionalUsd),
  }));
  if (current && (samples.length === 0 || dateMs(current.at) > dateMs(samples[samples.length - 1].at))) {
    // The live mark carries equity only; exposure over time comes from the snapshots.
    samples.push({ ...current, btcPrice: null, isLive: true, longUsd: null, shortUsd: null });
  }
  let peak = -Infinity;
  return samples.map((sample) => {
    peak = Math.max(peak, sample.equityUsd);
    const drawdownUsd = peak - sample.equityUsd;
    const hasExposure = sample.longUsd !== null && sample.shortUsd !== null && sample.equityUsd > 0;
    return {
      at: sample.at,
      btcPrice: sample.btcPrice !== null && sample.btcPrice > 0 ? sample.btcPrice : null,
      drawdownPct: peak > 0 ? drawdownUsd / peak : 0,
      drawdownUsd,
      equityUsd: sample.equityUsd,
      isLive: sample.isLive,
      longUsd: sample.longUsd,
      netExposurePct: hasExposure ? ((sample.longUsd ?? 0) - (sample.shortUsd ?? 0)) / sample.equityUsd : null,
      pnlUsd: sample.equityUsd - startingBalance,
      shortUsd: sample.shortUsd,
      timestamp: dateMs(sample.at),
    };
  });
}

/**
 * The samples that recorded exposure, each with BTC's change since the first of
 * them that recorded a BTC price, so a range shows how the account leaned while
 * the market moved.
 */
export function buildExposureSeries(points: EquityPoint[]): ExposurePoint[] {
  const recorded = points.filter((point) => point.netExposurePct !== null);
  const basePrice = recorded.find((point) => point.btcPrice !== null)?.btcPrice ?? null;
  return recorded.map((point) => {
    const longUsd = point.longUsd ?? 0;
    const shortUsd = point.shortUsd ?? 0;
    return {
      at: point.at,
      btcChangePct: basePrice !== null && point.btcPrice !== null ? point.btcPrice / basePrice - 1 : null,
      btcPrice: point.btcPrice,
      equityUsd: point.equityUsd,
      longUsd,
      netExposurePct: point.netExposurePct ?? 0,
      netUsd: longUsd - shortUsd,
      shortUsd,
      timestamp: point.timestamp,
    };
  });
}

// Long and short within a cent of each other count as flat.
const FLAT_NET_USD = 0.01;

/** Which way and how far the account leans: long minus short, against equity. */
export function netExposureView(longUsd: number, shortUsd: number, equityUsd: number): NetExposureView {
  const usd = longUsd - shortUsd;
  const lean = Math.abs(usd) < FLAT_NET_USD ? "flat" : usd > 0 ? "long" : "short";
  return {
    lean,
    longUsd,
    pct: equityUsd > 0 ? usd / equityUsd : null,
    shortUsd,
    usd,
  };
}

/** The account's lean across its open markets, valued like the market rows. */
export function marketNetExposure(rows: MarketRow[], equityUsd: number): NetExposureView {
  const longUsd = rows.reduce((total, row) => total + row.longNotionalUsd, 0);
  const shortUsd = rows.reduce((total, row) => total + row.shortNotionalUsd, 0);
  return netExposureView(longUsd, shortUsd, equityUsd);
}

/** "Long 69.0%", "Short 12.5%" or "Flat": the share of equity, or dollars without equity. */
export function formatNetExposure(view: NetExposureView) {
  if (view.lean === "flat") {
    return "Flat";
  }
  const size = view.pct !== null ? formatPercent(Math.abs(view.pct)) : formatUsd(Math.abs(view.usd));
  return `${view.lean === "long" ? "Long" : "Short"} ${size}`;
}

/**
 * Paper statistics: round trip figures from the server over every trade since the
 * last reset, and drawdown from marked-to-market equity instead of closed trades.
 */
export function calculatePaperPerformance(
  performance: PaperAccountPerformanceResponse,
  { currentEquityUsd, totalPnlUsd }: { currentEquityUsd: number; totalPnlUsd: number },
): PerformanceAnalytics {
  const summary = tradeSummaryFromStats(performance.tradeStats);
  const peakEquity = Math.max(toNumber(performance.peakEquityUsd) ?? 0, currentEquityUsd);
  const currentDrawdownUsd = Math.max(peakEquity - currentEquityUsd, 0);
  const currentDrawdownPct = peakEquity > 0 ? currentDrawdownUsd / peakEquity : null;
  const snapshotDrawdownUsd = decimal(performance.maxDrawdownUsd);
  const snapshotDrawdownPct = toNumber(performance.maxDrawdownPct);
  // The live mark can sit below every stored snapshot, so the current drawdown may be the largest.
  const currentIsLargest = (currentDrawdownPct ?? 0) > (snapshotDrawdownPct ?? 0);
  const maxDrawdownUsd = currentIsLargest ? currentDrawdownUsd : snapshotDrawdownUsd;
  return {
    ...summary,
    ...tradeRatios(summary),
    currentDrawdownPct,
    currentDrawdownUsd,
    drawdownBasis: "equity",
    maxDrawdownPct: currentIsLargest ? currentDrawdownPct : snapshotDrawdownPct,
    maxDrawdownUsd,
    recoveryFactor: maxDrawdownUsd > 0 ? totalPnlUsd / maxDrawdownUsd : null,
  };
}
