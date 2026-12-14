import "server-only";

import type { AnalyticsDiscoverySourceRow, AnalyticsPeriod, AnalyticsResponse } from "@/types/analytics";
import type { LiveEventListResponse } from "@/types/event";
import type { DatabaseStatsResponse } from "@/types/database";
import type {
  DiscoveryCandidateListResponse,
  DiscoveryImportRunListResponse,
  DiscoverySourceListResponse,
} from "@/types/discovery";
import type { HealthResponse } from "@/types/health";
import type { OperationStatusListResponse } from "@/types/operation";
import type { OpsHealthResponse } from "@/types/ops";
import type { PaperTradingSummaryResponse } from "@/types/paper";
import type { TradingAccountsResponse } from "@/types/trading";
import type {
  CopyTradeListResponse,
  SourceTradeListResponse,
  Wallet,
  WalletFillListResponse,
  WalletListResponse,
  WalletOverview,
  WalletScoreDetail,
  WalletStats,
} from "@/types/wallet";

import { frontendConfig } from "./config";
import { basicAuthorizationHeader, configuredDashboardCredentials } from "./dashboard-auth";

export function getApiBaseUrl() {
  return frontendConfig.serverApiBaseUrl;
}

function getBackendAuthHeaders(): HeadersInit {
  const authorization = basicAuthorizationHeader(configuredDashboardCredentials());
  return authorization ? { Authorization: authorization } : {};
}

function backendGet(url: string) {
  const startedAt = Date.now();
  const controller = new AbortController();
  const timeoutId = setTimeout(() => {
    controller.abort();
  }, frontendConfig.serverApiTimeoutMs);

  return fetch(url, {
    cache: "no-store",
    next: { revalidate: 0 },
    headers: getBackendAuthHeaders(),
    signal: controller.signal,
  }).finally(() => {
    clearTimeout(timeoutId);
    const durationMs = Date.now() - startedAt;
    if (durationMs >= 2000) {
      console.warn(`Slow backend dashboard fetch: ${durationMs}ms ${url}`);
    }
  });
}

export async function getHealth(): Promise<HealthResponse | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/health`);

    if (!response.ok && response.status !== 503) {
      return null;
    }

    return (await response.json()) as HealthResponse;
  } catch {
    return null;
  }
}

export async function getDatabaseStats(): Promise<DatabaseStatsResponse | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/database/stats`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as DatabaseStatsResponse;
  } catch {
    return null;
  }
}

export async function getOpsHealth(): Promise<OpsHealthResponse | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/ops/health`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as OpsHealthResponse;
  } catch {
    return null;
  }
}

/** Pool and scoring analytics, with the paper sections for one account and period. */
export async function getAnalytics(
  scope: { account?: string | null; period?: AnalyticsPeriod | null } = {},
): Promise<AnalyticsResponse | null> {
  const params = new URLSearchParams();
  if (scope.account) {
    params.set("account", scope.account);
  }
  if (scope.period) {
    params.set("period", scope.period);
  }
  const query = params.size > 0 ? `?${params.toString()}` : "";
  try {
    const response = await backendGet(`${getApiBaseUrl()}/analytics${query}`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as AnalyticsResponse;
  } catch {
    return null;
  }
}

/** The discovery funnel per candidate source. */
export async function getDiscoverySourceFunnel(): Promise<AnalyticsDiscoverySourceRow[] | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/analytics/discovery-sources`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as AnalyticsDiscoverySourceRow[];
  } catch {
    return null;
  }
}

export async function getDiscoverySources(): Promise<DiscoverySourceListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/discovery/sources`);

    if (!response.ok) {
      return { items: [] };
    }

    return (await response.json()) as DiscoverySourceListResponse;
  } catch {
    return { items: [] };
  }
}

export async function getDiscoveryCandidates({
  limit = 500,
  offset = 0,
  query,
  source,
  status,
}: {
  limit?: number;
  offset?: number;
  query?: string;
  source?: string;
  status?: string;
} = {}): Promise<DiscoveryCandidateListResponse> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  if (query?.trim()) {
    params.set("q", query.trim());
  }
  if (source?.trim()) {
    params.set("source", source.trim());
  }
  if (status?.trim()) {
    params.set("status", status.trim());
  }

  try {
    const response = await backendGet(`${getApiBaseUrl()}/discovery/candidates?${params.toString()}`);

    if (!response.ok) {
      return { items: [], total: 0, limit, offset };
    }

    return (await response.json()) as DiscoveryCandidateListResponse;
  } catch {
    return { items: [], total: 0, limit, offset };
  }
}

export async function getDiscoveryRuns(limit = 25): Promise<DiscoveryImportRunListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/discovery/runs?limit=${limit}`);

    if (!response.ok) {
      return { items: [], total: 0, limit, offset: 0 };
    }

    return (await response.json()) as DiscoveryImportRunListResponse;
  } catch {
    return { items: [], total: 0, limit, offset: 0 };
  }
}

export async function getWalletOverview(): Promise<WalletOverview | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/wallets/overview`);
    return response.ok ? (await response.json()) as WalletOverview : null;
  } catch {
    return null;
  }
}

export async function getWallets({
  archived = false,
  limit,
  query,
}: { archived?: boolean; limit?: number; query?: string } = {}): Promise<WalletListResponse> {
  const params = new URLSearchParams();
  if (limit) params.set("limit", String(limit));
  if (query?.trim()) {
    params.set("q", query.trim());
  }
  if (archived) {
    params.set("archived", "true");
  }
  const queryString = params.toString();
  const url = queryString
    ? `${getApiBaseUrl()}/wallets?${queryString}`
    : `${getApiBaseUrl()}/wallets`;

  try {
    const response = await backendGet(url);

    if (!response.ok) {
      return { items: [], total: 0, limit: 0, offset: 0 };
    }

    return (await response.json()) as WalletListResponse;
  } catch {
    return { items: [], total: 0, limit: 0, offset: 0 };
  }
}

export async function getWallet(address: string): Promise<Wallet | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/wallets/${address}`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as Wallet;
  } catch {
    return null;
  }
}

export async function getWalletFills(address: string): Promise<WalletFillListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/wallets/${address}/fills?limit=100`);

    if (!response.ok) {
      return { items: [], total: 0, limit: 100, offset: 0 };
    }

    return (await response.json()) as WalletFillListResponse;
  } catch {
    return { items: [], total: 0, limit: 100, offset: 0 };
  }
}

export async function getWalletStats(address: string): Promise<WalletStats | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/wallets/${address}/stats`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as WalletStats;
  } catch {
    return null;
  }
}

export async function getWalletScoreDetail(address: string): Promise<WalletScoreDetail | null> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/scores/${address}/detail`);

    if (!response.ok) {
      return null;
    }

    return (await response.json()) as WalletScoreDetail;
  } catch {
    return null;
  }
}

export async function getWalletCopyTrades(address: string): Promise<CopyTradeListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/wallets/${address}/copy-trades?limit=100`);

    if (!response.ok) {
      return { items: [], total: 0, limit: 100, offset: 0 };
    }

    return (await response.json()) as CopyTradeListResponse;
  } catch {
    return { items: [], total: 0, limit: 100, offset: 0 };
  }
}

export async function getWalletSourceTrades(address: string): Promise<SourceTradeListResponse> {
  try {
    const response = await backendGet(
      `${getApiBaseUrl()}/wallets/${address}/source-trades?limit=5000`,
    );

    if (!response.ok) {
      return emptySourceTrades();
    }

    return (await response.json()) as SourceTradeListResponse;
  } catch {
    return emptySourceTrades();
  }
}

function emptySourceTrades(): SourceTradeListResponse {
  return {
    items: [],
    total: 0,
    limit: 5000,
    offset: 0,
    days: null,
    summary: {
      closedTradeCount: 0,
      openTradeCount: 0,
      unmatchedCloseFillCount: 0,
      preexistingOpenFillCount: 0,
      totalEntryNotionalUsd: "0",
      realizedPnlUsd: "0",
      feeUsd: "0",
      netPnlUsd: "0",
      liquidationTradeCount: 0,
      liquidationNotionalUsd: "0",
    },
    windows: [],
  };
}

export async function getLiveEvents(limit = 100): Promise<LiveEventListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/events/recent?limit=${limit}`);

    if (!response.ok) {
      return { items: [], total: 0 };
    }

    return (await response.json()) as LiveEventListResponse;
  } catch {
    return { items: [], total: 0 };
  }
}

export async function getOperationStatuses(): Promise<OperationStatusListResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/operations/status`);

    if (!response.ok) {
      return { items: [] };
    }

    return (await response.json()) as OperationStatusListResponse;
  } catch {
    return { items: [] };
  }
}

type PaperTradingSummaryOptions = {
  view?: "full" | "overview" | "research";
  account?: string | null;
  includeMarketPrices?: boolean;
  recentFillLimit?: number;
  refreshAllocations?: boolean;
};

export async function getPaperTradingSummary(
  options: PaperTradingSummaryOptions = {},
): Promise<PaperTradingSummaryResponse> {
  try {
    const url = new URL(`${getApiBaseUrl()}/paper-trading`);
    if (options.view) url.searchParams.set("view", options.view);
    if (options.account) url.searchParams.set("account", options.account);
    if (options.recentFillLimit) {
      url.searchParams.set("recent_fill_limit", String(options.recentFillLimit));
    }
    if (options.includeMarketPrices !== undefined) {
      url.searchParams.set("include_market_prices", String(options.includeMarketPrices));
    }
    if (options.refreshAllocations !== undefined) {
      url.searchParams.set("refresh_allocations", String(options.refreshAllocations));
    }
    const response = await backendGet(url.toString());

    if (!response.ok) {
      return emptyPaperTradingSummary();
    }

    return (await response.json()) as PaperTradingSummaryResponse;
  } catch {
    return emptyPaperTradingSummary();
  }
}

export async function getTradingAccounts(): Promise<TradingAccountsResponse> {
  try {
    const response = await backendGet(`${getApiBaseUrl()}/trading/accounts`);

    if (!response.ok) {
      return emptyTradingAccounts();
    }

    return (await response.json()) as TradingAccountsResponse;
  } catch {
    return emptyTradingAccounts();
  }
}

export function emptyTradingAccounts(): TradingAccountsResponse {
  return {
    accounts: [],
    liveTradingEnabled: false,
    riskLimits: {
      maxDailyLossPct: "0",
      maxWeeklyLossPct: "0",
      maxDrawdownPct: "0",
      hardStopDrawdownPct: "0",
      maxSourceLossPct: "0",
      maxOrdersPerMinute: 0,
      reconciliationMaxSnapshotAgeSeconds: 0,
      entryIntentTtlSeconds: 0,
      reduceOnlyWhenStopped: false,
    },
    // Unknown parity is never shown as in sync.
    copyParity: { engineVersion: "", gaps: [], inSync: false, reviewedEngineVersion: "" },
    positions: [],
    closedTrades: [],
    recentFills: [],
    recentOrders: [],
    recentLiveCopyDecisions: [],
    sourceMetadata: [],
    updatedAt: new Date(0).toISOString(),
  };
}

function emptyPaperTradingSummary(): PaperTradingSummaryResponse {
  return {
    policy: {
      enabled: false,
      engineVersion: "",
      fingerprint: "",
      topWalletCount: 5,
      sourceAllocationPct: "0.20",
      maxTotalAllocationPct: "1.00",
      maxSourceExposureMultiple: "3",
      maxTotalExposureMultiple: "3",
      maxNetExposureMultiple: "1.5",
      maxCoinExposureMultiple: "0.5",
      minOrderNotionalUsd: "10",
      minOrderRoundUpRatio: "0.5",
      feeRate: "0.00045",
      slippageBps: "5",
      latencyMs: 250,
      maxPriceDriftBps: "50",
      useLiveMidPrice: true,
      marketPriceCacheEnabled: true,
      marketPriceCacheStaleSeconds: 2,
    },
    accounts: [],
    allocations: [],
    positions: [],
    walletPerformance: [],
    recentFills: [],
    realtimeMonitoring: {
      status: "disconnected",
      desiredWallets: [],
      monitoredWallets: [],
      exitWatchedWallets: [],
      workerRole: null,
      workerInstanceId: null,
      updatedAt: null,
    },
    updatedAt: new Date(0).toISOString(),
    marketDataStatus: "unavailable",
  };
}
