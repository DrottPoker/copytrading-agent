import type { OperationStatus } from "./operation";

export type OpsCheckStatus =
  | "ok"
  | "warning"
  | "degraded"
  | "error"
  | "missing"
  | "not_configured"
  | "stale"
  | "unknown"
  | "disabled";

export type OpsDependencyStatus = {
  status: string;
  detail: string | null;
};

export type OpsDiskStats = {
  path: string;
  totalBytes: number;
  usedBytes: number;
  freeBytes: number;
  usagePct: string;
  status: OpsCheckStatus;
};

export type OpsMemoryStats = {
  swapUsedBytes?: number | null;
  totalBytes: number | null;
  availableBytes: number | null;
  usedBytes: number | null;
  usagePct: string | null;
  status: OpsCheckStatus;
};

export type OpsLoadStats = {
  load1m: string | null;
  load5m: string | null;
  load15m: string | null;
  cpuCount: number | null;
  status: OpsCheckStatus;
};

export type OpsBackupStatus = {
  directory: string;
  status: OpsCheckStatus;
  latestFile: string | null;
  latestModifiedAt: string | null;
  latestSizeBytes: number | null;
  latestAgeSeconds: number | null;
  backupCount: number;
  totalSizeBytes: number;
  staleAfterSeconds: number;
  note: string;
};

export type OpsDatabaseSummary = {
  status: OpsCheckStatus;
  databaseName: string | null;
  databaseSizeBytes: number | null;
  databaseSizePretty: string | null;
  tableCount: number | null;
  connectionTotal: number | null;
  connectionMax: number | null;
  connectionUsagePct: string | null;
  fillCount: number | null;
  largestTableName: string | null;
  largestTableSizeBytes: number | null;
  measuredAt: string | null;
  error: string | null;
};

export type OpsWorkerLoopState = {
  name: string;
  status: string;
  health: OpsCheckStatus;
  restartCount: number;
  consecutiveFailures: number;
  lastError: string | null;
  lastStartedAt: string | null;
  lastProgressAt: string | null;
  updatedAt: string | null;
};

export type OpsRealtimeQueueHealth = {
  depth: number;
  capacity: number;
  dropped: number;
  utilizationPct: string | null;
  status: OpsCheckStatus;
};

export type OpsHyperliquidRequestType = {
  type: string;
  weight: number;
};

/** One process's Hyperliquid info request weight, over complete minutes. */
export type OpsHyperliquidProcessUsage = {
  process: string;
  instanceId: string | null;
  updatedAt: string | null;
  budgetMode: string;
  budgetWeightPerMinute: number;
  weightLastMinute: number;
  weightPerMinute15m: number;
  executionWeightPerMinute15m: number;
  backgroundWeightPerMinute15m: number;
  peakWeightPerMinute60m: number;
  requests15m: number;
  executionWaitSeconds15m: number;
  backgroundWaitSeconds15m: number;
  rateLimited60m: number;
  sharedFallbacks60m?: number;
  topRequestTypes15m: OpsHyperliquidRequestType[];
};

export type OpsHyperliquidBudget = {
  status: OpsCheckStatus;
  ipWeightLimitPerMinute: number;
  sharedBudgetEnabled?: boolean;
  sharedWeightPerMinute?: number;
  executionReserveWeight?: number;
  processWeightPerMinute: number;
  totalWeightLastMinute: number;
  totalWeightPerMinute15m: number;
  rateLimited60m: number;
  processes: OpsHyperliquidProcessUsage[];
};

export type OpsWorkerHeartbeat = {
  key: string;
  role: string;
  status: OpsCheckStatus;
  updatedAt: string | null;
  ageSeconds: number | null;
  staleAfterSeconds: number;
  hostname: string | null;
  pid: number | null;
  tradingLoops: boolean;
  maintenanceLoops: boolean;
  startedAt: string | null;
  instanceId: string | null;
  capabilities: string[];
  loops: OpsWorkerLoopState[];
  realtimeQueue: OpsRealtimeQueueHealth | null;
  hyperliquidUsage?: OpsHyperliquidProcessUsage | null;
};

export type OpsDiscoverySourceHealth = {
  source: string;
  status: OpsCheckStatus;
  lastRunAt: string | null;
  lastSuccessAt: string | null;
  consecutiveFailures: number;
  lastFetchedCount: number | null;
  lastError: string | null;
};

export type OpsLiveSigner = {
  accountKey: string;
  accountStatus: string;
  status:
    | "api_wallet"
    | "main_wallet"
    | "other_wallet"
    | "wrong_account"
    | "not_registered"
    | "unavailable"
    | "unchecked";
  description: string;
  required: boolean;
  signerAddress: string | null;
  masterAddress: string | null;
  checkedAt: string | null;
  attemptedAt: string | null;
  error: string | null;
};

export type OpsServiceConfig = {
  environment: string;
  mode: string;
  paperTradingEnabled: boolean;
  liveTradingEnabled: boolean;
  workerRunInApiProcess: boolean;
  hyperliquidNetwork: string;
  activeCopyWallets: number;
  maxRealtimeWallets: number;
};

export type OpsDecisionLatency = {
  samples: number;
  invalid: number;
  p95Ms: number | null;
  p50Ms?: number | null;
  p99Ms?: number | null;
};

export type OpsCopyHealth = {
  closedSkips?: number;
  uncertainSkips?: number;
  valuationSkips?: number;
  fundingOverdue?: number;
  ledgerBlocks?: number;
  eventLimitReached?: boolean;
  realtime: OpsDecisionLatency;
  recovery: OpsDecisionLatency;
  retries: OpsDecisionLatency;
  unclassified: number;
  pendingExits: number;
  oldestExitSeconds: number | null;
  stalledSources: number;
  oldestPageSeconds: number | null;
  desiredSources: number;
  connectedSources: number;
  polledSources: number;
  uncoveredSources: number;
  subscriptionStatus: string;
  subscriptionAgeSeconds: number | null;
  reconnectReason: string | null;
  recoverySeconds: number | null;
  outageSeconds: number | null;
  lockWaiters: number;
  notes: string[];
};

export type OpsHealthResponse = {
  measuredAt: string;
  status: "ok" | "warning" | "degraded";
  service: string;
  version: string;
  config: OpsServiceConfig;
  dependencies: Record<string, OpsDependencyStatus>;
  disk: OpsDiskStats;
  memory: OpsMemoryStats;
  load: OpsLoadStats;
  backup: OpsBackupStatus;
  database: OpsDatabaseSummary;
  copyHealth?: OpsCopyHealth | null;
  workers: OpsWorkerHeartbeat[];
  operations: OperationStatus[];
  discoverySources?: OpsDiscoverySourceHealth[];
  liveSigners?: OpsLiveSigner[];
  hyperliquidBudget?: OpsHyperliquidBudget | null;
  notes: string[];
  metadata: Record<string, unknown>;
};
