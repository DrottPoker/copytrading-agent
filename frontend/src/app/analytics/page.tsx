import type { Metadata } from "next";
import { cookies } from "next/headers";
import Link from "next/link";
import type { ReactNode } from "react";

import { AnalyticsScopeControls } from "@/components/analytics/AnalyticsScopeControls";
import { RefreshControl, TimeAgo } from "@/components/ui/client";
import {
  Badge,
  Callout,
  EmptyState,
  KeyValues,
  LinkButton,
  Meter,
  PageHeader,
  Panel,
  Pnl,
  PnlPercent,
  scoreTone,
  Stat,
  StatStrip,
  StatusDot,
  Usd,
} from "@/components/ui/primitives";
import { toneText, type Tone } from "@/components/ui/tone";
import {
  analyticsPeriodLabel,
  copyIntentLabel,
  drawdownLevelView,
  groupSkipReasons,
  missedEntryTone,
  parseAnalyticsPeriod,
  profitFactorOf,
  SKIP_OUTCOMES,
} from "@/lib/analytics";
import { getAnalytics } from "@/lib/api";
import { cx } from "@/lib/cx";
import {
  decimal,
  formatInteger,
  formatMultiple,
  formatNumber,
  formatPercent,
  formatScore,
  formatUsd,
  humanize,
  pluralize,
  shortAddress,
} from "@/lib/format";
import { accountFromCookie, SELECTED_ACCOUNT_COOKIE } from "@/lib/selected-account";
import { buildExperimentNotice } from "@/lib/trading/experiments";
import type {
  AnalyticsBucket,
  AnalyticsCopying,
  AnalyticsCopyOutcomeCounts,
  AnalyticsPaper,
  AnalyticsPaperResults,
  AnalyticsPaperSourceRow,
  AnalyticsResponse,
  AnalyticsScope,
  AnalyticsScopeAccount,
  AnalyticsSkipReasonRow,
  AnalyticsWalletRow,
  DrawdownLevel,
  SkipOutcome,
} from "@/types/analytics";

export const metadata: Metadata = { title: "Analytics" };
export const dynamic = "force-dynamic";

export default async function AnalyticsPage({
  searchParams,
}: {
  searchParams?: Promise<{ account?: string | string[]; period?: string | string[] }>;
}) {
  const params = await searchParams;
  const cookieStore = await cookies();
  // An account in the link wins; otherwise the account last selected on the trading page.
  const account =
    firstParam(params?.account) ?? accountFromCookie(cookieStore.get(SELECTED_ACCOUNT_COOKIE)?.value);
  const period = parseAnalyticsPeriod(firstParam(params?.period));
  const analytics = await getAnalytics({ account, period });

  return (
    <>
      <PageHeader
        title="Analytics"
        description="How one paper account copies its sources, and how the wallet pool scores."
        actions={<RefreshControl intervalMs={30_000} updatedAt={analytics?.freshness.generatedAt} />}
      />
      {analytics ? (
        <>
          <PaperSection paper={analytics.paper} scope={analytics.scope} />
          <PoolSection analytics={analytics} />
        </>
      ) : (
        <Callout tone="negative" title="Analytics are unavailable">
          The analytics endpoint did not respond. Check the backend on the System page.
        </Callout>
      )}
    </>
  );
}

function PaperSection({ paper, scope }: { paper: AnalyticsPaper | null; scope: AnalyticsScope }) {
  const account = scope.accounts.find((item) => item.key === scope.accountKey) ?? null;
  return (
    <section aria-labelledby="paper-copying" className="flex flex-col gap-4">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
        <div className="min-w-0">
          <h2 id="paper-copying" className="text-base font-semibold">
            Paper copying
          </h2>
          <p className="text-xs text-fg-3">
            {account ? (
              <PeriodSummary account={account} scope={scope} />
            ) : (
              "Measured for one paper account at a time."
            )}
          </p>
        </div>
        {account ? (
          <AnalyticsScopeControls accountKey={account.key} accounts={scope.accounts} period={scope.period} />
        ) : null}
      </div>
      {account ? <ExperimentCallout account={account} /> : null}
      {paper && account ? (
        <PaperContent paper={paper} />
      ) : (
        <Callout
          title="No paper account yet"
          action={
            <LinkButton href="/trading?create=paper" size="sm">
              Create a paper account
            </LinkButton>
          }
        >
          Copying is measured per paper account. Create one on the Trading page to start.
        </Callout>
      )}
    </section>
  );
}

/** An experiment's copying never stands for live, so say so above its numbers. */
function ExperimentCallout({ account }: { account: AnalyticsScopeAccount }) {
  const notice = buildExperimentNotice(account.experiment);
  if (!notice) {
    return null;
  }
  return (
    <Callout tone={notice.tone} title={notice.title}>
      {notice.detail}
    </Callout>
  );
}

function PeriodSummary({ account, scope }: { account: AnalyticsScopeAccount; scope: AnalyticsScope }) {
  const { period, since } = scope;
  if (period === "all") {
    return <>All history of this account, also from before its last reset.</>;
  }
  if (since === null) {
    const missing = period === "policy" ? "copy policy start or reset" : "reset";
    return <>No {missing} is recorded for this account, so this covers all its history.</>;
  }
  if (period === "reset") {
    return (
      <>
        Since the last reset, <TimeAgo value={since} />.
      </>
    );
  }
  if (since === account.balanceResetAt) {
    return (
      <>
        {analyticsPeriodLabel(period)}, starting at the last reset, <TimeAgo value={since} />.
      </>
    );
  }
  if (period === "policy") {
    return (
      <>
        Since the current copy policy started, <TimeAgo value={since} />.
      </>
    );
  }
  return <>{analyticsPeriodLabel(period)}.</>;
}

function PaperContent({ paper }: { paper: AnalyticsPaper }) {
  const { copying, results } = paper;
  const entriesLetThrough = copying.entries.copied + copying.entries.missed;
  return (
    <>
      <StatStrip className="lg:grid-cols-6">
        <Stat
          label="Missed entries"
          hint="Entries the copy rules let through that paper still did not take: too late, without data, or unfilled. Entries the rules blocked do not count."
          tone={missedEntryTone(copying.missedEntryRatePct)}
          value={formatPercent(copying.missedEntryRatePct)}
          sub={`${formatInteger(copying.entries.missed)} of ${formatInteger(entriesLetThrough)} entries the rules let through`}
        />
        <Stat
          label="Capture rate"
          hint="Source trades opened in the period while their source was followed, and the share paper opened too. A trade whose opening fill paper never saw is not counted."
          value={formatPercent(copying.captureRatePct)}
          sub={`${formatInteger(copying.capturedTradeCount)} of ${formatInteger(copying.followedTradeCount)} source trades`}
        />
        <Stat
          label="Closed net PnL"
          hint="Paper trades closed in the period, after fees and funding"
          value={<Pnl value={results.closedNetPnlUsd} />}
          sub={pluralize(results.closedTradeCount, "closed trade")}
        />
        <Stat
          label="Without best source"
          hint="Closed net PnL with the source that earned the most left out"
          value={<Pnl value={results.netWithoutBestSourceUsd} />}
          sub={
            results.bestSourceWallet ? (
              <>
                best is {sourceName(results.bestSourceWallet, results.bestSourceLabel)}{" "}
                <Pnl value={results.bestSourceNetPnlUsd} compact />
              </>
            ) : (
              "no closed trades"
            )
          }
        />
        <Stat
          label="Open at mark"
          hint="Open positions at the current mark price, after fees and funding so far but before the closing fee"
          value={<Pnl value={results.openNetPnlUsd} />}
          sub={
            results.unpricedOpenPositionCount > 0
              ? `${pluralize(results.openPositionCount, "open position")}, ${formatInteger(results.unpricedOpenPositionCount)} without a price`
              : pluralize(results.openPositionCount, "open position")
          }
        />
        <Stat
          label="Followed sources"
          hint="Sources the account follows now, whatever the period"
          value={formatInteger(paper.followedSourceCount)}
          sub={`${formatInteger(paper.openSourceCount)} with open positions, ${formatUsd(paper.openMarginUsd)} margin`}
        />
      </StatStrip>

      <div className="grid gap-4 xl:grid-cols-2">
        <Panel
          title="Entries and exits"
          description="Source fills paper saw in the period, by what the copy engine planned and what came of it."
        >
          <CopyOutcomeTable copying={copying} />
        </Panel>
        <Panel
          title="How much rests on single sources"
          description="Whether the result holds without its best source, and on which side it was made."
          bodyClassName="px-3.5 py-2"
        >
          <DependenceFigures results={results} />
        </Panel>
      </div>

      <div className="grid gap-4 2xl:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <Panel title="Paper copying by source" description="What this account got out of each source in the period.">
          <PaperSourceTable rows={paper.sources} />
        </Panel>
        <Panel title="Why paper trades are skipped" bodyClassName="px-3.5 py-3">
          <SkipReasons rows={paper.skipReasons} />
        </Panel>
      </div>
    </>
  );
}

const OUTCOME_COUNTS: Record<SkipOutcome, keyof AnalyticsCopyOutcomeCounts> = {
  blocked: "blocked",
  missed: "missed",
  nothing_to_copy: "nothingToCopy",
};

function CopyOutcomeTable({ copying }: { copying: AnalyticsCopying }) {
  const rows: Array<[string, AnalyticsCopyOutcomeCounts]> = [
    ["Entries", copying.entries],
    ["Exits", copying.exits],
  ];
  const notes = copyingNotes(copying);
  return (
    <>
      <div className="overflow-x-auto">
        <table className="data-table">
          <thead>
            <tr>
              <th>Source fills</th>
              <th className="num">Copied</th>
              {SKIP_OUTCOMES.map((item) => (
                <th key={item.outcome} className="num" title={item.description}>
                  {item.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(([label, counts]) => (
              <tr key={label}>
                <td className="font-medium">{label}</td>
                <td className="num">{formatInteger(counts.copied)}</td>
                {SKIP_OUTCOMES.map((item) => {
                  const count = counts[OUTCOME_COUNTS[item.outcome]];
                  return (
                    <td
                      key={item.outcome}
                      className={cx("num", item.outcome === "missed" && count > 0 ? "text-warning" : "text-fg-2")}
                    >
                      {formatInteger(count)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {notes.length > 0 ? (
        <ul className="grid gap-1 border-t border-line px-3.5 py-2.5 text-xs text-fg-3">
          {notes.map((note) => (
            <li key={note.text} className={note.tone ? toneText[note.tone] : undefined}>
              {note.text}
            </li>
          ))}
        </ul>
      ) : null}
    </>
  );
}

function copyingNotes(copying: AnalyticsCopying): Array<{ text: string; tone?: Tone }> {
  const notes: Array<{ text: string; tone?: Tone }> = [];
  if (copying.recoveryCloseCount > 0) {
    notes.push({
      text: `${pluralize(copying.recoveryCloseCount, "recovery close")}: paper closed a position itself after its source was flat.`,
    });
  }
  if (copying.manualCloseCount > 0) {
    notes.push({ text: `${pluralize(copying.manualCloseCount, "manual close")} from the trading page.` });
  }
  const timeLimitCloses = copying.timeLimitCloseCount ?? 0;
  if (timeLimitCloses > 0) {
    notes.push({
      text: `${pluralize(timeLimitCloses, "time limit close")}: the experiment closed a copy itself after its source stayed reduce only too long.`,
      tone: "warning",
    });
  }
  if (copying.unknownSkipCount > 0) {
    notes.push({
      text: `${pluralize(copying.unknownSkipCount, "skipped fill")} without a plan, such as a direction paper does not copy, ${counts(copying.unknownSkipCount)} as neither entry nor exit.`,
    });
  }
  if (copying.unclassifiedSkipCount > 0) {
    notes.push({
      text: `${pluralize(copying.unclassifiedSkipCount, "skipped fill")} with a reason this version does not know ${counts(copying.unclassifiedSkipCount)} as missed.`,
      tone: "warning",
    });
  }
  return notes;
}

function counts(count: number) {
  return count === 1 ? "counts" : "count";
}

function DependenceFigures({ results }: { results: AnalyticsPaperResults }) {
  if (results.closedTradeCount === 0 && results.openPositionCount === 0) {
    return <EmptyState title="No closed or open paper trades in this period" />;
  }
  const withOpen = results.openPositionCount > 0;
  return (
    <>
      <KeyValues
        items={[
          {
            label: "Best source",
            value: results.bestSourceWallet ? (
              <>
                <Link href={`/wallets/${results.bestSourceWallet}`} className="font-medium hover:underline" title={results.bestSourceWallet}>
                  {sourceName(results.bestSourceWallet, results.bestSourceLabel)}
                </Link>{" "}
                <Pnl value={results.bestSourceNetPnlUsd} />
              </>
            ) : (
              "-"
            ),
          },
          {
            hint: "Closed net PnL with the best source left out",
            label: "Without the best source",
            value: <Pnl value={results.netWithoutBestSourceUsd} />,
          },
          {
            hint: "The closed net PnL of the middle source: half the sources did better, half worse",
            label: "Median per source",
            value: <Pnl value={results.medianSourceNetPnlUsd} />,
          },
          {
            label: "Profitable sources",
            value: `${formatInteger(results.profitableSourceCount)} of ${formatInteger(results.sourceCount)}`,
          },
          {
            label: "Long trades",
            value: <SideResult count={results.longTradeCount} netPnlUsd={results.longNetPnlUsd} />,
          },
          {
            label: "Short trades",
            value: <SideResult count={results.shortTradeCount} netPnlUsd={results.shortNetPnlUsd} />,
          },
          {
            hint: "Gross profit divided by gross loss",
            label: "Profit factor",
            value: (
              <ClosedAndOpen
                closed={formatMultiple(profitFactorOf(results.grossProfitUsd, results.grossLossUsd))}
                open={
                  withOpen
                    ? formatMultiple(profitFactorOf(results.grossProfitWithOpenUsd, results.grossLossWithOpenUsd))
                    : null
                }
              />
            ),
          },
          {
            label: "Worst trade",
            value: (
              <ClosedAndOpen
                closed={<Pnl value={results.worstTradeUsd} />}
                open={withOpen ? <Pnl value={results.worstTradeWithOpenUsd} /> : null}
              />
            ),
          },
        ]}
      />
      {withOpen ? (
        <p className="mt-1.5 text-2xs text-fg-4">
          With open positions, each counts as a trade closed at the current mark, before the closing fee.
          {results.unpricedOpenPositionCount > 0 ? " A position without a price leaves these unknown." : null}
        </p>
      ) : null}
    </>
  );
}

function SideResult({ count, netPnlUsd }: { count: number; netPnlUsd: string }) {
  return (
    <>
      <Pnl value={netPnlUsd} />
      <span className="ml-1.5 text-fg-4">{pluralize(count, "trade")}</span>
    </>
  );
}

function ClosedAndOpen({ closed, open }: { closed: ReactNode; open: ReactNode | null }) {
  if (open === null) {
    return <>{closed}</>;
  }
  return (
    <>
      {closed}
      <span className="text-fg-4"> closed, </span>
      {open}
      <span className="text-fg-4"> with open</span>
    </>
  );
}

function PaperSourceTable({ rows }: { rows: AnalyticsPaperSourceRow[] }) {
  if (rows.length === 0) {
    return <EmptyState title="No paper copy activity in this period" />;
  }
  return (
    <div className="overflow-x-auto">
      <table className="data-table">
        <thead>
          <tr>
            <th>Source wallet</th>
            <th className="num" title="Paper trades closed in the period, after fees and funding">
              Closed net
            </th>
            <th className="num">Trades</th>
            <th className="num" title="Source trades opened while followed that paper opened too">
              Captured
            </th>
            <th className="num" title="Entries paper copied">
              Copied
            </th>
            <th className="num" title="Entries the rules let through that paper did not take">
              Missed
            </th>
            <th className="num" title="Entries a copy rule decided against">
              Blocked
            </th>
            <th className="num" title="Open positions, at the current mark before the closing fee">
              Open
            </th>
            <th className="num">Last fill</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.sourceWallet}>
              <td>
                <WalletLink address={row.sourceWallet} label={row.sourceLabel} />
              </td>
              <td className="num">
                <Pnl value={row.closedNetPnlUsd} compact />
              </td>
              <td className="num">{formatInteger(row.closedTradeCount)}</td>
              <td className="num text-fg-2">
                {formatPercent(row.captureRatePct, { decimals: 0 })}
                {row.followedTradeCount > 0 ? (
                  <span className="sub">
                    {formatInteger(row.capturedTradeCount)} of {formatInteger(row.followedTradeCount)}
                  </span>
                ) : null}
              </td>
              <td className="num">{formatInteger(row.copiedEntryCount)}</td>
              <td className={cx("num", row.missedEntryCount > 0 ? "text-warning" : "text-fg-2")}>
                {formatInteger(row.missedEntryCount)}
              </td>
              <td className="num text-fg-2">{formatInteger(row.blockedEntryCount)}</td>
              <td className="num">
                {formatInteger(row.openPositionCount)}
                {row.openPositionCount > 0 ? (
                  <span className="sub">
                    {row.openNetPnlUsd === null ? "no price" : <Pnl value={row.openNetPnlUsd} compact />}
                  </span>
                ) : null}
              </td>
              <td className="num text-fg-3">
                <TimeAgo value={row.lastFillAt} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SkipReasons({ rows }: { rows: AnalyticsSkipReasonRow[] }) {
  const groups = groupSkipReasons(rows);
  if (groups.length === 0) {
    return <p className="text-sm text-fg-3">No skipped source fills in this period.</p>;
  }
  return (
    <div className="grid gap-4">
      {groups.map((group) => (
        <div key={group.outcome}>
          <div className="flex items-baseline justify-between gap-3">
            <p className="text-sm font-medium">{group.label}</p>
            <span className="shrink-0 text-xs tabular-nums text-fg-3">{formatInteger(group.count)}</span>
          </div>
          <p className="text-2xs text-fg-4">{group.description}</p>
          <ul className="mt-2 grid gap-2.5">
            {group.rows.map((row) => (
              <li key={`${row.reason}:${row.intent}`}>
                <div className="flex items-center justify-between gap-3 text-sm">
                  <span className="flex min-w-0 items-center gap-1.5">
                    <span className="truncate">{humanize(row.reason)}</span>
                    <Badge>{copyIntentLabel(row.intent)}</Badge>
                    {row.known ? null : (
                      <Badge tone="warning" title="A reason this version does not know; it counts as missed">
                        unclassified
                      </Badge>
                    )}
                  </span>
                  <span className="shrink-0 tabular-nums text-fg-2">
                    {formatInteger(row.count)}
                    <span className="ml-2 text-xs text-fg-4">{formatPercent(row.pct, { decimals: 0 })}</span>
                  </span>
                </div>
                <Meter
                  className="mt-1"
                  tone={group.outcome === "missed" ? "warning" : "neutral"}
                  value={decimal(row.pct)}
                />
                <p className="mt-0.5 text-2xs text-fg-4">
                  last <TimeAgo value={row.lastSeenAt} />
                </p>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}

function PoolSection({ analytics }: { analytics: AnalyticsResponse }) {
  const { freshness, overview } = analytics;
  const averages: Array<[string, string | null]> = [
    ["Profitability", analytics.scoreAverages.profitabilityScore],
    ["Consistency", analytics.scoreAverages.consistencyScore],
    ["Risk control", analytics.scoreAverages.riskScore],
    ["Copyability", analytics.scoreAverages.copyabilityScore],
    ["Recency", analytics.scoreAverages.recencyScore],
  ];
  return (
    <section aria-labelledby="wallet-pool" className="flex flex-col gap-4">
      <div className="min-w-0">
        <h2 id="wallet-pool" className="text-base font-semibold">
          Wallet pool
        </h2>
        <p className="text-xs text-fg-3">The same for every account: how the pool scores, and how its wallets trade on their own.</p>
      </div>

      <StatStrip>
        <Stat
          label="Pool wallets"
          value={formatInteger(overview.poolWalletCount)}
          sub={`${formatInteger(overview.enabledWalletCount)} enabled`}
        />
        <Stat
          label="Scoring coverage"
          value={formatPercent(overview.scoringCoveragePct)}
          sub={`${formatInteger(overview.scoredWalletCount)} of ${formatInteger(overview.enabledWalletCount)} enabled`}
        />
        <Stat
          label="Average score"
          tone={scoreTone(overview.averageScore)}
          value={formatScore(overview.averageScore)}
          sub={`penalty ${formatScore(analytics.scoreAverages.penaltyScore)} on average`}
        />
        <Stat
          label="Latest scoring"
          value={<TimeAgo value={freshness.latestScoringAt} />}
          sub={
            <>
              latest stored fill <TimeAgo value={freshness.latestWalletFillAt} />
            </>
          }
        />
      </StatStrip>

      <div className="grid gap-4 xl:grid-cols-3">
        <Panel title="Score distribution" meta={`${formatInteger(overview.scoredWalletCount)} wallets`} bodyClassName="px-3.5 py-3">
          <Buckets buckets={analytics.scoreBuckets} tone="score" />
        </Panel>
        <Panel title="Average component scores" bodyClassName="px-3.5 py-3">
          <ul className="grid gap-2.5">
            {averages.map(([label, value]) => (
              <li key={label} className="grid grid-cols-[6.875rem_minmax(0,1fr)_2.5rem] items-center gap-3 text-sm">
                <span className="text-fg-2">{label}</span>
                <Meter value={decimal(value) / 100} tone={scoreTone(value)} />
                <span className={cx("text-right tabular-nums", toneText[scoreTone(value)])}>{formatScore(value)}</span>
              </li>
            ))}
          </ul>
        </Panel>
        <Panel title="Wallet data freshness" bodyClassName="px-3.5 py-2">
          <KeyValues
            items={[
              { label: "Latest stored fill", value: <TimeAgo value={freshness.latestWalletFillAt} /> },
              { label: "Latest wallet poll", value: <TimeAgo value={freshness.latestWalletPollAt} /> },
              {
                hint: "Enabled wallets whose last poll is older than three poll rounds",
                label: `Wallets not polled in ${pollWindow(freshness.pollStaleAfterSeconds)}`,
                tone: freshness.unpolledEnabledWalletCount > 0 ? "warning" : "neutral",
                value: formatInteger(freshness.unpolledEnabledWalletCount),
              },
              {
                hint: "A quiet wallet is not a failed poll: it has simply not traded",
                label: "Wallets without a fill in 24 h",
                value: formatInteger(freshness.quietEnabledWalletCount),
              },
              {
                hint: "Wallets whose current drawdown could not be read",
                label: "Drawdown unavailable",
                tone: freshness.currentDrawdownUnavailableCount > 0 ? "warning" : "neutral",
                value: formatInteger(freshness.currentDrawdownUnavailableCount),
              },
            ]}
          />
          <p className="mt-3 text-xs font-medium text-fg-3">Current drawdown data</p>
          <div className="mt-1.5">
            <Buckets buckets={analytics.drawdownStatusBuckets} tone="neutral" humanizeLabels />
          </div>
        </Panel>
      </div>

      <div className="grid gap-4 2xl:grid-cols-2">
        <Panel title="Most promising wallets" description="Highest scores among wallets with enough history.">
          <WalletTable rows={analytics.opportunityWallets} variant="opportunity" />
        </Panel>
        <Panel title="Risk watchlist" description="Wallets in a drawdown or under margin stress right now.">
          <WalletTable rows={analytics.riskWatchlist} variant="risk" />
        </Panel>
      </div>

      <div className="grid gap-4 2xl:grid-cols-2">
        <Panel title="Source wallets, last 30 days" description="From the wallets' own closed trades.">
          {analytics.sourcePerformance.length === 0 ? (
            <EmptyState title="No closed source trades in the last 30 days" />
          ) : (
            <div className="overflow-x-auto">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Wallet</th>
                    <th className="num">Score</th>
                    <th className="num">Trades</th>
                    <th className="num">Win rate</th>
                    <th className="num">Net PnL</th>
                    <th className="num" title="Net PnL divided by entry volume">
                      ROI on volume
                    </th>
                    <th className="num">Avg hold</th>
                    <th className="num">Last close</th>
                  </tr>
                </thead>
                <tbody>
                  {analytics.sourcePerformance.map((row) => (
                    <tr key={row.sourceWallet}>
                      <td>
                        <WalletLink address={row.sourceWallet} label={row.sourceLabel} />
                        <span className="sub">pool #{row.poolRank ?? "-"}</span>
                      </td>
                      <td className={cx("num", toneText[scoreTone(row.score)])}>{formatScore(row.score)}</td>
                      <td className="num">{formatInteger(row.closedTradeCount)}</td>
                      <td className="num text-fg-2">{formatPercent(row.winRate, { decimals: 0 })}</td>
                      <td className="num">
                        <Pnl value={row.netPnlUsd} compact />
                      </td>
                      <td className="num">
                        <PnlPercent value={row.roiPct} />
                      </td>
                      <td className="num text-fg-2">{hours(row.averageDurationHours)}</td>
                      <td className="num text-fg-3">
                        <TimeAgo value={row.lastClosedAt} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
        <Panel title="Coins, last 30 days" description="All source wallets' closed trades grouped by coin.">
          {analytics.coinPerformance.length === 0 ? (
            <EmptyState title="No coin performance yet" />
          ) : (
            <div className="overflow-x-auto">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Coin</th>
                    <th className="num">Trades</th>
                    <th className="num">Win rate</th>
                    <th className="num">Net PnL</th>
                    <th className="num">ROI on volume</th>
                    <th className="num">Volume</th>
                    <th className="num">Avg hold</th>
                  </tr>
                </thead>
                <tbody>
                  {analytics.coinPerformance.map((row) => (
                    <tr key={row.coin}>
                      <td className="font-medium">{row.coin}</td>
                      <td className="num">{formatInteger(row.closedTradeCount)}</td>
                      <td className="num text-fg-2">{formatPercent(row.winRate, { decimals: 0 })}</td>
                      <td className="num">
                        <Pnl value={row.netPnlUsd} compact />
                      </td>
                      <td className="num">
                        <PnlPercent value={row.roiPct} />
                      </td>
                      <td className="num text-fg-2">
                        <Usd value={row.entryNotionalUsd} compact />
                      </td>
                      <td className="num text-fg-2">{hours(row.averageDurationHours)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
      </div>

      <p className="text-xs text-fg-3">
        The discovery funnel per source is on the <Link href="/discovery" className="underline">Discovery</Link> page.
      </p>
    </section>
  );
}

function Buckets({
  buckets,
  humanizeLabels = false,
  tone,
}: {
  buckets: AnalyticsBucket[];
  humanizeLabels?: boolean;
  tone: "score" | "neutral";
}) {
  const max = Math.max(...buckets.map((bucket) => bucket.count), 1);
  return (
    <ul className="grid gap-1.5">
      {buckets.map((bucket) => (
        <li key={bucket.label} className="grid grid-cols-[5.25rem_minmax(0,1fr)_2.75rem] items-center gap-3 text-sm">
          <span className="truncate text-fg-2">{humanizeLabels ? humanize(bucket.label) : bucket.label}</span>
          <Meter
            value={bucket.count / max}
            tone={tone === "score" ? scoreTone(bucketScore(bucket.label)) : "neutral"}
          />
          <span className="text-right tabular-nums text-fg-2">{formatInteger(bucket.count)}</span>
        </li>
      ))}
    </ul>
  );
}

function bucketScore(label: string) {
  const parsed = Number.parseInt(label, 10);
  return Number.isFinite(parsed) ? parsed : 0;
}

function WalletTable({ rows, variant }: { rows: AnalyticsWalletRow[]; variant: "opportunity" | "risk" }) {
  if (rows.length === 0) {
    return <EmptyState title="No wallets match" />;
  }
  return (
    <div className="overflow-x-auto">
      <table className="data-table">
        <thead>
          <tr>
            <th>Wallet</th>
            <th className="num">Score</th>
            <th className="num">Trades</th>
            {variant === "opportunity" ? (
              <>
                <th className="num">Win rate</th>
                <th className="num">PF</th>
                <th className="num" title="The wallet's own realized PnL in the scoring window">
                  Realized PnL
                </th>
              </>
            ) : (
              <>
                <th className="num">Current DD</th>
                <th className="num" title="Margin used relative to the account">
                  Margin stress
                </th>
                <th title="How deep the current drawdown is by the scoring thresholds: first a penalty, then a cap on the score">
                  Drawdown level
                </th>
              </>
            )}
            <th className="num">Last trade</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const level = drawdownLevelView(row.currentDrawdownLevel);
            return (
              <tr key={row.walletAddress}>
                <td>
                  <WalletLink address={row.walletAddress} label={row.label} />
                  <span className="sub">pool #{row.poolRank ?? "-"}</span>
                </td>
                <td className={cx("num", toneText[scoreTone(row.score)])}>{formatScore(row.score)}</td>
                <td className="num">{formatInteger(row.tradeCount)}</td>
                {variant === "opportunity" ? (
                  <>
                    <td className="num text-fg-2">{formatPercent(row.winRate, { decimals: 0 })}</td>
                    <td className="num text-fg-2">{formatNumber(row.profitFactor, 2)}</td>
                    <td className="num">
                      <Pnl value={row.copyablePnlUsd} compact />
                    </td>
                  </>
                ) : (
                  <>
                    <td className={cx("num", drawdownValueClass(row.currentDrawdownLevel))}>
                      {formatPercent(row.currentDrawdownPct)}
                    </td>
                    <td className={cx("num", decimal(row.marginStressPct) > 0.5 ? "text-warning" : "text-fg-2")}>
                      {formatPercent(row.marginStressPct)}
                    </td>
                    <td>
                      <StatusDot tone={level.tone} label={level.label} />
                    </td>
                  </>
                )}
                <td className="num text-fg-3">
                  <TimeAgo value={row.lastSeenFillAt} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** The current drawdown colored by how the score treats it. */
function drawdownValueClass(level: DrawdownLevel) {
  if (level === "capped") {
    return "text-negative";
  }
  return level === "penalized" ? "text-warning" : "text-fg-2";
}

function WalletLink({ address, label }: { address: string; label: string | null }) {
  return (
    <Link href={`/wallets/${address}`} className="block max-w-[13.75rem] truncate font-medium hover:underline" title={address}>
      {sourceName(address, label)}
    </Link>
  );
}

function sourceName(address: string, label: string | null) {
  return label?.trim() || shortAddress(address);
}

function hours(value: string | null) {
  if (value === null) {
    return "-";
  }
  const parsed = decimal(value);
  return parsed >= 48 ? `${formatNumber(parsed / 24, 1)} d` : `${formatNumber(parsed, 1)} h`;
}

function pollWindow(seconds: number) {
  return seconds >= 3600 ? `${formatNumber(seconds / 3600, 1)} h` : `${formatInteger(Math.round(seconds / 60))} min`;
}

function firstParam(value: string | string[] | undefined) {
  const resolved = Array.isArray(value) ? value[0] : value;
  return resolved?.trim() || null;
}
