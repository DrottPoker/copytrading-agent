"use client";

import { FlaskConical, Play, Plus, RotateCw, Square } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ResearchAccounts } from "@/components/research/ResearchAccounts";
import { ResearchNav } from "@/components/research/ResearchNav";
import { Menu, RefreshControl, TimeAgo, useConfirm, type MenuItem } from "@/components/ui/client";
import {
  Badge,
  buttonClass,
  Callout,
  EmptyState,
  PageHeader,
  Pnl,
  PnlPercent,
  Spinner,
  Stat,
  StatStrip,
  StatusDot,
} from "@/components/ui/primitives";
import { fundingDetail } from "@/lib/attention";
import { frontendConfig } from "@/lib/config";
import { cx } from "@/lib/cx";
import {
  formatDateTime,
  formatInteger,
  formatMultiple,
  formatPercent,
  formatSignedUsd,
  formatUsd,
  pluralize,
} from "@/lib/format";
import { apiRequest, errorMessage } from "@/lib/http";
import { readRememberedAccount, rememberSelectedAccount } from "@/lib/selected-account";
import {
  accountKind,
  accountSummaryFor,
  buildAccountOptions,
  buildAccountView,
} from "@/lib/trading/accounts";
import { buildLiveCopyDecisionActivities, liveCloseAllWarning } from "@/lib/trading/live";
import { parityAcknowledgement } from "@/lib/trading/parity";
import {
  buildClosedPnlSeries,
  buildEquitySeries,
  buildPerformanceTimeline,
  calculatePaperPerformance,
  calculatePerformance,
  formatNetExposure,
  marketNetExposure,
} from "@/lib/trading/performance";
import { policyChangeMarkers } from "@/lib/trading/policy";
import {
  buildLiveSourceHistory,
  buildPaperSourceHistory,
  buildSourceLabels,
  buildSourceMetadata,
  sumNumbers,
} from "@/lib/trading/sources";
import type { AccountOption, AccountSummary, AccountType, CopySourceRow, PositionRow } from "@/lib/trading/types";
import type { PaperAccountPerformanceResponse, PaperTradingSummaryResponse } from "@/types/paper";
import type { LiveCloseAllResponse, TradingAccount, TradingAccountsResponse } from "@/types/trading";

import { AccountDetailsPanel, PerformancePanel, RiskPanel } from "./AccountPanels";
import { LiveStartConfirmation } from "./LiveStartConfirmation";
import {
  CreateAccountDialog,
  DEFAULT_CREATE_DRAFT,
  draftExperiment,
  draftExperimentProblem,
  readCreateDraft,
  writeCreateDraft,
  type CreateAccountDraft,
} from "./CreateAccountDialog";
import { HistoryPanel } from "./HistoryPanel";
import { PositionsPanel } from "./PositionsPanel";
import { SourcesPanel } from "./SourcesPanel";

const REFRESH_MS = 4000;
// Equity snapshots arrive every few minutes, so performance refreshes less often than the summary.
const PERFORMANCE_REFRESH_MS = 30000;
const SUMMARY_LIMIT = 250;
const CLOSED_TRADE_LIMIT = 200;

type AccountAction = "start" | "stop" | "disable" | "close-all-and-stop" | "delete" | "reset" | "reconcile";

export function TradingWorkspace({
  accountType,
  initialAccountKey,
  initialCreate,
  initialSummary,
  initialTradingAccounts,
}: {
  accountType: AccountType;
  initialAccountKey: string | null;
  initialCreate: boolean;
  initialSummary: PaperTradingSummaryResponse;
  initialTradingAccounts: TradingAccountsResponse;
}) {
  const research = accountType === "paper";
  const emptyDraft = useMemo(() => ({ ...DEFAULT_CREATE_DRAFT, accountType }), [accountType]);
  const confirm = useConfirm();
  const [summary, setSummary] = useState(initialSummary);
  const [tradingAccounts, setTradingAccounts] = useState(initialTradingAccounts);
  const [paperPerformance, setPaperPerformance] = useState<PaperAccountPerformanceResponse | null>(null);
  const [performanceError, setPerformanceError] = useState<string | null>(null);
  const [connection, setConnection] = useState<"live" | "refreshing" | "offline">("live");
  const [lastRefreshAt, setLastRefreshAt] = useState<Date | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(
    initialAccountKey ?? (research ? initialSummary.detailAccountKey ?? null : null),
  );
  const [action, setAction] = useState<AccountAction | null>(null);
  const [closingPositionId, setClosingPositionId] = useState<string | null>(null);
  const [closingSource, setClosingSource] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [draft, setDraft] = useState<CreateAccountDraft>(emptyDraft);
  const [createError, setCreateError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [draftLoaded, setDraftLoaded] = useState(false);

  const options = useMemo(
    () => buildAccountOptions(summary, tradingAccounts).filter((option) => option.accountType === accountType),
    [accountType, summary, tradingAccounts],
  );
  const selected = useMemo(
    () => selectedKey ? options.find((option) => option.key === selectedKey) ?? null : options[0] ?? null,
    [options, selectedKey],
  );
  const selectedPaperKey = selected?.accountType === "paper" ? selected.key : null;
  const selectedPaperKeyRef = useRef(selectedPaperKey);

  // Restore the last selected account and an unfinished create form after the first render.
  useEffect(() => {
    setLastRefreshAt(new Date());
    if (!initialAccountKey) {
      const stored = readRememberedAccount(accountType);
      const available = research ? initialSummary.accounts : initialTradingAccounts.accounts.filter((a) => a.accountType === "live");
      if (stored && available.some((item) => item.key === stored)) setSelectedKey(stored);
    }
    const storedDraft = readCreateDraft(accountType);
    setDraft(initialCreate && research ? { ...storedDraft, open: true } : storedDraft);
    setDraftLoaded(true);
  }, [accountType, initialAccountKey, initialCreate, initialSummary, initialTradingAccounts, research]);

  const resolvedKey = selected?.key;
  useEffect(() => {
    if (resolvedKey && resolvedKey === selectedKey) rememberSelectedAccount(resolvedKey, accountType);
  }, [accountType, resolvedKey, selectedKey]);

  useEffect(() => {
    if (draftLoaded) writeCreateDraft(draft);
  }, [draft, draftLoaded]);

  const selectAccount = useCallback((key: string) => {
    setSelectedKey(key);
    setActionError(null);
    const url = new URL(window.location.href);
    url.searchParams.set("account", key);
    url.searchParams.delete("create");
    window.history.replaceState(null, "", url.toString());
  }, []);

  const summaryRequest = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    summaryRequest.current?.abort();
    const controller = new AbortController();
    summaryRequest.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), frontendConfig.serverApiTimeoutMs);
    setConnection("refreshing");
    try {
      const [paper, live] = await Promise.allSettled([
        apiRequest<PaperTradingSummaryResponse>("/paper-trading", {
          signal: controller.signal,
          params: {
            view: research ? "research" : undefined,
            account: selectedPaperKeyRef.current,
            recent_fill_limit: research ? SUMMARY_LIMIT : 1,
            include_market_prices: research,
          },
        }),
        research ? null : apiRequest<TradingAccountsResponse>("/trading/accounts", { signal: controller.signal }),
      ]);
      if (summaryRequest.current !== controller) return;
      if (paper.status === "fulfilled") setSummary(paper.value);
      if (live.status === "fulfilled" && live.value) setTradingAccounts(live.value);
      if (paper.status === "rejected" || live.status === "rejected") {
        setConnection("offline");
        return;
      }
      setLastRefreshAt(new Date());
      setConnection("live");
    } finally {
      window.clearTimeout(timeout);
      if (summaryRequest.current === controller) summaryRequest.current = null;
    }
  }, [research]);

  const detailsPending = Boolean(
    selectedPaperKey && summary.detailAccountKey && summary.detailAccountKey !== selectedPaperKey,
  );

  useEffect(() => {
    const switched = selectedPaperKeyRef.current !== selectedPaperKey;
    selectedPaperKeyRef.current = selectedPaperKey;
    // The server sends open positions without waiting for exchange quotes.
    if (selectedPaperKey && (switched || initialSummary.positions.length)) void refresh();
    const intervalId = window.setInterval(() => {
      if (document.visibilityState === "visible" && !summaryRequest.current) void refresh();
    }, REFRESH_MS);
    return () => {
      window.clearInterval(intervalId);
      summaryRequest.current?.abort();
      summaryRequest.current = null;
    };
  }, [initialSummary, refresh, selectedPaperKey]);

  const performanceRequest = useRef<AbortController | null>(null);

  /** Loads equity history and round trips of the selected paper account; answers for another account are dropped. */
  const refreshPerformance = useCallback(async () => {
    const key = selectedPaperKeyRef.current;
    if (!key) {
      return;
    }
    performanceRequest.current?.abort();
    const controller = new AbortController();
    performanceRequest.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), frontendConfig.serverApiTimeoutMs);
    try {
      const payload = await apiRequest<PaperAccountPerformanceResponse>(
        `/paper-trading/accounts/${encodeURIComponent(key)}/performance`,
        {
          fallback: "Performance could not be loaded",
          params: { closed_trade_limit: CLOSED_TRADE_LIMIT },
          signal: controller.signal,
        },
      );
      if (selectedPaperKeyRef.current === key && performanceRequest.current === controller) {
        setPaperPerformance(payload);
        setPerformanceError(null);
      }
    } catch (error) {
      if (selectedPaperKeyRef.current === key && performanceRequest.current === controller) {
        setPerformanceError(errorMessage(error, "Performance could not be loaded."));
      }
    } finally {
      window.clearTimeout(timeout);
      if (performanceRequest.current === controller) performanceRequest.current = null;
    }
  }, []);

  useEffect(() => {
    if (!selectedPaperKey) {
      return;
    }
    setPerformanceError(null);
    void refreshPerformance();
    const intervalId = window.setInterval(() => {
      if (document.visibilityState === "visible" && !performanceRequest.current) {
        void refreshPerformance();
      }
    }, PERFORMANCE_REFRESH_MS);
    return () => {
      window.clearInterval(intervalId);
      performanceRequest.current?.abort();
      performanceRequest.current = null;
    };
  }, [refreshPerformance, selectedPaperKey]);

  /** Runs a mutation, applies a returned paper summary directly, and refreshes everything else. */
  const mutate = useCallback(
    async (
      path: string,
      method: "POST" | "DELETE",
      fallback: string,
      returnsPaperSummary: boolean,
      body?: unknown,
    ) => {
      const prefix = research ? "/paper-trading/" : "/trading/";
      if (!path.startsWith(prefix)) throw new Error("Action unavailable in this workspace.");
      const payload = await apiRequest<unknown>(path, { body, fallback, method });
      if (returnsPaperSummary && payload) {
        setSummary(payload as PaperTradingSummaryResponse);
        setLastRefreshAt(new Date());
      }
      await Promise.all([refresh(), refreshPerformance()]);
      return payload;
    },
    [refresh, refreshPerformance, research],
  );

  const runAccountAction = useCallback(
    async (option: AccountOption, kind: AccountAction) => {
      if (action) {
        return;
      }
      const isPaper = option.accountType === "paper";
      const base = isPaper ? "/paper-trading/accounts" : "/trading/accounts";
      const key = encodeURIComponent(option.key);
      // The differences from paper shown in the start dialog are the ones the start accepts.
      const parity = tradingAccounts.copyParity;
      const confirmations: Partial<Record<AccountAction, Parameters<typeof confirm>[0]>> = {
        "close-all-and-stop": {
          body: isPaper
            ? "All open paper positions are closed at the current market price and the account stops copying."
            : "Real market orders close every open position on Hyperliquid, then the account stops copying.",
          confirmLabel: "Close all and stop",
          title: `Close all positions in ${option.label}?`,
          tone: "danger",
        },
        delete: {
          body: isPaper
            ? "Archive this stopped paper account. Its identity, ledger and trading history will be kept."
            : "The live account is archived. Its trading history is kept.",
          confirmLabel: "Archive account",
          title: `Archive ${option.label}?`,
          tone: "danger",
        },
        reset: {
          body: `The cash balance goes back to ${formatUsd(option.paper?.startingBalanceUsd)}. Open positions and the fill history stay.`,
          confirmLabel: "Reset balance",
          title: `Reset ${option.label}?`,
          tone: "danger",
        },
        start: isPaper
          ? option.paper.exitOnlyAt
            ? {
                body: "New entries are copied again. Each breached loss limit measures from now, the other limits keep measuring. Trades the sources opened while entries were stopped are not entered.",
                confirmLabel: "Resume trading",
                title: `Resume trading in ${option.label}?`,
              }
            : undefined
          : {
              body: <LiveStartConfirmation parity={parity} />,
              confirmLabel: parity.inSync ? "Start live trading" : "Accept differences and start",
              title: `Start live trading in ${option.label}?`,
              tone: "danger",
            },
      };
      const request = confirmations[kind];
      if (request && !(await confirm(request))) {
        return;
      }

      setAction(kind);
      setActionError(null);
      try {
        if (kind === "delete") {
          await mutate(`${base}/${key}`, "DELETE", "Archive account failed", false);
          setSelectedKey(null);
          const url = new URL(window.location.href);
          url.searchParams.delete("account");
          window.history.replaceState(null, "", url.toString());
        } else if (kind === "reconcile") {
          await mutate(`/trading/accounts/${key}/reconcile`, "POST", "Reconcile account failed", false);
        } else {
          const body =
            kind === "start" && !isPaper ? { acknowledgedParityGaps: parityAcknowledgement(parity) } : undefined;
          const payload = await mutate(`${base}/${key}/${kind}`, "POST", `${actionTitle(kind)} failed`, isPaper, body);
          if (kind === "close-all-and-stop" && !isPaper) {
            setActionError(liveCloseAllWarning(payload as LiveCloseAllResponse | undefined));
          }
        }
      } catch (error) {
        setActionError(errorMessage(error, `${actionTitle(kind)} failed.`));
        await refresh();
      } finally {
        setAction(null);
      }
    },
    [action, confirm, mutate, refresh, tradingAccounts.copyParity],
  );

  const closePosition = useCallback(
    async (position: PositionRow) => {
      if (closingPositionId) {
        return;
      }
      const live = position.accountType === "live";
      const confirmed = await confirm({
        body: live
          ? "A real reduce-only market order closes this position on Hyperliquid."
          : "The paper position closes at the current market price.",
        confirmLabel: "Close position",
        title: `Close ${position.coin} ${position.side}?`,
        tone: "danger",
      });
      if (!confirmed) {
        return;
      }
      setClosingPositionId(position.id);
      setActionError(null);
      try {
        await mutate(
          live ? `/trading/positions/${position.id}/close` : `/paper-trading/positions/${position.id}/close`,
          "POST",
          "Manual close failed",
          !live,
        );
      } catch (error) {
        setActionError(errorMessage(error, "Manual close failed."));
      } finally {
        setClosingPositionId(null);
      }
    },
    [closingPositionId, confirm, mutate],
  );

  const closeSource = useCallback(
    async (source: CopySourceRow) => {
      if (closingSource) {
        return;
      }
      const confirmed = await confirm({
        body: `Closes ${pluralize(source.openPaperPositionCount, "open paper position")} copied from this wallet, in every paper account.`,
        confirmLabel: "Close positions",
        title: `Close all positions from ${source.sourceLabel ?? "this source"}?`,
        tone: "danger",
      });
      if (!confirmed) {
        return;
      }
      setClosingSource(source.sourceWallet);
      setActionError(null);
      try {
        await mutate(
          `/paper-trading/sources/${encodeURIComponent(source.sourceWallet)}/close`,
          "POST",
          "Source close failed",
          true,
        );
      } catch (error) {
        setActionError(errorMessage(error, "Source close failed."));
      } finally {
        setClosingSource(null);
      }
    },
    [closingSource, confirm, mutate],
  );

  const createAccount = useCallback(async () => {
    if (creating || draft.accountType !== accountType) {
      return;
    }
    const balance = Number(draft.startingBalance);
    if (draft.accountType === "paper" && (!Number.isFinite(balance) || balance <= 0)) {
      setCreateError("Enter a starting balance greater than 0.");
      return;
    }
    if (draft.accountType === "live" && !draft.liveLabel.trim()) {
      setCreateError("Enter a name for the account.");
      return;
    }
    const experimentProblem = draftExperimentProblem(draft);
    if (experimentProblem) {
      setCreateError(experimentProblem);
      return;
    }
    setCreating(true);
    setCreateError(null);
    try {
      if (draft.accountType === "paper") {
        const previous = new Set(summary.accounts.map((account) => account.key));
        const payload = await apiRequest<PaperTradingSummaryResponse>("/paper-trading/accounts", {
          body: {
            accountType: "paper",
            experiment: draftExperiment(draft),
            startingBalanceUsd: draft.startingBalance,
          },
          fallback: "Create account failed",
          method: "POST",
        });
        setSummary(payload);
        const created = payload.accounts.find((account) => !previous.has(account.key)) ?? payload.accounts.at(-1);
        if (created) {
          selectAccount(created.key);
        }
      } else {
        const created = await apiRequest<TradingAccount>("/trading/accounts/live", {
          body: {
            label: draft.liveLabel.trim(),
            status: "disabled",
            vaultAddress: draft.liveVaultAddress.trim() || null,
            walletAddress: draft.liveWalletAddress.trim() || null,
          },
          fallback: "Create account failed",
          method: "POST",
        });
        selectAccount(created.key);
      }
      setDraft(emptyDraft);
      await refresh();
    } catch (error) {
      setCreateError(errorMessage(error, "Create account failed."));
    } finally {
      setCreating(false);
    }
  }, [accountType, creating, draft, emptyDraft, refresh, selectAccount, summary.accounts]);

  const performance = paperPerformance?.accountKey === selectedPaperKey ? paperPerformance : null;
  const view = useMemo(
    () => (selected ? buildAccountView(summary, tradingAccounts, selected, performance) : null),
    [performance, selected, summary, tradingAccounts],
  );
  const timeline = useMemo(() => buildPerformanceTimeline(view?.closedTrades ?? []), [view]);
  const equitySeries = useMemo(
    () =>
      performance && view
        ? buildEquitySeries(performance, view.summary.equityUsd === null ? null : { at: summary.updatedAt, equityUsd: view.summary.equityUsd })
        : null,
    [performance, summary.updatedAt, view],
  );
  const analytics = useMemo(
    () =>
      performance && view && view.summary.equityUsd !== null && view.summary.totalPnlUsd !== null
        ? calculatePaperPerformance(performance, {
            currentEquityUsd: view.summary.equityUsd,
            totalPnlUsd: view.summary.totalPnlUsd,
          })
        : calculatePerformance(timeline),
    [performance, timeline, view],
  );
  // The closed trade level and the policy changes the equity chart draws; paper accounts only.
  const closedPnl = useMemo(
    () =>
      performance
        ? buildClosedPnlSeries(timeline, { closedNetUsd: analytics.netPnlUsd, tradeCount: analytics.tradeCount })
        : null,
    [analytics.netPnlUsd, analytics.tradeCount, performance, timeline],
  );
  const policyMarkers = useMemo(() => (performance ? policyChangeMarkers(performance) : []), [performance]);
  const decisions = useMemo(
    () =>
      selected?.accountType === "live"
        ? buildLiveCopyDecisionActivities(
            tradingAccounts.recentLiveCopyDecisions.filter((decision) => decision.accountKey === selected.key),
            buildSourceLabels(summary, tradingAccounts),
          )
        : [],
    [selected, summary, tradingAccounts],
  );
  const sourceHistory = useMemo(() => {
    if (!selected) {
      return [];
    }
    if (selected.accountType === "paper") {
      return buildPaperSourceHistory(summary.walletPerformance, selected.key);
    }
    return buildLiveSourceHistory({
      fills: tradingAccounts.recentFills.filter((fill) => fill.accountKey === selected.key),
      metadata: buildSourceMetadata(summary, tradingAccounts),
      orders: tradingAccounts.recentOrders.filter((order) => order.accountKey === selected.key),
      positions: tradingAccounts.positions.filter((position) => position.accountKey === selected.key),
      realtimeMonitoring: summary.realtimeMonitoring,
    });
  }, [selected, summary, tradingAccounts]);
  const summaries = useMemo(
    () => research ? [] : options.map((option) => accountSummaryFor(option, tradingAccounts)),
    [options, research, tradingAccounts],
  );
  const paperAllocationUsd =
    selected?.accountType === "paper" && selected.paper.equityUsd !== null
      ? sumNumbers(
          summary.allocations
            .filter((allocation) => allocation.accountKey === selected.key)
            .map((allocation) => allocation.allocationUsd),
        )
      : null;
  const attribution = selected?.accountType === "paper" ? performance?.attribution : null;

  const updatedAt = research ? summary.updatedAt : tradingAccounts.updatedAt;

  return (
    <>
      <PageHeader
        title={research ? "Forskning" : "Trading"}
        description={research
          ? "Compare paper accounts and experiments with simulated capital."
          : "Live accounts only. Starting an account allows real orders on Hyperliquid."}
        actions={
          <>
            {connection === "offline" ? <StatusDot tone="negative" label="Connection lost, retrying" /> : null}
            <RefreshControl
              isRefreshing={connection === "refreshing"}
              onRefresh={refresh}
              updatedAt={lastRefreshAt ?? updatedAt}
            />
            <button
              type="button"
              className={buttonClass({ size: "sm" })}
              onClick={() => {
                setCreateError(null);
                setDraft({ ...emptyDraft, open: true });
              }}
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              {research ? "New paper account" : "New live account"}
            </button>
            {research ? (
              <button
                type="button"
                className={buttonClass({ size: "sm", variant: "primary" })}
                onClick={() => {
                  setCreateError(null);
                  setDraft({ ...emptyDraft, copyRules: "experiment", open: true });
                }}
              >
                <FlaskConical className="size-3.5" aria-hidden="true" />
                New experiment
              </button>
            ) : null}
          </>
        }
      />

      {research ? <ResearchNav active="accounts" /> : null}
      {research && summary.recovery?.pendingFunding ? (
        <Callout tone="warning" title="Paper funding is incomplete">
          {fundingDetail(summary.recovery)} Results may change after settlement.
        </Callout>
      ) : null}

      <CreateAccountDialog
        draft={draft}
        error={createError}
        isSubmitting={creating}
        liveTradingEnabled={tradingAccounts.liveTradingEnabled}
        onChange={(patch) => setDraft((current) => ({ ...current, ...patch, accountType }))}
        onClose={() => {
          if (!creating) {
            setDraft((current) => ({ ...current, open: false }));
            setCreateError(null);
            const url = new URL(window.location.href);
            if (url.searchParams.has("create")) {
              url.searchParams.delete("create");
              window.history.replaceState(null, "", url.toString());
            }
          }
        }}
        onSubmit={() => void createAccount()}
      />

      {options.length > 0 ? (
        research ? (
          <ResearchAccounts accounts={summary.accounts} onSelect={selectAccount} selectedKey={selected?.key ?? null} />
        ) : (
          <AccountSwitcher onSelect={selectAccount} selectedKey={selected?.key ?? null} summaries={summaries} />
        )
      ) : null}

      {!selected || !view ? (
        <section className="rounded-lg border border-line bg-surface">
          <EmptyState title={options.length ? "Account unavailable" : research ? "No paper accounts" : "No live accounts"}>
            {options.length
              ? "Select an available account to continue."
              : research
                ? "Create a paper account to test the standard copy rules or choose an experiment."
                : "Create a live account to connect a wallet. New accounts start disabled."}
          </EmptyState>
        </section>
      ) : (
        <>
          {actionError ? <Callout tone="negative" title="The action failed">{actionError}</Callout> : null}

          <AccountHeader
            action={action}
            liveTradingEnabled={tradingAccounts.liveTradingEnabled}
            onAction={(kind) => void runAccountAction(selected, kind)}
            option={selected}
            positionCount={view.positions.length}
            summary={view.summary}
          />

          {view.notices.map((notice) => (
            <Callout key={notice.title} tone={notice.tone} title={notice.title}>
              {notice.detail}
            </Callout>
          ))}

          <StatStrip className="2xl:grid-cols-8">
            <Stat
              label="Equity"
              hint="Account value including unrealized PnL"
              value={formatUsd(view.summary.equityUsd)}
              sub={
                selected.accountType === "paper"
                  ? `started at ${formatUsd(selected.paper.startingBalanceUsd)}`
                  : `tradable ${formatUsd(selected.live.tradableEquityUsd)}`
              }
            />
            <Stat
              label="Total PnL"
              hint="Realized PnL minus fees, plus funding and unrealized PnL"
              value={<Pnl value={view.summary.totalPnlUsd} />}
              sub={
                <span title={view.summary.returnLabel}>
                  <PnlPercent value={view.summary.returnPct} /> return
                </span>
              }
            />
            <Stat
              label="Realized, net"
              value={<Pnl value={view.summary.netRealizedPnlUsd} />}
              sub={`fees ${formatUsd(view.summary.feeUsd)}, funding ${formatSignedUsd(view.summary.fundingUsd)}`}
              hint="Closed PnL after fees and funding"
            />
            <Stat
              label="Unrealized"
              value={<Pnl value={view.summary.unrealizedPnlUsd} />}
              sub={pluralize(view.summary.openPositionCount, "open position")}
            />
            <Stat
              label="Exposure"
              hint="Notional value of open positions, with long minus short as a share of equity"
              value={formatUsd(view.summary.openNotionalUsd)}
              sub={
                view.summary.equityUsd !== null && view.summary.equityUsd > 0
                  ? `${formatPercent(view.summary.openNotionalUsd / view.summary.equityUsd)} of equity, net ${formatNetExposure(
                      marketNetExposure(view.marketRows, view.summary.equityUsd),
                    ).toLowerCase()}`
                  : "-"
              }
            />
            <Stat
              label="Margin in use"
              value={formatUsd(view.summary.openMarginUsd)}
              sub={
                selected.accountType === "paper"
                  ? paperAllocationUsd === null ? "missing marks" : paperAllocationUsd > 0
                    ? `${formatPercent(view.summary.openMarginUsd / paperAllocationUsd, { decimals: 0 })} of allocations`
                    : "no allocations"
                  : view.summary.openMarginUsd > 0
                    ? `${formatMultiple(view.summary.openNotionalUsd / view.summary.openMarginUsd)} average leverage`
                    : "no open margin"
              }
            />
            <Stat
              label="Win rate"
              value={formatPercent(analytics.winRate)}
              tone={analytics.winRate === null ? "neutral" : analytics.winRate >= 0.5 ? "positive" : "warning"}
              sub={`of ${formatInteger(analytics.tradeCount)} closed trades`}
            />
            {selected.accountType === "live" ? (
              <ReconcileStat
                account={selected.live}
                busy={action === "reconcile"}
                onReconcile={() => void runAccountAction(selected, "reconcile")}
              />
            ) : (
              <Stat
                label="Profit factor"
                hint="Gross profit divided by gross loss of the closed trades since the last reset"
                value={formatMultiple(analytics.profitFactor)}
                sub={`${formatSignedUsd(analytics.expectancyUsd)} per trade`}
              />
            )}
          </StatStrip>

          <div className="grid gap-4 xl:grid-cols-[minmax(0,1.65fr)_minmax(20rem,1fr)]">
            <PerformancePanel
              analytics={analytics}
              closedPnl={selected.accountType === "paper" ? closedPnl : null}
              equity={selected.accountType === "paper" ? (equitySeries ?? []) : null}
              markers={selected.accountType === "paper" ? policyMarkers : []}
              error={selected.accountType === "paper" ? performanceError : null}
              meta={
                selected.accountType === "paper"
                  ? performance
                    ? `${pluralize(analytics.tradeCount, "closed trade")} since ${formatDateTime(performance.statsStartedAt)}`
                    : performanceError
                      ? "Not loaded"
                      : "Loading"
                  : `${formatInteger(analytics.tradeCount)} closed trades loaded`
              }
              points={timeline}
            />
            <RiskPanel view={view} />
          </div>

          {attribution ? (
            <section className="rounded-lg border border-line p-4" aria-label="Portfolio attribution">
              <h3 className="text-sm font-semibold">Portfolio at {formatDateTime(attribution.at)}</h3>
              <p className="mt-1 text-xs text-fg-2">
                {attribution.portfolio.issue ?? "Marked equity"} · {attribution.gaps} observation gaps
                {attribution.policyStart ? ` · Current policy since ${formatDateTime(attribution.policyStart)}` : " · Policy baseline unavailable"}
              </p>
              <div className="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
                <Stat label="Marked equity" value={formatUsd(attribution.portfolio.equity)} sub={`${formatUsd(attribution.portfolio.retained)} retained exposure`} />
                <Stat label="Policy return" value={formatPercent(attribution.policyResult?.return)} sub={`${formatUsd(attribution.portfolio.carried)} carried exposure`} />
                <Stat label="Worst 24 hours" value={formatPercent(attribution.worst24h)} sub={`${formatPercent(attribution.maxDrawdown)} peak drawdown`} />
                <Stat label="Time below peak" value={`${(attribution.underwaterSeconds / 3600).toFixed(1)} h`} sub="Observed intervals" />
              </div>
              {attribution.policyResult ? (
                <p className="mt-3 text-xs tabular-nums text-fg-2">
                  Since switch · Realized {formatUsd(attribution.policyResult.realized)} · Open PnL change {formatUsd(attribution.policyResult.unrealizedChange)}
                  {" · "}Fees {formatUsd(attribution.policyResult.fees)} · Funding {formatUsd(attribution.policyResult.funding)}
                  {" · "}Unexplained {formatUsd(attribution.policyResult.residual)}
                </p>
              ) : null}
              {attribution.execution ? (
                <p className="mt-2 text-xs tabular-nums text-fg-2">
                  Since reset · {attribution.execution.filled} of {attribution.execution.openings} openings filled · {attribution.execution.rejected} rejected
                  {" · "}Turnover {formatUsd(attribution.execution.turnover)} · Execution shortfall {formatUsd(attribution.execution.shortfall)}
                  {" · "}{attribution.execution.missingPrices} without price comparison
                </p>
              ) : null}
              <details className="mt-3 text-xs">
                <summary className="cursor-pointer">Recent portfolio marks</summary>
                <div className="mt-2 max-h-56 overflow-y-auto">
                  <table className="w-full">
                    <thead>
                      <tr><th>Observation</th><th className="num">Equity</th><th>Coverage</th></tr>
                    </thead>
                    <tbody>
                      {attribution.history.slice().reverse().map((sample, index) => (
                        <tr key={`${sample.at}-${index}`}>
                          <td>{formatDateTime(sample.at)}</td>
                          <td className="num">{formatUsd(sample.equity)}</td>
                          <td>{sample.equity === null ? "Incomplete" : "Priced"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            </section>
          ) : null}
          <PositionsPanel
            closingAll={action === "close-all-and-stop"}
            closingId={closingPositionId}
            onClose={(position) => void closePosition(position)}
            onCloseAll={() => void runAccountAction(selected, "close-all-and-stop")}
            positions={view.positions}
            stopsTrading={accountRunning(selected)}
            busy={action !== null || closingPositionId !== null}
          />

          {detailsPending ? (
            <div role="status" className="flex items-center gap-2 rounded-xl border border-line bg-surface p-4 text-sm text-fg-2">
              <Spinner />
              {connection === "offline" ? "Account details unavailable, retrying" : "Loading copy sources and history"}
            </div>
          ) : (
            <>
              <SourcesPanel
                accountType={view.accountType}
                closingSource={closingSource}
                onCloseSource={(source) => void closeSource(source)}
                sources={view.sources}
              />

              <HistoryPanel
                accountKey={view.accountKey}
                accountType={view.accountType}
                cashFlowsVersion={view.cashFlowsVersion}
                closedTradeTotal={performance?.tradeStats.tradeCount}
                closedTrades={view.closedTrades}
                decisions={decisions}
                executions={view.executions}
                sourceHistory={sourceHistory}
              />
            </>
          )}

          <AccountDetailsPanel
            allocationUsd={paperAllocationUsd}
            lastRefreshAt={lastRefreshAt}
            liveTradingEnabled={tradingAccounts.liveTradingEnabled}
            option={selected}
            policy={summary.policy}
            riskLimits={tradingAccounts.riskLimits}
            view={view}
          />
        </>
      )}
    </>
  );
}

function AccountSwitcher({
  onSelect,
  selectedKey,
  summaries,
}: {
  onSelect: (key: string) => void;
  selectedKey: string | null;
  summaries: AccountSummary[];
}) {
  return (
    <div role="tablist" aria-label="Accounts" className="flex gap-2 overflow-x-auto pb-0.5">
      {summaries.map((account) => {
        const active = account.key === selectedKey;
        const kind = accountKind(account);
        return (
          <button
            key={account.key}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onSelect(account.key)}
            className={cx(
              "min-w-[12.5rem] shrink-0 rounded-lg border px-3 py-2 text-left transition-colors",
              active ? "border-info bg-info/5" : "border-line bg-surface hover:border-line-strong",
            )}
          >
            <span className="flex items-center gap-2">
              <span className="truncate text-sm font-medium">{account.label}</span>
              <Badge tone={kind.tone}>{kind.label}</Badge>
            </span>
            <span className="mt-1 flex items-center justify-between gap-3 text-xs">
              <StatusDot tone={account.stateTone} label={<span className="text-fg-3">{account.stateLabel}</span>} />
              <span className="tabular-nums">
                {formatUsd(account.equityUsd)} <Pnl value={account.totalPnlUsd} className="ml-1" />
              </span>
            </span>
          </button>
        );
      })}
    </div>
  );
}

function AccountHeader({
  action,
  liveTradingEnabled,
  onAction,
  option,
  positionCount,
  summary,
}: {
  action: AccountAction | null;
  liveTradingEnabled: boolean;
  onAction: (kind: AccountAction) => void;
  option: AccountOption;
  positionCount: number;
  summary: AccountSummary;
}) {
  const isPaper = option.accountType === "paper";
  const running = accountRunning(option);
  const exitOnlyLive = !isPaper && option.live.status === "exit_only";
  // A loss limit stopped or paused entries while the account is still switched on.
  const cashBlocked = isPaper && Boolean(option.paper.ledgerBlockedAt);
  const exitOnlyPaper = isPaper && running && !cashBlocked && Boolean(option.paper.exitOnlyAt);
  const archivable = isPaper ? !running && positionCount === 0 : option.live.status === "disabled";
  const busy = action !== null;
  const spinner = (kind: AccountAction) => (action === kind ? <Spinner /> : null);

  const menuItems: MenuItem[] = [
    ...(!running && !exitOnlyLive && positionCount > 0
      ? [{ danger: true, label: "Close all positions", onSelect: () => onAction("close-all-and-stop") }]
      : []),
    ...(isPaper ? [{ label: "Reset balance", onSelect: () => onAction("reset") }] : []),
    ...(!isPaper ? [{ label: "Reconcile with exchange now", onSelect: () => onAction("reconcile") }] : []),
    {
      danger: true,
      disabled: !archivable,
      hint: archivable
        ? undefined
        : isPaper
          ? "Stop the account and close all positions first."
          : "Disable the live account after a fresh flat reconciliation before archiving it.",
      label: "Archive account",
      onSelect: () => onAction("delete"),
    },
  ];

  return (
    <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <h2 className="text-base font-semibold">{option.label}</h2>
          <Badge tone={accountKind(summary).tone}>{accountKind(summary).label}</Badge>
          <StatusDot
            tone={summary.stateTone}
            pulse={summary.state === "trading"}
            label={<span className="text-sm text-fg-2">{summary.stateLabel}</span>}
          />
        </div>
        {summary.stateDetail ? <p className="text-xs text-fg-3">{summary.stateDetail}</p> : null}
      </div>
      <div className="flex shrink-0 flex-wrap items-center gap-2">
        {exitOnlyLive ? (
          <>
            <button
              type="button"
              className={buttonClass({ size: "sm" })}
              disabled={busy}
              onClick={() => onAction("disable")}
              title="Reconcile the exchange account and disable it only when it is flat"
            >
              {spinner("disable") ?? <Square className="h-3 w-3" aria-hidden="true" />}
              Verify flat and disable
            </button>
            <button
              type="button"
              className={buttonClass({ size: "sm", variant: "danger" })}
              disabled={busy}
              onClick={() => onAction("close-all-and-stop")}
            >
              {spinner("close-all-and-stop")}
              Close all
            </button>
          </>
        ) : running ? (
          <>
            {exitOnlyPaper ? (
              <button
                type="button"
                className={buttonClass({ size: "sm", variant: "primary" })}
                disabled={busy}
                onClick={() => onAction("start")}
                title="Take new entries again and measure the loss limits from now"
              >
                {spinner("start") ?? <Play className="h-3 w-3" aria-hidden="true" />}
                Resume trading
              </button>
            ) : null}
            <button
              type="button"
              className={buttonClass({ size: "sm" })}
              disabled={busy}
              onClick={() => onAction("stop")}
            >
              {spinner("stop") ?? <Square className="h-3 w-3" aria-hidden="true" />}
              Stop trading
            </button>
            <button
              type="button"
              className={buttonClass({ size: "sm", variant: "danger" })}
              disabled={busy}
              onClick={() => onAction("close-all-and-stop")}
            >
              {spinner("close-all-and-stop")}
              Close all and stop
            </button>
          </>
        ) : (
          <button
            type="button"
            className={buttonClass({ size: "sm", variant: "primary" })}
            disabled={busy || cashBlocked || (!isPaper && !liveTradingEnabled)}
            onClick={() => onAction("start")}
            title={cashBlocked
              ? "Reconcile the cash discrepancy before starting this account"
              : !isPaper && !liveTradingEnabled
                ? "Set LIVE_TRADING_ENABLED=true before starting a live account"
                : undefined}
          >
            {spinner("start") ?? <Play className="h-3 w-3" aria-hidden="true" />}
            Start trading
          </button>
        )}
        <Menu items={menuItems} label="More account actions" />
      </div>
    </div>
  );
}

function ReconcileStat({
  account,
  busy,
  onReconcile,
}: {
  account: TradingAccount;
  busy: boolean;
  onReconcile: () => void;
}) {
  const status = account.reconciliationStatus;
  const tone = status === "complete" ? "positive" : status === "failed" ? "negative" : "warning";
  return (
    <Stat
      label="Exchange sync"
      hint="Our records compared with the exchange account"
      tone={tone}
      value={status === "complete" ? "In sync" : status === "never" ? "Pending" : status === "failed" ? "Failed" : "Partial"}
      sub={
        account.incompleteReconciliationComponents.length > 0
          ? `${account.incompleteReconciliationComponents.join(", ")} incomplete`
          : (
              <>
                checked <TimeAgo value={account.reconciliationAttemptedAt ?? account.lastReconciledAt} fallback="never" />
              </>
            )
      }
      action={
        <button
          type="button"
          onClick={onReconcile}
          disabled={busy}
          aria-label="Reconcile live account"
          title="Reconcile with the exchange now"
          className="rounded p-0.5 text-fg-3 hover:bg-surface-3 hover:text-fg disabled:opacity-50"
        >
          <RotateCw className={cx("h-3.5 w-3.5", busy && "animate-spin")} aria-hidden="true" />
        </button>
      }
    />
  );
}

function accountRunning(option: AccountOption) {
  return option.accountType === "paper" ? option.paper.enabled : option.live.status === "enabled";
}

function actionTitle(kind: AccountAction) {
  const titles: Record<AccountAction, string> = {
    "close-all-and-stop": "Close all and stop",
    delete: "Archive account",
    disable: "Disable account",
    reconcile: "Reconcile account",
    reset: "Reset balance",
    start: "Start trading",
    stop: "Stop trading",
  };
  return titles[kind];
}
