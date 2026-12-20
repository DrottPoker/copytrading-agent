"use client";

import { RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";

import { Badge, buttonClass, Callout, Panel, Spinner, Stat, StatStrip } from "@/components/ui/primitives";
import { formatDateTime, formatPercent, formatUsd } from "@/lib/format";
import { apiRequest, errorMessage } from "@/lib/http";

import { Execution, type ExecutionReport } from "./Execution";
import { ExposureDetails, type AccountExposure } from "./Exposure";

type Counts = Record<string, number>;
type Metrics = {
  parts: number; signals: number; days: number; sources: number; counts: Counts;
  unknownPath: number; p95Ms: number | null; timed: number; realtime: number;
};
type Account = Metrics & AccountExposure & ExecutionReport & {
  key: string; since: string; blocked: boolean; valuationIssue: string | null;
  startingBalanceUsd?: number | string;
  valuations?: { samples: number; missing: number; stale: number; unmatched: number };
  closes: number; closeDays: number; excluded: number; truncated: boolean; funding: Counts;
  firstMark: string | null; lastMark: string | null; returnPct: number | null; drawdownPct: number | null;
  reasons: [string, number][];
  versions: (Metrics & { engine: string | null; policies: number; first: string; last: string })[];
};
type Pair = {
  shared: number; leftOnly: number; rightOnly: number; excluded: Counts;
  sharedMarket?: { account: string; engine: string; reserved: number; increases: number;
    opposite: number; isolated: number; measured: number; peakGrossUsd: string | null; peakMarginUsd: string | null }[];
  versions: { engine: string; matched: number; different?: number; leftExecuted?: number;
    leftEarlier?: number; rightEarlier?: number; rightExecuted?: number; leftTechnical?: number; rightTechnical?: number }[];
};
type Report = {
  asOf: string; days: number; limit: number;
  options: { key: string; label: string; experiment: boolean }[];
  accounts: Account[]; comparison: Pair | null;
};

const categories = [
  ["executed", "Executed", "bg-positive"], ["technical", "Technical failure", "bg-negative"], ["market", "Liquidity or drift", "bg-warning"],
  ["minimum", "Minimum order", "bg-info"], ["policy", "Copy or risk rule", "bg-fg-3"], ["noAction", "No action needed", "bg-fg-4"],
  ["unknown", "Unclassified", "bg-line"],
];

function rate(n: number, total: number) {
  return total ? formatPercent(n / total, { decimals: 1 }) : "N/A";
}

function delay(ms: number | null) {
  return ms === null ? "N/A" : `${ms} ms`;
}

function AccountQuality({ account: a, label }: { account: Account; label: string }) {
  const f = a.funding;
  const settled = f.settled ?? 0;
  const due = (f.pending ?? 0) + (f.captured ?? 0);
  const marks = a.valuations;
  const provisional = due || f.disabled || a.blocked || a.valuationIssue || marks?.missing || marks?.unmatched;
  const technical = a.counts.technical ?? 0;
  const unknown = a.counts.unknown ?? 0;
  const issues = [
    a.blocked && "Ledger blocked",
    a.valuationIssue,
    marks?.missing && `${marks.missing} of ${marks.samples} samples without equity (${marks.stale} stale marks)`,
    marks?.unmatched && `${marks.unmatched} samples without matching equity snapshots`,
    due > 0 && `${due} funding payments unresolved`,
    f.disabled > 0 && `${f.disabled} payments disabled`,
    technical > 0 && `${technical} technical failures`,
    unknown > 0 && `${unknown} unclassified decisions`,
    a.versions.some((v) => !v.engine) && "Unknown engine version",
    a.unknownPath > 0 && "Missing processing path",
    a.timed < a.realtime && "Incomplete timing",
    a.parts > 0 && !a.realtime && !a.unknownPath && "No realtime traces",
    a.returnPct === null && "Insufficient equity snapshots",
    (a.result === null || a.result?.partial || a.result?.partialWindow) && "Partial attribution",
    a.result && Math.abs(Number(a.result.residual)) > 0.01 && "Equity difference",
    a.exposure !== undefined && (!a.exposure?.latest || a.exposure.gaps || a.exposure.latest.unknownCount > 0) && "Incomplete exposure data",
    (a.pendingExits ?? 0) > 0 && "Pending exits",
    a.exitOnly && "Exit only",
    a.execution?.some(g => g.closedEvidence > 0) && "Increased after confirmed close",
    a.execution?.some(g => g.late > 0) && "Late increases",
    a.execution?.some(g => g.classified < g.entries) && "Incomplete source reconstruction",
    a.execution?.some(g => (g.bookEntries ?? 0) < g.entries) && "Incomplete entry books",
  ].filter(Boolean);
  return (
    <Panel title={label} description={`From ${formatDateTime(a.since)} · Current balance period`}
      actions={<Badge tone={issues.length || a.truncated ? "warning" : a.parts ? "positive" : "neutral"}>
        {a.truncated ? "Partial history" : !a.parts ? "No decisions" : issues.length ? "Review gaps" : "No detected gaps"}
      </Badge>}>
      {issues.length > 0 && <p className="border-b border-line px-3.5 py-2 text-xs text-warning">{issues.join(" · ")}</p>}
      <StatStrip className="lg:grid-cols-2">
        <Stat label="Starting paper capital" value={formatUsd(a.startingBalanceUsd)} sub="Current balance period" />
        <Stat label="Net trading return" value={a.result?.netTradingReturn == null ? "N/A" :
          formatPercent(a.result.netTradingReturn, { signed: true, decimals: 3 })}
          sub={a.result?.netTradingReturn == null ? "Needs reconciled marks" :
            `${provisional ? "Provisional · " : ""}${a.result.partialWindow ? "Partial window · " : ""}Excludes cash transfers`} />
        <Stat label="Sampled return" value={formatPercent(a.returnPct, { signed: true })} />
        <Stat label="Max drawdown" value={formatPercent(a.drawdownPct)} />
        <Stat label="Realtime decision P95" value={delay(a.p95Ms)} sub={`${a.timed} of ${a.realtime} realtime parts timed`} />
        <Stat label="Funding settled" value={rate(settled, settled + due)} sub={`${settled} of ${settled + due} enabled payments`} />
        <Stat label="No technical failure" value={rate(a.parts - technical - unknown, a.parts)}
          sub="All parts, excluding unknowns from successes" />
        <Stat label="Close coverage" value={!a.closes ? "No closes" : a.closeDays === 1 ? "Single day" : "Multiple days"}
          sub="Descriptive sample only" />
        <Stat label="Source signals" value={a.signals} sub={`${a.sources} sources · ${a.days} active UTC days`} />
        <Stat label="Full closes" value={a.closes} sub={`${a.closeDays} UTC days with closes`} />
      </StatStrip>
      <ExposureDetails account={a} />
      <Execution execution={a.execution} fundingOrigins={a.fundingOrigins} />
      <div className="space-y-2 p-3.5 text-xs text-fg-3">
        {a.firstMark && a.lastMark && <p>Equity samples from {formatDateTime(a.firstMark)} to {formatDateTime(a.lastMark)}</p>}
        {due > 0 && <p>Missing oracle {f.missingOracle ?? 0} · Missing rate {f.missingRate ?? 0}. Counts can overlap.</p>}
        <p className="font-medium text-fg">{a.parts} source decisions · {a.excluded} synthetic or retry rows excluded</p>
        <div className="flex h-2 overflow-hidden rounded-full bg-surface-2" aria-hidden="true">
          {categories.map(([key, ,color]) => <span key={key} style={{ width: `${a.parts ? (a.counts[key] ?? 0) * 100 / a.parts : 0}%` }}
            className={color} />)}
        </div>
        {categories.map(([key, title, color]) => (
          <div className="flex items-center justify-between gap-2 tabular-nums" key={key}>
            <span><span className={`mr-2 inline-block size-2 rounded-full ${color}`} />{title}</span><span className="text-fg">{a.counts[key] ?? 0} · {rate(a.counts[key] ?? 0, a.parts)}</span>
          </div>
        ))}
        {a.reasons.length > 0 && <details>
          <summary className="cursor-pointer text-fg">Top technical and unclassified reasons</summary>
          {a.reasons.map(([key, n]) => <p key={key} className="mt-1 break-words">{n} × {key.replaceAll("_", " ")}</p>)}
        </details>}
      </div>
    </Panel>
  );
}

function Comparison({ pair }: { pair: Pair }) {
  const excluded = pair.excluded;
  return (
    <Panel title="Shared source decisions" meta={`${pair.shared} shared · ${pair.leftOnly} only A · ${pair.rightOnly} only B`}
      description="Each row compares the same source, fill and part under one known engine. Earlier turns require a shared batch and recorded order. Differences include action, skip reason or filled size.">
      {pair.versions.length ? <div className="overflow-auto">
        <table className="data-table">
          <thead><tr><th>Engine</th><th>Matched</th><th>Executed A / B</th><th>Technical A / B</th><th>Earlier turn A / B</th><th>Different outcomes</th></tr></thead>
          <tbody>{pair.versions.map(v => <tr key={v.engine}>
            <td>{v.engine}</td><td>{v.matched}</td><td>{v.leftExecuted ?? 0} / {v.rightExecuted ?? 0}</td>
            <td>{v.leftTechnical ?? 0} / {v.rightTechnical ?? 0}</td><td>
              {v.leftEarlier || v.rightEarlier ? `${v.leftEarlier ?? 0} / ${v.rightEarlier ?? 0}` : "N/A"}
            </td><td>{v.different ?? 0}</td>
          </tr>)}</tbody>
        </table>
      </div> : <p className="p-3.5 text-sm">No comparable decisions in this window.</p>}
      {pair.sharedMarket?.map(g => (
        <section key={g.account + g.engine} className="space-y-1.5 border-t border-line p-3.5 text-xs text-fg-3">
          <h3 className="font-semibold text-fg">Shared market · {g.account} · {g.engine}</h3>
          <p>Of {g.reserved} parts blocked by market reservation on the standard account, {g.increases} increased exposure on {g.account}.</p>
          <p>Opposite side {g.opposite} · Isolated margin {g.isolated} · Other outcomes {g.reserved - g.increases - g.opposite - g.isolated}</p>
          <p>Combined exposure measured on {g.measured} of {g.increases} increases.
            {g.measured > 0 && ` Peak gross ${formatUsd(g.peakGrossUsd)} · Peak margin ${formatUsd(g.peakMarginUsd)}.`}
          </p>
          <p>Account state and other rules can differ. These counts do not measure profitability.</p>
        </section>
      ))}
      <p className="p-3.5 text-xs text-fg-3">Excluded from matching · Unknown version {excluded.unknownVersion ?? 0} · Different versions {excluded.differentVersion ?? 0} · Conflicting inputs {excluded.inputMismatch ?? 0}</p>
    </Panel>
  );
}

export function Quality({ initialAccount }: { initialAccount?: string }) {
  const [query, setQuery] = useState<{ days: number; left?: string; right?: string }>({ days: 7, left: initialAccount });
  const [data, setData] = useState<Report | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setBusy(true);
    setError("");
    apiRequest<Report>("/paper-trading/quality", { params: query, signal })
      .then(result => { if (!signal.aborted) setData(result); })
      .catch(reason => { if (!signal.aborted) setError(errorMessage(reason, "Unable to load research data.")); })
      .finally(() => { if (!signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [query]);
  const [left, right] = data?.accounts ?? [];
  const labels = data?.accounts.map((a, i) => `${i ? "B" : "A"} · ${data.options.find(o => o.key === a.key)?.label ?? a.key}`) ?? [];
  const truncated = data?.accounts.some(a => a.truncated);
  return (
    <>
      <div className="flex flex-wrap items-end gap-3">
        {(["left", "right"] as const).map((field, i) => data?.accounts[i] && (
          <label key={field} className="min-w-0 flex-[1_1_14rem] text-xs text-fg-3">Account {i ? "B" : "A"}
            <select className="field mt-1 w-full" disabled={busy} value={data.accounts[i].key}
              onChange={e => setQuery({ days: query.days, left: left.key, right: right?.key, [field]: e.target.value })}>
              {data.options.map(o => <option key={o.key} value={o.key} disabled={o.key === data.accounts[1-i]?.key}>
                {o.label} · {o.experiment ? "Experiment" : "Standard"}
              </option>)}
            </select>
          </label>
        ))}
        {right && <button type="button" className={buttonClass({ size: "sm" })} disabled={busy}
          onClick={() => setQuery({ days: query.days, left: right.key, right: left.key })}>Swap accounts</button>}
        <label className="grid text-xs text-fg-3">Window
          <select className="field mt-1" disabled={busy} value={query.days}
            onChange={e => setQuery({ days: Number(e.target.value), left: left?.key, right: right?.key })}>
            {[1, 7, 30].map(d => <option key={d} value={d}>{d === 1 ? "24 hours" : `${d} days`}</option>)}
          </select>
        </label>
        <button type="button" className={buttonClass({ size: "sm" })} disabled={busy}
          onClick={() => setQuery(error ? { days: query.days } : { ...query })}>
          <RefreshCw className="size-4" /> {error ? "Reset selection" : "Refresh"}
        </button>
      </div>
      {busy ? <Spinner /> : error ? <Callout title="Quality report unavailable" tone="warning">{error}</Callout>
        : data && !left ? <Panel title="No paper accounts" description="Create a paper account to start collecting observations.">{null}</Panel>
        : data && <>
          {truncated && <Callout title="Partial decision history" tone="warning">
            Only the latest {data.limit} decision rows per account are included. Equity, exposure and funding use the full available history in the window. Shorten the window to compare decisions.
          </Callout>}
          <div className="grid gap-4 xl:grid-cols-2">
            {data.accounts.map((a,i) => <AccountQuality key={a.key} account={a} label={labels[i]} />)}
          </div>
          {data.comparison && <Comparison pair={data.comparison} />}
          <Panel title="Engine history" meta={`As of ${formatDateTime(data.asOf)}`}
            description="Grouped by engine across the window. Settings and source activity can vary within a version.">
            <div className="overflow-auto">
              <table className="data-table">
                <thead><tr><th>Account</th><th>Engine</th><th>Source dates</th><th>Policies</th><th>Parts</th><th>Executed</th><th>Technical</th><th>P95</th></tr></thead>
                <tbody>{data.accounts.map((a,i) => a.versions.map(v => <tr key={JSON.stringify([a.key,v.engine])}>
                  <td>{labels[i]}</td><td>{v.engine ?? "Unknown"}</td><td>{formatDateTime(v.first)} to {formatDateTime(v.last)}</td>
                  <td>{v.policies || "Unknown"}</td><td>{v.parts}</td><td>{v.counts.executed ?? 0}</td>
                  <td>{rate(v.counts.technical ?? 0, v.parts)}</td><td>{delay(v.p95Ms)}</td>
                </tr>))}</tbody>
              </table>
            </div>
          </Panel>
          <p className="text-xs leading-relaxed text-fg-3">
            P95 measures receipt to decision for timed realtime parts. Flips have two parts.
            Full closes include manual and forced exits. Signals and closes can be correlated.
            Returns and drawdown use available equity snapshots, which can miss intraday moves.
            Use controlled trials for strategy decisions.
          </p>
        </>}
    </>
  );
}
