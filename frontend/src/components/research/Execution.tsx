import { formatNumber, formatSignedUsd, formatUsd } from "@/lib/format";

type Origin = { engine: string | null; path: string };
type Counts = Origin & {
  parts: number; prevented: number; uncertain: number; entries: number;
  bookEntries?: number; medianDepthUsd?: string | number | null;
  verifiedOpen: number; closedEvidence: number; classified: number; late: number;
  timed: number; p50Ms: number | null; p95Ms: number | null; p99Ms: number | null;
  fullCloses: number; flatTimed: number; flatP95Ms: number | null;
  executed: number; priced: number; shortfallUsd: string | number | null; requested: number; partial: number;
};
type Funding = Origin & { enabled: number; unresolved: number; hours: number };
export type ExecutionReport = { execution?: Counts[]; fundingOrigins?: Funding[] };

function duration(ms: number | null) {
  return ms === null ? "N/A" : `${formatNumber(ms, 1)} ms`;
}

function origin(group: Origin) {
  return `${group.engine ?? "Unknown engine"} · ${group.path}`;
}

export function Execution({ execution, fundingOrigins }: ExecutionReport) {
  if (!execution?.length && !fundingOrigins?.length) return null;
  return (
    <section className="space-y-2 border-b border-line p-3.5 text-xs text-fg-3">
      <h3 className="font-semibold text-fg">Execution by engine and path</h3>
      <p>Source decisions and IOC retries in the selected window. Expand a group for timing and fill coverage.</p>
      {execution?.map(group => (
        <div key={origin(group)} className="rounded-lg border border-line p-2.5">
          <details>
            <summary className="cursor-pointer break-words font-medium text-fg">
              {origin(group)} · {group.parts} parts
            </summary>
            <div className="mt-2 space-y-1.5 tabular-nums">
              <p>Receipt to decision · {group.timed} of {group.parts} timed</p>
              <p className="text-fg">P50 {duration(group.p50Ms)} · P95 {duration(group.p95Ms)} · P99 {duration(group.p99Ms)}</p>
              <p>Source close to flat P95 · {duration(group.flatP95Ms)} · {group.flatTimed} of {group.fullCloses} full exits timed</p>
              <p>Source verified open · {group.verifiedOpen} of {group.entries} increases</p>
              <p>Median visible depth · {group.medianDepthUsd == null ? "N/A" : formatUsd(group.medianDepthUsd)} · {group.bookEntries ?? 0} of {group.entries} increases.
                Captured asks for buys and bids for sells, before consumption and price limits.</p>
              {group.closedEvidence > 0 && <p className="text-negative">{group.closedEvidence} increases with confirmed closed evidence</p>}
              <p>Partial fills · {group.partial} of {group.requested} known requests · {group.executed} fills</p>
              <p>Price shortfall · {group.priced ? formatSignedUsd(group.shortfallUsd) : "N/A"} · {group.priced} of {group.executed} priced. Positive means worse.</p>
            </div>
          </details>
          <p className="mt-2">Skipped · {group.prevented} confirmed closed · {group.uncertain} uncertain</p>
          <p className={group.late ? "mt-1 text-warning" : "mt-1"}>
            After reconstructed close · {group.late} of {group.classified} classified increases · {group.entries - group.classified} unknown
          </p>
        </div>
      ))}
      {!!fundingOrigins?.length && <>
        <h3 className="pt-1 font-semibold text-fg">Funding by opening engine and path</h3>
        {fundingOrigins.map(group => <p key={origin(group)} className="break-words tabular-nums">
          {origin(group)} · {group.unresolved} of {group.enabled} unresolved across {group.hours} hourly boundaries
        </p>)}
      </>}
    </section>
  );
}
