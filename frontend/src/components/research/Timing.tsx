"use client";

import { RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";

import { buttonClass, Callout, Meter, Panel, Spinner, Stat, StatStrip } from "@/components/ui/primitives";
import { formatDateTime, formatDuration, formatInteger, formatPercent } from "@/lib/format";
import { apiRequest, errorMessage } from "@/lib/http";

type Distribution = { p50Ms: number | null; p95Ms: number | null };
type Threshold = { ms: number; closed: number; positiveShare: number | null };
type Report = {
  days: number; asOf: string; enabled: number; synced: number; limit: number; truncated: boolean;
  closures: number; sources: number; valid: number; holding: Distribution; thresholds: Threshold[];
  matched: number; ambiguous: number; missingClocks: number; timed: number; timedSources: number;
  withDepth: number; executed: number; lateWithEntry: number; beforeReceipt: number; beforeDecision: number;
  receipt: Distribution; processing: Distribution; decision: Distribution;
};

function share(part: number, total: number) {
  return total ? formatPercent(part / total) : "N/A";
}

type TimingProps = { data: Report; cutoff: number; setCutoff: (ms: number) => void };

function HoldingTimes({ data, cutoff, setCutoff }: TimingProps) {
  const point = data.thresholds.find(t => t.ms === cutoff) ?? data.thresholds[0];
  return (
    <Panel title="Source holding times"
      description="Choose a time after the source opened. Both bars include positions closed at or before that time.">
      <div className="space-y-5 p-4 text-sm">
        <div role="group" aria-label="Holding time limit" className="flex flex-wrap gap-1.5">
          {data.thresholds.map(t => (
            <button type="button" key={t.ms} aria-pressed={point.ms === t.ms}
              className={buttonClass({ size: "sm", variant: point.ms === t.ms ? "primary" : "secondary" })}
              onClick={() => setCutoff(t.ms)}>
              {formatDuration(t.ms)}
            </button>
          ))}
        </div>
        <div aria-live="polite" className="space-y-4 tabular-nums">
          <div className="space-y-2">
            <div className="flex flex-wrap justify-between gap-1">
              <span>Closed within {formatDuration(point.ms)}</span>
              <strong>{formatInteger(point.closed)} of {formatInteger(data.valid)} · {share(point.closed, data.valid)}</strong>
            </div>
            <Meter tone="info" className="h-2" label="Share of closed positions" value={point.closed / data.valid} />
          </div>
          <div className="space-y-2">
            <div className="flex flex-wrap justify-between gap-1">
              <span>Share of source profits</span>
              <strong>{point.positiveShare === null ? "No winning trades" : formatPercent(point.positiveShare, { decimals: 2 })}</strong>
            </div>
            {point.positiveShare !== null && <Meter tone="positive" className="h-2" label="Share of source profits" value={point.positiveShare} />}
          </div>
        </div>
        <p className="text-xs leading-relaxed text-fg-3">
          Profit share uses positive source results after fees, before funding. Larger positions can dominate.
          These figures describe the sources. They cannot establish a copier’s return.
        </p>
      </div>
    </Panel>
  );
}

function DecisionTimes({ data: d }: { data: Report }) {
  const steps = [
    ["Opening to receipt", d.receipt],
    ["Receipt to decision", d.processing],
    ["Opening to decision", d.decision],
  ] as const;
  return (
    <Panel title="First realtime decision"
      description="One observation per opening across paper accounts, including skips. Each interval has its own percentiles.">
      {!d.timed ? <p className="p-4 text-sm text-fg-3">No matched openings with usable clocks.</p> : <>
        <div className="overflow-auto">
          <table className="data-table">
            <thead><tr><th>Interval</th><th>Median</th><th>P95</th></tr></thead>
            <tbody>{steps.map(([name, metric]) => (
              <tr key={name}><td>{name}</td><td>{formatDuration(metric.p50Ms)}</td><td>{formatDuration(metric.p95Ms)}</td></tr>
            ))}</tbody>
          </table>
        </div>
        <div className="space-y-2 p-4 text-sm tabular-nums">
          <p>Closed before receipt · <strong>{formatInteger(d.beforeReceipt)}</strong></p>
          <p>Closed from receipt to first decision · <strong>{formatInteger(d.beforeDecision - d.beforeReceipt)}</strong></p>
          <p>Still open or closed at the decision timestamp · <strong>{formatInteger(d.timed - d.beforeDecision)}</strong></p>
          <p className="border-t border-line pt-2 text-xs leading-relaxed text-fg-3">
            {formatInteger(d.executed)} of {formatInteger(d.timed)} timed openings had a paper entry.
            {d.beforeDecision > 0 && ` Of the ${formatInteger(d.beforeDecision)} already closed before the first decision, ${formatInteger(d.lateWithEntry)} had an entry and ${formatInteger(d.beforeDecision - d.lateWithEntry)} were skipped on every matching account.`}
          </p>
        </div>
      </>}
    </Panel>
  );
}

function TimingResults({ data: d, cutoff, setCutoff }: TimingProps) {
  return (
    <>
      {d.truncated && <Callout title="Partial history" tone="warning">
        Showing the newest {formatInteger(d.limit)} closures. Select a shorter window for fuller coverage.
      </Callout>}
      <StatStrip>
        <Stat label="Source positions closed" value={formatInteger(d.closures)} sub={`${d.sources} sources with closures`} />
        <Stat label="Median holding time" value={formatDuration(d.holding.p50Ms)}
          sub={d.valid ? `P95 ${formatDuration(d.holding.p95Ms)}` : "No usable durations"} />
        <Stat label="Timed openings" value={formatInteger(d.timed)} sub={`${d.timedSources} sources with clocks`} />
        <Stat label="Closed before decision" value={share(d.beforeDecision, d.timed)}
          sub={d.timed ? `${d.beforeDecision} of ${d.timed} timed openings` : "No measured decisions"} />
      </StatStrip>
      {d.valid ? <div className="grid gap-4 lg:grid-cols-2">
        <HoldingTimes data={d} cutoff={cutoff} setCutoff={setCutoff} />
        <DecisionTimes data={d} />
      </div> : <Callout title="No usable holding times">Try a longer window or check source synchronization.</Callout>}
      <Panel title="Observation coverage" meta={`As of ${formatDateTime(d.asOf)}`}
        description="Currently enabled sources with synchronized trades. The window uses the source closing time.">
        <div className="grid gap-4 p-4 text-sm tabular-nums md:grid-cols-3">
          <div><h3 className="font-medium">Sources</h3>
            <p>{d.synced} of {d.enabled} synchronized</p>
            <p>{d.valid} of {d.closures} durations usable</p>
          </div>
          <div><h3 className="font-medium">Realtime openings</h3>
            <p>{d.matched} matched · {d.ambiguous} ambiguous</p>
            <p>{d.valid - d.matched - d.ambiguous} without a match</p>
          </div>
          <div><h3 className="font-medium">Matched evidence</h3>
            <p>{d.missingClocks} with incomplete or conflicting clocks</p>
            <p>{d.withDepth} of {d.matched} with recorded depth</p>
          </div>
        </div>
        <p className="border-t border-line p-4 text-xs leading-relaxed text-fg-3">
          Today’s watchlist may differ from earlier selections. Only recorded realtime opening decisions
          can be matched. Recovery and later additions are excluded. Results can span engine versions.
          Reconstructed closes do not prove the copier knew about a close at decision time.
        </p>
      </Panel>
    </>
  );
}

export function Timing() {
  const [query, setQuery] = useState({ days: 7 });
  const [cutoff, setCutoff] = useState(2000);
  const [data, setData] = useState<Report | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setError("");
    setData(null);
    apiRequest<Report>("/research/timing", { params: query, signal })
      .then(result => { if (!signal.aborted) setData(result); })
      .catch(reason => { if (!signal.aborted) setError(errorMessage(reason, "Unable to load copy timing.")); });
    return () => controller.abort();
  }, [query]);
  return (
    <>
      <div className="flex flex-wrap items-end gap-3">
        <label className="grid gap-1 text-xs text-fg-3">Window
          <select className="field" value={query.days} onChange={e => setQuery({ days: Number(e.target.value) })}>
            <option value="1">24 hours</option><option value="7">7 days</option><option value="30">30 days</option>
          </select>
        </label>
        <button type="button" className={buttonClass({ size: "sm" })} onClick={() => setQuery({ ...query })}>
          <RefreshCw className="size-4" aria-hidden="true" /> Refresh
        </button>
      </div>
      {error ? <Callout title="Copy timing unavailable" tone="warning">{error}</Callout>
        : data ? <TimingResults data={data} cutoff={cutoff} setCutoff={setCutoff} /> : <Spinner />}
    </>
  );
}
