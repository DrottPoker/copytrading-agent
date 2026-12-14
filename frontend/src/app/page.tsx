import { ArrowRight, ChartNoAxesColumn, ChevronRight, ListFilter, Radar, Radio, Wallet as WalletIcon } from "lucide-react";
import Link from "next/link";
import { Suspense } from "react";

import { JobsPanel } from "@/components/JobsPanel";
import { RefreshControl, TimeAgo } from "@/components/ui/client";
import {
  Badge,
  Callout,
  EmptyState,
  LinkButton,
  Meter,
  PageHeader,
  Panel,
  Pnl,
  PnlPercent,
  scoreTone,
  StatusDot,
  Usd,
} from "@/components/ui/primitives";
import { toneText } from "@/components/ui/tone";
import {
  getDiscoverySourceFunnel,
  getLiveEvents,
  getOperationStatuses,
  getOpsHealth,
  getPaperTradingSummary,
  getTradingAccounts,
  getWalletOverview,
  getWallets,
} from "@/lib/api";
import { buildAttentionItems } from "@/lib/attention";
import { cx } from "@/lib/cx";
import { eventKey, eventTone, eventTypeLabel } from "@/lib/events";
import { decimal, formatInteger, formatPercent, formatScore, formatTime, pluralize } from "@/lib/format";
import { accountKind, accountSummaryFor, buildAccountOptions } from "@/lib/trading/accounts";
import type { AccountSummary } from "@/lib/trading/types";
import type { Wallet } from "@/types/wallet";

export const dynamic = "force-dynamic";

async function loadAccounts(
  valuation: ReturnType<typeof getPaperTradingSummary>,
  tradingAccounts: Awaited<ReturnType<typeof getTradingAccounts>>,
) {
  const summary = await valuation;
  const accounts = buildAccountOptions(summary, tradingAccounts).map((option) =>
    accountSummaryFor(option, tradingAccounts),
  );
  return { accounts, summary, tradingAccounts };
}

type AccountData = ReturnType<typeof loadAccounts>;

export default async function OverviewPage() {
  // Start valuation now, but let monitoring and activity render while marks arrive.
  const valuation = getPaperTradingSummary({ view: "overview" });
  const [ops, wallets, discoverySources, stats, events, operations, tradingAccounts] = await Promise.all([
    getOpsHealth(),
    getWallets({ limit: 8 }),
    getDiscoverySourceFunnel(),
    getWalletOverview(),
    getLiveEvents(12),
    getOperationStatuses(),
    getTradingAccounts(),
  ]);
  const data = loadAccounts(valuation, tradingAccounts);
  const topWallets = wallets.items.filter((wallet) => wallet.score);
  const discovery = (discoverySources ?? []).reduce(
    (totals, row) => ({
      candidates: totals.candidates + row.total,
      passed: totals.passed + row.accepted + row.promoted,
      promoted: totals.promoted + row.promoted,
      sources: totals.sources + 1,
    }),
    { candidates: 0, passed: 0, promoted: 0, sources: 0 },
  );
  const copySources = new Set(
    stats ? [...stats.desiredWallets, ...stats.monitoredWallets].map((wallet) => wallet.toLowerCase()) : [],
  );

  return (
    <>
      <PageHeader
        title="Overview"
        description={
          <Suspense fallback="Loading account values...">
            <AccountDescription data={data} />
          </Suspense>
        }
        actions={<RefreshControl intervalMs={15_000} updatedAt={ops?.measuredAt ?? stats?.measuredAt} />}
      />

      <Panel
        title="Accounts"
        meta={<Suspense fallback={null}><AccountCount data={data} /></Suspense>}
        actions={
          <>
            <LinkButton href="/research" size="sm" variant="ghost">Forskning</LinkButton>
            <LinkButton href="/trading" size="sm" variant="ghost">
              Open trading <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </LinkButton>
          </>
        }
      >
        <Suspense fallback={<AccountRowsLoading count={tradingAccounts.accounts.length} />}>
          <AccountRows data={data} />
        </Suspense>
      </Panel>

      {stats ? (
        <Pipeline
          candidates={discovery.candidates}
          copied={copySources.size}
          copying={stats.monitoredWallets.length}
          passed={discovery.passed}
          pool={stats.pool}
          promoted={discovery.promoted}
          scored={stats.scored}
          sourceCount={discovery.sources}
          strong={stats.strong}
        />
      ) : (
        <Callout tone="warning" title="Wallet statistics unavailable" />
      )}

      <div className="grid gap-4 xl:grid-cols-2">
        <Suspense fallback={
          <Panel title="Needs attention">
            <p className="p-4 text-sm text-fg-3" role="status">Checking accounts...</p>
          </Panel>
        }>
          <AttentionPanel data={data} ops={ops} />
        </Suspense>

        <JobsPanel initialItems={operations.items} />
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <Panel
          title="Top ranked wallets"
          meta={`${formatInteger(stats?.scored)} scored`}
          actions={
            <LinkButton href="/wallets" size="sm" variant="ghost">
              All wallets <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </LinkButton>
          }
        >
          {topWallets.length === 0 ? (
            <EmptyState title="No scored wallets yet">Run wallet scoring once the pool has trade history.</EmptyState>
          ) : (
            <TopWalletsTable wallets={topWallets} copySources={copySources} />
          )}
        </Panel>

        <Panel
          title="Recent activity"
          actions={
            <LinkButton href="/activity" size="sm" variant="ghost">
              Activity feed <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
            </LinkButton>
          }
        >
          {events.items.length === 0 ? (
            <EmptyState title="No events recorded yet" />
          ) : (
            <ul className="divide-y divide-line">
              {events.items.slice(0, 12).map((event, index) => (
                <li key={eventKey(event, index)} className="flex items-center gap-3 px-3.5 py-1.5 text-sm">
                  <span className="w-16 shrink-0 tabular-nums text-xs text-fg-3">{formatTime(event.createdAt)}</span>
                  <span className="w-28 shrink-0">
                    <StatusDot tone={eventTone(event)} label={<span className="text-xs text-fg-2">{eventTypeLabel(event.type)}</span>} />
                  </span>
                  <span className="min-w-0 flex-1 truncate text-fg" title={event.message}>
                    {event.message}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>
    </>
  );
}

async function AccountDescription({ data }: { data: AccountData }) {
  const { accounts, summary } = await data;
  return overviewSentence(accounts, summary.realtimeMonitoring.monitoredWallets.length, summary.policy.topWalletCount);
}

async function AccountCount({ data }: { data: AccountData }) {
  const { accounts } = await data;
  return accounts.length ? pluralize(accounts.length, "account") : null;
}

function AccountRowsLoading({ count }: { count: number }) {
  return (
    <div role="status" className="grid gap-3 px-4 py-2">
      <span className="sr-only">Loading accounts</span>
      <div className="hidden h-7 rounded bg-surface-2 md:block" />
      {Array.from({ length: count || 3 }, (_, row) => (
        <div key={row} className="h-36 rounded bg-surface-3 motion-safe:animate-pulse md:h-11" />
      ))}
    </div>
  );
}

async function AccountRows({ data }: { data: AccountData }) {
  const { accounts } = await data;
  if (accounts.length) return <AccountsTable accounts={accounts} />;
  return (
    <EmptyState
      title="No trading account yet"
      action={<LinkButton href="/research?create=paper" size="sm" variant="primary">Create a paper account</LinkButton>}
    >
      Wallets are still discovered and ranked. A paper account copies the top ranked wallets with simulated
      money so you can see how copying would have done.
    </EmptyState>
  );
}

async function AttentionPanel({ data, ops }: { data: AccountData; ops: Awaited<ReturnType<typeof getOpsHealth>> }) {
  const { summary, tradingAccounts } = await data;
  const attention = buildAttentionItems({ ops, summary, tradingAccounts });
  return (
    <Panel
      title="Needs attention"
      meta={attention.length > 0 ? pluralize(attention.length, "item") : undefined}
    >
      {attention.length === 0 ? (
        <div className="flex items-center gap-2 px-3.5 py-4 text-sm text-fg-2">
          <StatusDot tone="positive" />
          Everything looks healthy. Workers, data sources, and accounts report no problems.
        </div>
      ) : (
        <ul className="max-h-[21.25rem] divide-y divide-line overflow-y-auto">
          {attention.map((item, index) => (
            <li key={`${item.title}:${index}`}>
              <Link href={item.href} className="group flex items-start gap-2.5 px-3.5 py-2 hover:bg-surface-2">
                <StatusDot tone={item.tone} className="mt-1.5" />
                <span className="min-w-0 flex-1">
                  <span className={cx("block text-sm font-medium", toneText[item.tone])}>{item.title}</span>
                  <span className="block break-words text-xs text-fg-3" title={item.detail}>
                    {item.detail}
                  </span>
                </span>
                <ChevronRight className="mt-1 h-3.5 w-3.5 shrink-0 text-fg-4 group-hover:text-fg-2" aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

function overviewSentence(accounts: AccountSummary[], copyingCount: number, topWalletCount: number) {
  if (accounts.length === 0) {
    return "No trading account yet. The system keeps discovering and ranking wallets in the background.";
  }
  const trading = accounts.filter((account) => account.state === "trading");
  const openPositions = accounts.reduce((total, account) => total + account.openPositionCount, 0);
  const active = trading.length ? `${trading.length} of ${accounts.length} accounts trading` : "No active trading accounts";
  return `${active} · ${pluralize(openPositions, "open position")} · ${copyingCount} of ${topWalletCount} target wallets on the realtime feed`;
}

function AccountsTable({ accounts }: { accounts: AccountSummary[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="data-table account-table">
        <thead>
          <tr>
            <th>Account</th>
            <th>Status</th>
            <th className="num">Equity</th>
            <th className="num">Total PnL</th>
            <th className="num">Return</th>
            <th className="num">Unrealized</th>
            <th className="num">Open positions</th>
            <th className="num">Exposure</th>
          </tr>
        </thead>
        <tbody>
          {accounts.map((account) => (
            <tr key={account.key}>
              <td data-label="Account">
                <Link
                  href={`${account.accountType === "live" ? "/trading" : "/research"}?account=${encodeURIComponent(account.key)}`}
                  className="inline-flex items-center gap-2 font-medium text-fg hover:underline"
                >
                  {account.label}
                  <Badge tone={accountKind(account).tone}>{accountKind(account).label}</Badge>
                </Link>
              </td>
              <td data-label="Status">
                <StatusDot
                  tone={account.stateTone}
                  pulse={account.state === "trading"}
                  label={account.stateLabel}
                  title={account.stateDetail ?? undefined}
                />
              </td>
              <td data-label="Equity" className="num font-medium">
                <Usd value={account.equityUsd} />
              </td>
              <td data-label="Total PnL" className="num">
                <Pnl value={account.totalPnlUsd} />
              </td>
              <td data-label="Return" className="num">
                <PnlPercent value={account.returnPct} />
              </td>
              <td data-label="Unrealized" className="num">
                <Pnl value={account.unrealizedPnlUsd} />
              </td>
              <td data-label="Open" className="num">{formatInteger(account.openPositionCount)}</td>
              <td data-label="Exposure" className="num">
                <Usd value={account.openNotionalUsd} />
                <span className="sub">
                  {account.equityUsd !== null && account.equityUsd > 0 ? `${formatPercent(account.openNotionalUsd / account.equityUsd)} of equity` : "-"}
                </span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Pipeline({
  candidates,
  copied,
  copying,
  passed,
  pool,
  promoted,
  scored,
  sourceCount,
  strong,
}: {
  candidates: number;
  copied: number;
  copying: number;
  passed: number;
  pool: number;
  promoted: number;
  scored: number;
  sourceCount: number;
  strong: number;
}) {
  const steps = [
    {
      detail: `from ${pluralize(sourceCount, "leaderboard source")}`,
      href: "/discovery",
      icon: Radar,
      label: "Discovered",
      value: candidates,
    },
    {
      detail: candidates > 0 ? `${formatPercent(passed / candidates)} pass the prefilter` : "prefilter not run yet",
      href: "/discovery?status=accepted",
      icon: ListFilter,
      label: "Passed filters",
      value: passed,
    },
    {
      detail: `${formatInteger(promoted)} admitted by discovery`,
      href: "/wallets",
      icon: WalletIcon,
      label: "In the pool",
      value: pool,
    },
    {
      detail: `${formatInteger(strong)} with score 70 or more`,
      href: "/wallets",
      icon: ChartNoAxesColumn,
      label: "Scored",
      value: scored,
    },
    {
      detail: `${formatInteger(copying)} on realtime feed`,
      href: "/trading",
      icon: Radio,
      label: "Selected",
      value: copied,
    },
  ];
  return (
    <section aria-label="Wallet pipeline">
      <Panel title="Wallet pipeline" meta="From discovery to realtime monitoring">
        <ol className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5">
          {steps.map((step) => (
            <li key={step.label} className="min-w-0 border-line last:col-span-2 sm:last:col-span-1 lg:border-r lg:last:border-0">
              <Link href={step.href} className="group block h-full px-4 py-3 hover:bg-surface-2">
                <div className="flex items-center gap-2 text-xs font-medium text-fg-2">
                  <step.icon className="size-4 shrink-0 text-info" aria-hidden="true" />
                  {step.label}
                  <ChevronRight className="ml-auto size-3.5 text-fg-4 group-hover:text-info" aria-hidden="true" />
                </div>
                <p className="mt-1 text-xl font-semibold tracking-[-0.03em] tabular-nums">{formatInteger(step.value)}</p>
                <p className="mt-0.5 text-xs text-fg-3">{step.detail}</p>
              </Link>
            </li>
          ))}
        </ol>
      </Panel>
    </section>
  );
}

function TopWalletsTable({ copySources, wallets }: { copySources: Set<string>; wallets: Wallet[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="data-table">
        <thead>
          <tr>
            <th className="num">#</th>
            <th>Wallet</th>
            <th>Score</th>
            <th className="num" title="Time-weighted return on the wallet's own equity over 30 days">
              30D return
            </th>
            <th className="num" title="Largest equity drawdown over 30 days">
              Max DD
            </th>
            <th className="num">Trades</th>
            <th className="num">Last trade</th>
          </tr>
        </thead>
        <tbody>
          {wallets.map((wallet, index) => {
            const score = wallet.score;
            return (
              <tr key={wallet.id}>
                <td className="num text-fg-3">{wallet.poolRank ?? index + 1}</td>
                <td className="max-w-[13.75rem]">
                  <Link href={`/wallets/${wallet.address}`} prefetch={false} className="block truncate font-medium hover:underline">
                    {wallet.label || wallet.address}
                  </Link>
                  {copySources.has(wallet.address.toLowerCase()) ? <span className="sub">Followed live</span> : null}
                </td>
                <td className="w-36">
                  <div className="flex items-center gap-2">
                    <span className={cx("w-9 tabular-nums font-medium", toneText[scoreTone(score?.score)])}>
                      {formatScore(score?.score)}
                    </span>
                    <Meter className="flex-1" value={decimal(score?.score) / 100} tone={scoreTone(score?.score)} />
                  </div>
                </td>
                <td className="num">
                  <PnlPercent value={score?.equityReturnPct} />
                </td>
                <td className="num text-fg-2">{formatPercent(score?.maxDrawdownPct)}</td>
                <td className="num">{formatInteger(score?.tradeCount)}</td>
                <td className="num text-fg-3">
                  <TimeAgo value={wallet.lastSeenFillAt} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
