"use client";

import { FlaskConical, RefreshCw } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { useConfirm } from "@/components/ui/client";
import { Badge, buttonClass, Callout, Meter, Panel, Spinner } from "@/components/ui/primitives";
import { formatBytes, formatDateTime, formatNumber, formatPercent, formatUsd } from "@/lib/format";
import { apiRequest, errorMessage } from "@/lib/http";

import { ForwardResults, type Diagnostics } from "./ForwardResults";

const endpoint = "/research/trials";
const choices = {
  A: "Ranking · Top ten vs ranks 11 to 20",
  B: "Minimum orders · Wait vs round up",
  C24: "Retained positions · Exit after 24 hours vs follow",
  C72: "Retained positions · Exit after 72 hours vs follow",
  D: "Diversification · Capped groups vs equal weights",
  E: "Selection · Adjusted returns vs low cost",
};
type Kind = keyof typeof choices;
type PairSide = {
  turnover: string | null; fees: string | null; maxDrawdown: string | null;
  excess: string | null; unfilled: number | null; retained: string | null;
};
type PairEvidence = {
  observed: boolean; matched: number | null; control: PairSide; candidate: PairSide;
  forcedExecutions: number | null; forcedCompletions: number | null; overdueSamples: number | null;
  forcedFeesUsd: string | null; forcedShortfallUsd: string | null; maxExitDelaySeconds: number | null;
  waitedForMinimum: number | null; enteredAfterWaiting: number | null; unfilledAfterWaiting: number | null;
};
type Review = {
  diagnostics?: Diagnostics | null;
  pair?: PairEvidence | null;
  verdict: string;
  reasons: string[];
  difference?: string | null;
  candidate?: string | null;
  control?: string | null;
  holdoutDifference?: string;
  holdoutNet?: string;
  withoutBestWeek?: string;
  withoutBestWallet?: string;
  passive?: string | null;
  intervals?: Record<string, { low: string; high: string }>;
  lossesUsd?: Record<string, string>;
  lossUsd?: string | null;
  maxExcluded?: string;
  regimes?: string[];
  worstP95Ms?: number | null;
  stressDifferences?: Record<string, string>;
};
type Trial = {
  id: string;
  kind: Kind;
  status: string;
  stage: string;
  trialNumber: number;
  registered: number;
  fingerprint: string;
  lossBudgetUsd: string;
  accounts: Record<string, string>;
  currentWeek: number;
  totalWeeks: number;
  completedWeeks: number;
  closed: number;
  samples: number;
  end: number | null;
  due: number;
  observed: number | null;
  result: Review | null;
};
type Dashboard = {
  evidence?: Evidence;
  blocked: string | null;
  trials: Trial[];
  engineering: string[];
  parityGaps: string[];
  now: number;
};

type SelectionGroup = {
  wallets: number; covered: number; closed: number; timed: number; within10s: number; positiveShare: number | null;
};
type Selection = {
  windowDays: number; slots: number; eligible: number;
  active: SelectionGroup; unselected: SelectionGroup;
  churn: { entered: number; left: number; previous: string } | null;
};

function SelectionEvidence({ data }: { data: Selection }) {
  const { active, slots, churn } = data;
  return (
    <div className="space-y-2 border-t border-line pt-3">
      <h3 className="text-sm font-medium text-fg">Before selection · {data.windowDays} days</h3>
      <p>{data.eligible} eligible sources · {Math.max(0, slots - active.wallets)} of {slots} slots empty · {churn
        ? `${churn.entered} joined and ${churn.left} left since ${formatDateTime(churn.previous)}`
        : "No comparable prior selection"}</p>
      <div className="overflow-auto">
        <table className="data-table">
          <thead><tr><th>Group</th><th>Sources with timing</th><th>Timed closures</th><th>Within 10 s</th><th>Share of gains within 10 s</th></tr></thead>
          <tbody>{(["active", "unselected"] as const).map(key => {
            const row = data[key];
            return <tr key={key}><td>{key === "active" ? "Selected" : "Eligible, unselected"}</td>
              <td>{row.covered} / {row.wallets}</td><td>{row.timed} / {row.closed}</td>
              <td>{row.timed ? row.within10s : "Unavailable"}</td>
              <td>{row.positiveShare == null ? "Unavailable" : formatPercent(row.positiveShare)}</td></tr>;
          })}</tbody>
        </table>
      </div>
      <p>Only synchronized histories from the same score run count. Gains include profitable timed source trades only.
        Small samples and gaps limit comparisons. These figures do not affect selection.</p>
    </div>
  );
}

type Evidence = {
  selection?: Selection | null;
  apiHistory: boolean; apiTrials: boolean; live: boolean; accountsEnabled: boolean;
  scoredAt: string | null; selectedAt: string | null; members: number;
  selected: number; activated: number; linked: number; issues: string[];
  decisions: number; clocks: number; books: number; historyBytes: number; databaseBytes: number;
};

function TrialEvidence({ data }: { data: Evidence }) {
  const flag = (value: boolean) => value ? "On" : "Off";
  return (
    <Panel title="Research data in this database" description="Checks the latest scoring run and selection. Existing account comparisons are available in Data quality."
      actions={<Link className={buttonClass({ size: "sm" })} href="/research/quality">Data quality</Link>}>
      <div className="space-y-3 p-4 text-xs text-fg-3">
        <p>API settings · Decision history {flag(data.apiHistory)} · Registration {flag(data.apiTrials)} · Paper copying {flag(data.accountsEnabled)} · Live trading {flag(data.live)}</p>
        <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <div><dt>Latest score run</dt><dd className="text-sm text-fg">{data.scoredAt ? formatDateTime(data.scoredAt) : "Unavailable"}</dd>{data.members} members</div>
          <div><dt>Selection</dt><dd className="text-sm text-fg">{data.selectedAt ? formatDateTime(data.selectedAt) : "Unavailable"}</dd>{data.linked} of {data.selected} active sources linked · {data.activated} activated</div>
          <div><dt>Recent evidence</dt><dd className="text-sm text-fg">{data.clocks} of {data.decisions} decisions with clocks</dd>{data.books} order books · Up to 500 events in 24h</div>
          <div><dt>History storage</dt><dd className="text-sm text-fg">{formatBytes(data.historyBytes)}</dd>{formatBytes(data.databaseBytes)} database total</div>
        </dl>
        {data.issues.length > 0 && <p className="text-warning">{data.issues.join(" · ")}</p>}
        {data.selection ? <SelectionEvidence data={data.selection} /> :
          <p>Comparing selected and unselected sources requires a matching selection with recorded trade durations.</p>}
        <p>Check worker settings, API capacity and backup space before enrollment. Daily scores cannot reconstruct missing selection history.</p>
      </div>
    </Panel>
  );
}

function paired(kind: Kind) {
  return kind === "B" || kind === "C24" || kind === "C72";
}

function metric(kind: Kind) {
  if (kind === "D") return "Worst weekly return";
  if (kind.startsWith("C")) return "Worst 24-hour return";
  return kind === "B" ? "Net return" : "Mean weekly net return";
}

const label = (name: string) => name.replaceAll("_", " ");
const delta = (value?: string | null) => value == null ? "Unavailable" : `${(Number(value) * 100).toFixed(3)} pp`;
const percent = (value?: string | null) => formatPercent(value, { decimals: 3 });

function PairResults({ pair, waiting }: { pair: PairEvidence; waiting: boolean }) {
  return (
    <div className="space-y-2 text-xs text-fg-2">
      {!pair.observed && <p className="text-warning">Rule untested · {waiting ? "No minimum order wait" : "No timeout execution"} observed.</p>}
      <details>
        <summary className="cursor-pointer font-medium text-fg">Pair details · {pair.matched ?? "-"} matched parts</summary>
        <div className="my-2 overflow-auto">
          <table className="data-table">
            <thead><tr><th>Account</th><th>Turnover</th><th>Fees</th><th>Drawdown</th><th>Unfilled</th><th>{waiting ? "Excess" : "Retained USD·h"}</th></tr></thead>
            <tbody>{(["control", "candidate"] as const).map(name => {
              const side = pair[name];
              return <tr key={name}><td>{name}</td><td>{formatUsd(side.turnover)}</td><td>{formatUsd(side.fees)}</td>
                <td>{formatPercent(side.maxDrawdown)}</td><td>{side.unfilled ?? "-"}</td>
                <td>{waiting ? formatUsd(side.excess) : formatNumber(side.retained)}</td></tr>;
            })}</tbody>
          </table>
        </div>
        {waiting ? <p>Waited {pair.waitedForMinimum ?? "-"} · Entered later {pair.enteredAfterWaiting ?? "-"} · Still unfilled {pair.unfilledAfterWaiting ?? "-"}</p>
          : <p>Forced executions {pair.forcedExecutions ?? "-"} · Completed {pair.forcedCompletions ?? "-"} · Overdue samples {pair.overdueSamples ?? "-"}
            {pair.observed && ` · Fees ${formatUsd(pair.forcedFeesUsd)} · Shortfall ${formatUsd(pair.forcedShortfallUsd)} · Max delay ${formatNumber(pair.maxExitDelaySeconds)} s`}</p>}
      </details>
    </div>
  );
}

function Results({ trial }: { trial: Trial }) {
  const result = trial.result;
  if (!result) return null;
  return (
    <div className="mt-3 space-y-3">
      <div className="flex flex-wrap gap-2">
        <Badge tone={result.verdict === "simplify" ? "warning" : "neutral"}>{label(result.verdict)}</Badge>
        {result.reasons.map((reason, i) => <span className="text-sm text-fg-2" key={i}>{label(reason)}</span>)}
      </div>
      {result.difference != null ? (
        <dl className="grid gap-3 text-sm tabular-nums sm:grid-cols-3">
          <div><dt className="text-xs text-fg-3">{metric(trial.kind)} difference</dt><dd>{delta(result.difference)}</dd></div>
          <div><dt className="text-xs text-fg-3">{paired(trial.kind) ? "Candidate net" : "Candidate weekly mean"}</dt><dd>{percent(result.candidate)}</dd></div>
          <div><dt className="text-xs text-fg-3">{paired(trial.kind) ? "Control net" : "Control weekly mean"}</dt><dd>{percent(result.control)}</dd></div>
        </dl>
      ) : null}
      {result.lossUsd != null ? <p className="text-xs text-fg-2">Peak loss {formatUsd(result.lossUsd)}</p> : null}
      {result.pair && <PairResults pair={result.pair} waiting={trial.kind === "B"} />}
      {trial.status === "complete" && result.diagnostics && <ForwardResults data={result.diagnostics} />}
      {result.intervals ? (
        <>
          <div className="overflow-x-auto">
            <table className="data-table">
              <thead><tr><th>Paired blocks</th><th className="num">Adjusted lower bound</th><th className="num">Upper bound</th></tr></thead>
              <tbody>
                {Object.entries(result.intervals).map(([length, bounds]) => (
                  <tr key={length}>
                    <td>{length} {length === "1" ? "week" : "weeks"}</td>
                    <td className="num">{delta(bounds.low)}</td>
                    <td className="num">{delta(bounds.high)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="space-y-1 text-xs tabular-nums text-fg-2">
            <p>BTC regimes · {result.regimes?.join(", ")} · Highest exclusion share {percent(result.maxExcluded)}
              {result.worstP95Ms != null ? ` · Slowest weekly p95 ${(result.worstP95Ms / 1000).toFixed(1)} s` : null}</p>
            <p>Weekly benchmarks · Cash 0% · BTC adjusted for risk {percent(result.passive)}</p>
            <p>Final holdout · Net {percent(result.holdoutNet)} · Difference {delta(result.holdoutDifference)}</p>
            <p>Difference without best week {delta(result.withoutBestWeek)} · Without best wallet {delta(result.withoutBestWallet)}</p>
            <p>Stressed differences · Double slippage {delta(result.stressDifferences?.doubleSlippage)}
              {" · "}Delayed {delta(result.stressDifferences?.delay)} · Missing liquidity {delta(result.stressDifferences?.liquidity)}</p>
            <p>Peak loss · Base {formatUsd(result.lossesUsd?.base)} · Double slippage {formatUsd(result.lossesUsd?.doubleSlippage)}
              {" · "}Delayed {formatUsd(result.lossesUsd?.delay)} · Missing liquidity {formatUsd(result.lossesUsd?.liquidity)}</p>
          </div>
        </>
      ) : null}
    </div>
  );
}

function AccountLinks({ trial }: { trial: Trial }) {
  return (
    <div className="flex flex-wrap gap-4 text-sm">
      {Object.entries(trial.accounts).map(([role, key]) => (
        <Link key={role} href={`/research?account=${encodeURIComponent(key)}`} className="underline underline-offset-2">
          {role} · {key}
        </Link>
      ))}
    </div>
  );
}

function newId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0,8), hex.slice(8,12), hex.slice(12,16), hex.slice(16,20), hex.slice(20)].join("-");
}

export function Trials() {
  const confirm = useConfirm();
  const [data, setData] = useState<Dashboard | null>(null);
  const [kind, setKind] = useState<Kind>("C24");
  const [budget, setBudget] = useState("");
  const [busy, setBusy] = useState(false);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pending = useRef<string | null>(null);
  const serial = useRef(0);
  const running = data?.trials.find((t) => t.status === "running");
  const refresh = useCallback(async () => {
    const current = ++serial.current;
    try {
      const response = await apiRequest<Dashboard>(endpoint);
      if (current === serial.current) {
        setData(response);
        setOffline(false);
        if (response.trials.some((trial) => trial.id === pending.current)) pending.current = null;
      }
    } catch {
      if (current === serial.current) setOffline(true);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, 15000);
    return () => window.clearInterval(id);
  }, [refresh]);

  const valid = /^\d+(\.\d{1,2})?$/.test(budget) && Number(budget) > 0 && Number(budget) <= 1000;
  const description = paired(kind)
    ? "Creates and starts two fresh $1,000 paper accounts for seven days. The study stops new entries at the end. Manage open positions separately."
    : "Observes public activity every five minutes. One warmup week, 12 validation weeks, one gap week and four reserved weeks. No trading accounts are created.";

  async function submit() {
    if (!data || busy || data.blocked || offline || (!running && !valid)) return;
    const ok = await confirm(running ? {
      title: "Cancel this trial?",
      body: paired(running.kind)
        ? "Stop new entries on the enrolled pair. Open positions can still close. This trial stays in the register."
        : "End collection and retain the incomplete run in the register.",
      confirmLabel: "End trial", tone: "danger",
    } : {
      title: `Start study ${kind}?`,
      body: `${choices[kind]}. ${description} Frozen loss budget ${formatUsd(budget)}. This threshold is checked only at review.`,
      confirmLabel: "Confirm study",
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      if (running) {
        await apiRequest(`${endpoint}/${running.id}/cancel`, { method: "POST" });
      } else {
        pending.current ??= newId();
        await apiRequest(endpoint, { method: "POST", body: { requestId: pending.current, kind, lossBudgetUsd: budget, confirmed: true } });
        setBudget("");
      }
      pending.current = null;
    } catch (reason) {
      setError(errorMessage(reason, "Trial action failed."));
    } finally {
      await refresh();
      setBusy(false);
    }
  }

  return (
    <>
      {offline || error ? <Callout title="Check trial status" tone="negative">{error ?? "Connection lost. Retrying."}</Callout> : null}
      {data?.blocked ? <Callout title="Read only" tone="warning">{data.blocked}</Callout> : null}
      {data?.evidence && <TrialEvidence data={data.evidence} />}
      <Panel title={running ? `Trial ${running.trialNumber} · ${choices[running.kind]}` : "New controlled trial"}
        actions={<button type="button" className={buttonClass({ size: "sm" })} onClick={() => void refresh()}>
          <RefreshCw className="size-3.5" aria-hidden="true" /> Refresh
        </button>}>
        {!data ? <div className="p-4">{offline ? "Trial register unavailable" : <Spinner />}</div> : running ? (
          <div className="space-y-3 p-4 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge>{label(running.stage)}</Badge>
              <span>Week {running.currentWeek} of {running.totalWeeks}</span>
              <span className="text-fg-3">Loss budget {formatUsd(running.lossBudgetUsd)}</span>
              {data.now > running.due + 300000 ? <Badge tone="warning">Update overdue</Badge> : null}
            </div>
            <Meter label="Trial progress" value={Math.min(1, (running.completedWeeks + (running.end ?
              Math.max(0, 1 - (running.end - data.now) / 604800000) : 0)) / running.totalWeeks)} />
            <p className="text-xs text-fg-2">Registered {formatDateTime(new Date(running.registered))}
              {running.end ? ` · Window ends ${formatDateTime(new Date(running.end))}` : " · Waiting for selection"}</p>
            {!paired(running.kind) ? (
              <p>{running.samples} observations this week · {running.closed} of 100 required closed source positions in validation.
                Results stay hidden until the last week ends.</p>
            ) : (
              <>
                <AccountLinks trial={running} />
                {data.now - (running.observed ?? running.registered) > 3600000 ?
                  <Callout title="Check paper sampling" tone="warning">No recent measurement for both accounts. Verify the research workers.</Callout> : null}
                <p className="text-xs text-fg-2">
                  {running.observed ? `Both accounts sampled through ${formatDateTime(new Date(running.observed))}` : "Waiting for both accounts to be sampled."}
                  {" "}Review any remaining positions when the pair ends.
                </p>
              </>
            )}
            <button type="button" className={buttonClass({ size: "sm" })} onClick={() => void submit()}
              disabled={Boolean(data.blocked) || offline || busy}>Cancel trial</button>
          </div>
        ) : (
          <form className="space-y-3 p-4 text-sm" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
            <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_13rem_auto] md:items-end">
              <label className="grid gap-1">Comparison
                <select className="field min-w-0" value={kind} disabled={busy} onChange={(event) => {
                  pending.current = null;
                  setKind(event.target.value as Kind);
                }}>
                  {Object.entries(choices).map(([id, name]) => <option key={id} value={id}>{id} · {name}</option>)}
                </select>
              </label>
              <label className="grid gap-1">Loss budget (USD)
                <input type="number" className="field" placeholder="0.01 to 1,000" min="0.01" max="1000" step="0.01"
                  value={budget} required disabled={busy} onChange={(event) => { pending.current = null; setBudget(event.target.value); }} />
              </label>
              <button type="submit" className={buttonClass({ variant: "primary" })}
                disabled={Boolean(data.blocked) || offline || busy || !valid}>
                {busy ? <Spinner /> : <FlaskConical className="size-4" aria-hidden="true" />} Start trial
              </button>
            </div>
            <p className="text-fg-2">{description}</p>
            {!paired(kind) ? (
              <p className="text-xs text-fg-3">
                Review requires 100 closed source positions, more than one BTC regime and positive lower bounds
                across 1, 2 and 4-week blocks. The last four weeks test the frozen comparison separately.
              </p>
            ) : null}
            <p className="text-xs text-fg-3">Primary measure · {metric(kind)} difference on $1,000. The loss budget is checked during evaluation only.</p>
          </form>
        )}
      </Panel>
      {data ? (
        <>
          <Panel title="Trial register" meta="Latest 50 runs">
            {data.trials.length === 0 ? <p className="p-4 text-sm text-fg-3">No controlled trials registered.</p> : null}
            {data.trials.map((trial) => (
              <details key={trial.id} className="border-b border-line p-3.5 text-sm last:border-0">
                <summary className="cursor-pointer">
                  <span className="mr-3 font-medium">#{trial.trialNumber} · {choices[trial.kind]}</span>
                  <Badge>{trial.status}</Badge>{" "}
                  {trial.result ? <Badge>{label(trial.result.verdict)}</Badge> : null}
                </summary>
                <p className="my-2 text-xs text-fg-3">{formatDateTime(new Date(trial.registered))} · {formatUsd(trial.lossBudgetUsd)} loss budget · {trial.completedWeeks} completed weeks</p>
                {trial.status !== "running" ? <AccountLinks trial={trial} /> : null}
                <Results trial={trial} />
                <p className="mt-3 break-all font-mono text-xs text-fg-3">Protocol SHA-256 · {trial.fingerprint}</p>
              </details>
            ))}
          </Panel>
          <Panel title="Live trading remains locked out of research" description="No result can start live trading. These checks require separate evidence and human approval.">
            <div className="p-3.5 text-sm text-fg-2">
              <p>{data.engineering.map(label).join(" · ")}</p>
              <details className="mt-2">
                <summary className="cursor-pointer">{data.parityGaps.length} unresolved paper and live differences</summary>
                <ul className="mt-2 list-inside list-disc">{data.parityGaps.map((gap) => <li key={gap}>{label(gap)}</li>)}</ul>
              </details>
            </div>
          </Panel>
        </>
      ) : null}
    </>
  );
}
