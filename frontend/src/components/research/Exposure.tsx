import type { ReactNode } from "react";

import { Badge } from "@/components/ui/primitives";
import { formatDateTime, formatNumber, formatPercent, formatSignedUsd, formatUsd } from "@/lib/format";

type Amount = string | number;

type Result = {
  firstMark: string;
  lastMark: string;
  partialWindow: boolean;
  equityChange: Amount;
  netTradingReturn?: Amount | null;
  realized: Amount;
  unrealizedChange: Amount;
  fees: Amount;
  funding: Amount;
  external: Amount;
  residual: Amount;
  carried: Amount | null;
  new: Amount | null;
  unassigned: Amount;
  partial: boolean;
};

type Selection = {
  positions: number;
  gross: Amount;
  outside: Amount;
  outsideCount: number;
  unknown: Amount;
  unknownCount: number;
  outsideShare: Amount | null;
  largestSourceShare: Amount | null;
  largestMarket: string | null;
  largestMarketShare: Amount | null;
};

type Exposure = {
  at: string;
  latest: Selection | null;
  gaps: boolean;
  sampleHours: Amount;
  coveredHours: Amount;
  outsideHours: Amount | null;
  notionalHours: Amount | null;
};

export type AccountExposure = {
  result?: Result | null;
  exposure?: Exposure | null;
  pendingExits?: number;
  exitOnly?: boolean;
  exitOnlyReason?: string | null;
};

function Line({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-wrap justify-between gap-x-3 gap-y-0.5">
      <dt>{label}</dt>
      <dd className="min-w-0 break-words text-fg tabular-nums">{children}</dd>
    </div>
  );
}

function WindowResult({ result }: { result: Result }) {
  return (
    <section className="space-y-2 border-b border-line p-3.5 text-xs text-fg-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="font-semibold text-fg">Change in marked equity</h3>
        <span className="text-sm font-semibold text-fg tabular-nums">{formatSignedUsd(result.equityChange)}</span>
      </div>
      <p>{formatDateTime(result.firstMark)} to {formatDateTime(result.lastMark)}</p>
      {result.partialWindow && <p className="text-warning">The breakdown covers only part of the return period.</p>}
      <dl className="space-y-1.5">
        <Line label="Positions held at first mark">{formatSignedUsd(result.carried)}</Line>
        <Line label="Positions opened since">{formatSignedUsd(result.new)}</Line>
        {result.partial && <Line label="Unassigned trading result">{formatSignedUsd(result.unassigned)}</Line>}
        <Line label="External flows and adjustments">{formatSignedUsd(result.external)}</Line>
        {Math.abs(Number(result.residual)) > 0.01 &&
          <Line label="Unexplained difference">{formatSignedUsd(result.residual)}</Line>}
      </dl>
      {result.partial && <p className="text-warning">Position totals are incomplete. Unassigned activity is shown separately.</p>}
      <details>
        <summary className="cursor-pointer font-medium text-fg">How the change reconciles</summary>
        <dl className="mt-2 space-y-1.5 border-l border-line pl-3">
          <Line label="Realized P&L">{formatSignedUsd(result.realized)}</Line>
          <Line label="Change in unrealized P&L">{formatSignedUsd(result.unrealizedChange)}</Line>
          <Line label="Fees">{formatSignedUsd(-Number(result.fees))}</Line>
          <Line label="Net funding">{formatSignedUsd(result.funding)}</Line>
          <Line label="External flows and adjustments">{formatSignedUsd(result.external)}</Line>
          <Line label="Residual">{formatSignedUsd(result.residual)}</Line>
        </dl>
      </details>
    </section>
  );
}

function SelectionBar({ selection }: { selection: Selection }) {
  const { gross, outside, unknown } = selection;
  if (!Number(gross)) return <p>Flat at this sample. Exposure shares are unavailable.</p>;
  const allUnknown = selection.unknownCount === selection.positions;
  const weights = [
    { label: "Selected", amount: Number(gross) - Number(outside) - Number(unknown), color: "bg-info" },
    { label: "Outside selection", amount: Number(outside), color: "bg-warning" },
    { label: "Unknown", amount: Number(unknown), color: "bg-fg-4" },
  ];
  return (
    <>
      <div aria-hidden="true" className="flex h-2 overflow-hidden rounded-full bg-surface-2">
        {weights.map(w => <span key={w.label} className={w.color} style={{ flexGrow: Math.max(0, w.amount) }} />)}
      </div>
      {allUnknown ? <p>Selection unknown for all {selection.positions} positions.</p> : <ul className="flex flex-wrap gap-x-4 gap-y-1">
        {weights.map(w => <li key={w.label} className="tabular-nums">
          <span className={`mr-1.5 inline-block size-2 rounded-full ${w.color}`} />
          {w.label} {formatUsd(w.amount)}
        </li>)}
      </ul>}
      {selection.unknownCount > 0 && !allUnknown && <p className="text-warning">Selection history is incomplete. The outside share is unavailable.</p>}
      <dl className="space-y-1.5">
        <Line label={selection.unknownCount && !allUnknown ? "Known outside" : "Outside selection"}>
          {!allUnknown && <>{selection.outsideCount} of {selection.positions} positions · </>}
          {selection.outsideShare === null ? "N/A" : formatPercent(selection.outsideShare)}
        </Line>
        <Line label="Largest source share">{formatPercent(selection.largestSourceShare)}</Line>
        <Line label="Largest market share">
          {selection.largestMarket && <>{selection.largestMarket} · </>}{formatPercent(selection.largestMarketShare)}
        </Line>
      </dl>
    </>
  );
}

export function ExposureDetails({ account }: { account: AccountExposure }) {
  const { result, exposure } = account;
  if (result === undefined && exposure === undefined) return null;
  const latest = exposure?.latest;
  return (
    <>
      {result ? <WindowResult result={result} /> : (
        <p className="border-b border-line p-3.5 text-xs text-fg-3">Result breakdown needs two matching equity samples.</p>
      )}
      <section className="space-y-2 border-b border-line p-3.5 text-xs text-fg-3">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="font-semibold text-fg">Gross exposure</h3>
          <span className="text-sm font-semibold text-fg tabular-nums">{latest ? formatUsd(latest.gross) : "N/A"}</span>
        </div>
        {exposure && <p>Sampled {formatDateTime(exposure.at)}</p>}
        {latest ? <SelectionBar selection={latest} /> : <p>No usable selection and mark sample.</p>}
        {exposure && (
          <div className="space-y-1.5 border-t border-line pt-2">
            {exposure.outsideHours !== null && <dl className="space-y-1.5">
              <Line label="Time outside selection">{formatNumber(exposure.outsideHours)} h</Line>
              <Line label="Outside notional-hours">{formatNumber(exposure.notionalHours)} USD·h</Line>
            </dl>}
            <p>Selection coverage {formatNumber(exposure.coveredHours)} of {formatNumber(exposure.sampleHours)} sampled hours.{exposure.gaps && " Gaps are excluded."}</p>
          </div>
        )}
        <div className="flex flex-wrap items-center gap-2">
          {account.exitOnly && <Badge tone="warning">Exit only</Badge>}
          {account.exitOnly && account.exitOnlyReason && <span>{account.exitOnlyReason.replaceAll("_", " ")}</span>}
          {account.pendingExits !== undefined && <span>Pending exits {account.pendingExits}</span>}
        </div>
      </section>
    </>
  );
}
