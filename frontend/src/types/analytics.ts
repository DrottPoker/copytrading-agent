import type { PaperExperimentRules } from "./paper";

/** Since the last reset, since the current copy policy, the last 7 or 30 days, or all history. */
export type AnalyticsPeriod = "reset" | "policy" | "7d" | "30d" | "all";

/** How deep a wallet's current drawdown is by the scoring thresholds, or why it is unknown. */
export type DrawdownLevel = "low" | "penalized" | "capped" | "unavailable" | "zero_equity" | "disabled";

export type CopyIntent = "entry" | "exit" | "unknown";

export type SkipOutcome = "missed" | "blocked" | "nothing_to_copy";

export type AnalyticsOverview = {
  poolWalletCount: number;
  enabledWalletCount: number;
  scoredWalletCount: number;
  scoringCoveragePct: string | null;
  averageScore: string | null;
};

export type AnalyticsScoreAverages = {
  score: string | null;
  profitabilityScore: string | null;
  consistencyScore: string | null;
  riskScore: string | null;
  copyabilityScore: string | null;
  recencyScore: string | null;
  penaltyScore: string | null;
};

export type AnalyticsBucket = {
  label: string;
  count: number;
  pct: string | null;
};

export type AnalyticsWalletRow = {
  walletAddress: string;
  label: string | null;
  poolRank: number | null;
  score: string | null;
  tradeCount: number;
  copyablePnlUsd: string;
  winRate: string | null;
  profitFactor: string | null;
  maxDrawdownPct: string | null;
  currentDrawdownPct: string | null;
  marginStressPct: string | null;
  currentDrawdownStatus: string;
  currentDrawdownLevel: DrawdownLevel;
  lastSeenFillAt: string | null;
};

export type AnalyticsSourcePerformanceRow = {
  sourceWallet: string;
  sourceLabel: string | null;
  poolRank: number | null;
  score: string | null;
  closedTradeCount: number;
  winRate: string | null;
  netPnlUsd: string;
  feeUsd: string;
  entryNotionalUsd: string;
  roiPct: string | null;
  averageDurationHours: string | null;
  lastClosedAt: string | null;
};

export type AnalyticsCoinPerformanceRow = {
  coin: string;
  closedTradeCount: number;
  winRate: string | null;
  netPnlUsd: string;
  feeUsd: string;
  entryNotionalUsd: string;
  roiPct: string | null;
  averageDurationHours: string | null;
};

export type AnalyticsScopeAccount = {
  key: string;
  label: string;
  balanceResetAt: string | null;
  policyStartedAt: string | null;
  /** Null for an account on the live rules. */
  experiment?: PaperExperimentRules | null;
};

/** The paper account and period the paper sections describe. */
export type AnalyticsScope = {
  accountKey: string | null;
  period: AnalyticsPeriod;
  since: string | null;
  accounts: AnalyticsScopeAccount[];
};

export type AnalyticsCopyOutcomeCounts = {
  copied: number;
  missed: number;
  blocked: number;
  nothingToCopy: number;
};

export type AnalyticsCopying = {
  entries: AnalyticsCopyOutcomeCounts;
  exits: AnalyticsCopyOutcomeCounts;
  recoveryCloseCount: number;
  manualCloseCount: number;
  /** Closes by a paper experiment's time limit, which answer no source exit. */
  timeLimitCloseCount?: number;
  unknownSkipCount: number;
  unclassifiedSkipCount: number;
  missedEntryRatePct: string | null;
  followedTradeCount: number;
  capturedTradeCount: number;
  captureRatePct: string | null;
};

/** Closed results in the period; open positions count at their current mark. */
export type AnalyticsPaperResults = {
  closedTradeCount: number;
  closedNetPnlUsd: string;
  grossProfitUsd: string;
  grossLossUsd: string;
  worstTradeUsd: string | null;
  longTradeCount: number;
  longNetPnlUsd: string;
  shortTradeCount: number;
  shortNetPnlUsd: string;
  sourceCount: number;
  profitableSourceCount: number;
  bestSourceWallet: string | null;
  bestSourceLabel: string | null;
  bestSourceNetPnlUsd: string | null;
  netWithoutBestSourceUsd: string | null;
  medianSourceNetPnlUsd: string | null;
  openPositionCount: number;
  unpricedOpenPositionCount: number;
  openNetPnlUsd: string | null;
  grossProfitWithOpenUsd: string | null;
  grossLossWithOpenUsd: string | null;
  worstTradeWithOpenUsd: string | null;
};

export type AnalyticsPaperSourceRow = {
  sourceWallet: string;
  sourceLabel: string | null;
  copiedEntryCount: number;
  missedEntryCount: number;
  blockedEntryCount: number;
  followedTradeCount: number;
  capturedTradeCount: number;
  captureRatePct: string | null;
  closedTradeCount: number;
  closedNetPnlUsd: string;
  openPositionCount: number;
  openMarginUsd: string;
  openNetPnlUsd: string | null;
  lastFillAt: string | null;
};

export type AnalyticsSkipReasonRow = {
  reason: string;
  intent: CopyIntent;
  outcome: SkipOutcome;
  known: boolean;
  count: number;
  pct: string | null;
  lastSeenAt: string | null;
};

export type AnalyticsPaper = {
  followedSourceCount: number;
  openSourceCount: number;
  openPositionCount: number;
  openMarginUsd: string;
  copying: AnalyticsCopying;
  results: AnalyticsPaperResults;
  sources: AnalyticsPaperSourceRow[];
  skipReasons: AnalyticsSkipReasonRow[];
};

export type AnalyticsDiscoverySourceRow = {
  source: string;
  total: number;
  discovered: number;
  accepted: number;
  rejected: number;
  promoted: number;
  backfillSucceeded: number;
  /** Admitted wallets that stayed in the pool for at least 7 days. */
  durable: number;
  /** Admitted wallets still in the pool, but for fewer than 7 days. */
  undecided: number;
  averageAccountValueUsd: string | null;
  lastSeenAt: string | null;
};

export type AnalyticsFreshness = {
  latestWalletFillAt: string | null;
  latestScoringAt: string | null;
  latestWalletPollAt: string | null;
  unpolledEnabledWalletCount: number;
  pollStaleAfterSeconds: number;
  quietEnabledWalletCount: number;
  currentDrawdownUnavailableCount: number;
  generatedAt: string;
};

export type AnalyticsResponse = {
  overview: AnalyticsOverview;
  scoreAverages: AnalyticsScoreAverages;
  scoreBuckets: AnalyticsBucket[];
  drawdownStatusBuckets: AnalyticsBucket[];
  opportunityWallets: AnalyticsWalletRow[];
  riskWatchlist: AnalyticsWalletRow[];
  sourcePerformance: AnalyticsSourcePerformanceRow[];
  coinPerformance: AnalyticsCoinPerformanceRow[];
  scope: AnalyticsScope;
  paper: AnalyticsPaper | null;
  freshness: AnalyticsFreshness;
};
