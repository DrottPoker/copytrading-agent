/**
 * Copy rules a paper experiment account changes on purpose, fixed when it is created. Live never
 * applies them, so an experiment's results never predict live trading.
 */
export type PaperExperimentRules = {
  /** An add to a position the source held before it was copied opens a copy sized by the add alone. */
  joinPreexistingOnAdd: boolean;
  waitForMinimum?: boolean;
  shareCrossMarket?: boolean;
  /** Copies close at market once their source has been reduce only this many hours; null leaves it to the source. */
  retainedSourceMaxHoldHours: string | null;
  /** Copies open and grow only for sources that typically hold at least this many hours; null copies all. */
  minSourceHoldHours?: string | null;
};

export type PaperTradingAccount = {
  balanceEpoch?: number;
  ledgerCashUsd?: string | null;
  ledgerEquityUsd?: string | null;
  ledgerBlockedAt?: string | null;
  valuationIssue?: string | null;
  valuationIssueSince?: string | null;
  lastMarkedAt?: string | null;
  key: string;
  label: string;
  startingBalanceUsd: string;
  cashBalanceUsd: string;
  equityUsd: string | null;
  valuationBasis?: "marked";
  marginUsagePct?: string | null;
  notionalHeadroomUsd?: string | null;
  pendingCloseCount?: number;
  realizedPnlUsd: string;
  unrealizedPnlUsd: string | null;
  totalPnlUsd: string | null;
  totalPnlPct: string | null;
  openPositionCount: number;
  openNotionalUsd: string;
  openMarginUsd: string;
  feeUsd: string;
  fundingUsd?: string;
  enabled: boolean;
  exitOnlyAt?: string | null;
  exitOnlyReason?: string | null;
  /** The app version and copy policy the trading worker decides with. */
  appVersion?: string | null;
  policyFingerprint?: string | null;
  policyStartedAt?: string | null;
  /** Null for an account on the live rules. */
  experiment?: PaperExperimentRules | null;
  createdAt: string;
  updatedAt: string;
};

export type PaperCopyAllocation = {
  id: string;
  accountKey: string;
  sourceWallet: string;
  sourceLabel: string | null;
  rank: number;
  poolRank: number | null;
  score: string | null;
  allocationPct: string;
  allocationUsd: string | null;
  openMarginUsd: string;
  remainingAllocationUsd: string | null;
  pocketUsedPct: string | null;
  maxTotalAllocationPct: string;
  active: boolean;
  hasRealtimeSlot: boolean;
  isRealtimeMonitored: boolean;
  canOpenNewPositions: boolean;
  monitorStatus: "monitored" | "connecting" | "offline" | "waiting";
  sourceStatus: "trading" | "retained" | "waiting_for_trades" | "waiting_for_slot";
  sourceStatusReason: string;
  updatedAt: string;
};

export type PaperPosition = {
  id: string;
  accountKey: string;
  sourceWallet: string;
  sourceLabel: string | null;
  coin: string;
  side: "long" | "short";
  size: string;
  entryPrice: string;
  notionalUsd: string;
  leverage: string;
  marginUsd: string;
  marginMode?: "cross" | "isolated";
  fundingUsd?: string;
  realizedPnlUsd: string;
  markPrice: string | null;
  currentNotionalUsd: string | null;
  unrealizedPnlUsd: string | null;
  unrealizedPnlPct: string | null;
  priceUpdatedAt: string | null;
  feeUsd: string;
  addFillCount: number;
  closeFillCount: number;
  openedAt: string;
  entryExecutionDelayMs: number | null;
  /** An experiment joined the source's earlier position on an add; its adds copy their own size only. */
  joinedPreexisting?: boolean;
  /** When an experiment's time limit first saw the source reduce only; null while it is copied. */
  sourceRetainedAt?: string | null;
  manualCloseRequestedAt?: string | null;
  createdAt: string;
  updatedAt: string;
};

export type PaperCopyFill = {
  id: string;
  accountKey: string;
  sourceWallet: string;
  sourceLabel: string | null;
  sourceFillId: string;
  sequenceIndex: number;
  coin: string;
  action: "open" | "add" | "reduce" | "close" | "flip_close" | "flip_open" | "skip";
  side: "long" | "short" | null;
  price: string | null;
  size: string | null;
  notionalUsd: string | null;
  leverage: string | null;
  marginUsd: string | null;
  feeUsd: string;
  realizedPnlUsd: string;
  sourcePrice: string | null;
  observedPrice: string | null;
  executionPrice: string | null;
  priceDriftBps: string | null;
  priceSource: string | null;
  maxPriceDriftBps: string | null;
  sourceSize: string | null;
  sourceNotionalUsd: string | null;
  sourcePerpEquityUsd: string | null;
  sourceAccountValueUsd: string | null;
  sourceExposurePct: string | null;
  allocationPct: string | null;
  allocationUsd: string | null;
  skippedReason: string | null;
  minOrderAdjusted: boolean;
  originalNotionalUsd: string | null;
  adjustedNotionalUsd: string | null;
  minOrderNotionalUsd: string | null;
  /** The experiment rule that made this fill differ from the live rules. */
  experimentRule?: string | null;
  filledAt: string;
  createdAt: string;
};

export type PaperTradingPolicy = {
  enabled: boolean;
  /** The copy engine version and the fingerprint of the policy these settings make. */
  engineVersion: string;
  fingerprint: string;
  topWalletCount: number;
  sourceAllocationPct: string;
  maxTotalAllocationPct: string;
  maxSourceExposureMultiple: string;
  maxTotalExposureMultiple: string;
  /** Entries stop where net exposure in their direction would pass this multiple of equity. */
  maxNetExposureMultiple: string;
  /** Entries stop where one coin would pass this multiple of equity. */
  maxCoinExposureMultiple: string;
  minOrderNotionalUsd: string;
  minOrderRoundUpRatio: string;
  /** Base taker rate; a HIP-3 market scales it by its deployer fee scale and growth mode. */
  feeRate: string;
  slippageBps: string;
  orderBookLimitBps?: string | null;
  latencyMs: number;
  maxPriceDriftBps: string;
  useLiveMidPrice: boolean;
  marketPriceCacheEnabled: boolean;
  marketPriceCacheStaleSeconds: number;
};

/** Copy results of one source in one paper account since the account's last balance reset. */
export type PaperWalletPerformance = {
  accountKey: string;
  sourceWallet: string;
  sourceLabel: string | null;
  rank: number | null;
  poolRank: number | null;
  score: string | null;
  allocationPct: string | null;
  active: boolean;
  monitorStatus: "monitored" | "history";
  openPositionCount: number;
  copiedFillCount: number;
  skippedFillCount: number;
  closedTradeCount: number;
  realizedPnlUsd: string;
  feeUsd: string;
  fundingUsd: string;
  netRealizedPnlUsd: string;
  unrealizedPnlUsd: string;
  totalPnlUsd: string;
  monitoredSeconds: number;
  monitoredHours: string;
  netRealizedPnlPerMonitoredHourUsd: string | null;
  totalPnlPerMonitoredHourUsd: string | null;
  firstMonitoredAt: string | null;
  currentMonitoringStartedAt: string | null;
  lastMonitoredAt: string | null;
  openNotionalUsd: string;
  openMarginUsd: string;
  lastFillAt: string | null;
};

/** One round trip: from the opening fill to the fill that left the position flat. */
export type PaperClosedTrade = {
  id: string;
  accountKey: string;
  sourceWallet: string;
  sourceLabel: string | null;
  sourceFillId: string;
  coin: string;
  closeType: "close" | "flip_close" | "liquidation";
  side: "long" | "short" | null;
  entryPrice: string | null;
  exitPrice: string | null;
  size: string | null;
  entryNotionalUsd: string | null;
  notionalUsd: string | null;
  leverage: string | null;
  marginUsd: string | null;
  feeUsd: string;
  fundingUsd: string;
  realizedPnlUsd: string;
  netPnlUsd: string;
  openFillCount: number;
  closeFillCount: number;
  isSourceLiquidation: boolean;
  isPaperLiquidation?: boolean;
  /** An experiment's time limit closed it, not its source. */
  isTimeLimitClose?: boolean;
  openedAt: string | null;
  closedAt: string;
  durationMs: number | null;
  createdAt: string;
};

export type PaperTradingSummaryResponse = {
  detailAccountKey?: string | null;
  recovery?: {
    depletedOrders?: number;
    unpricedBooks?: number;
    unpricedMs?: number;
    pendingExits: number;
    pendingFunding?: number;
    missingOracles?: number;
    missingRates?: number;
    pendingFundingHours?: number;
    oldestFundingAt?: string | null;
    oldestExitAt: string | null;
    oldestPendingAt: string | null;
    replayAgeSeconds: number | null;
    duplicateRate: string;
    stalledPasses: number;
  } | null;
  policy: PaperTradingPolicy;
  accounts: PaperTradingAccount[];
  allocations: PaperCopyAllocation[];
  positions: PaperPosition[];
  walletPerformance: PaperWalletPerformance[];
  recentFills: PaperCopyFill[];
  realtimeMonitoring: {
    status: "idle" | "connecting" | "connected" | "disconnected";
    desiredWallets: string[];
    monitoredWallets: string[];
    /** Sources with copies but no realtime slot whose exits the worker follows by polling. */
    exitWatchedWallets: string[];
    workerRole: string | null;
    workerInstanceId: string | null;
    updatedAt: string | null;
  };
  updatedAt: string;
  marketDataStatus: "live" | "partial" | "unavailable" | "no_open_positions";
};

export type PaperEquityPoint = {
  recordedAt: string;
  equityUsd: string;
  /** Exposure at mark and the BTC price at the snapshot; null on snapshots from before they were kept. */
  longNotionalUsd: string | null;
  shortNotionalUsd: string | null;
  btcPrice: string | null;
};

/** Sums and streaks of round trip net PnL; ratios are derived in the dashboard. */
export type PaperTradeStats = {
  tradeCount: number;
  winCount: number;
  lossCount: number;
  grossProfitUsd: string;
  grossLossUsd: string;
  netPnlUsd: string;
  bestTradeUsd: string;
  worstTradeUsd: string;
  longestWinStreak: number;
  longestLossStreak: number;
  currentStreakCount: number;
  currentStreakKind: "win" | "loss" | null;
};

/**
 * The fills of one copy policy since the account's last reset. PnL and fees are those of the
 * fills decided under the policy, so a position opened under one policy and closed under the
 * next counts for the next.
 */
export type PaperPolicySegment = {
  /** Null for fills from before policies were recorded. */
  policyFingerprint: string | null;
  engineVersion: string | null;
  appVersions: string[];
  fillCount: number;
  copiedFillCount: number;
  realizedPnlUsd: string;
  feeUsd: string;
  firstFilledAt: string;
  lastFilledAt: string;
  isCurrent: boolean;
  /**
   * Settings that differ from the current policy, "engine_version" for a code change and
   * "new_settings" for settings this policy did not record yet; null when unknown.
   */
  changedSettings: string[] | null;
};

/** Equity history and round trip statistics of one paper account since its last reset. */
export type PaperAccountPerformanceResponse = {
  attribution?: {
    at: string;
    portfolio: { equity: string | null; issue: string | null; retained: string | null; carried: string | null };
    gaps: number;
    history: Array<{ at: string; equity: string | null }>;
    policyStart: string | null;
    policyResult: { return: string | null; residual: string; equityChange: string; fees: string;
      funding: string; realized: string; unrealizedChange: string } | null;
    maxDrawdown: string | null;
    worst24h: string | null;
    underwaterSeconds: number;
    execution?: { openings: number; filled: number; rejected: number; turnover: string;
      shortfall: string | null; missingPrices: number };
  } | null;
  accountKey: string;
  startingBalanceUsd: string;
  statsStartedAt: string;
  snapshotIntervalSeconds: number;
  equityPoints: PaperEquityPoint[];
  equitySnapshotCount: number;
  peakEquityUsd: string | null;
  maxDrawdownUsd: string;
  maxDrawdownPct: string | null;
  maxDrawdownPeakAt: string | null;
  maxDrawdownTroughAt: string | null;
  tradeStats: PaperTradeStats;
  closedTrades: PaperClosedTrade[];
  policyFingerprint: string;
  policyStartedAt: string | null;
  /** Oldest first. */
  policySegments: PaperPolicySegment[];
  /** The statistics mix results of more than one copy policy. */
  policyMixed: boolean;
  updatedAt: string;
};
