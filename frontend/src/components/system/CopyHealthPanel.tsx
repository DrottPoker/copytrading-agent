import { KeyValues, Panel, SectionLabel, Stat, StatStrip } from "@/components/ui/primitives";
import { formatBytes, formatInteger, formatNumber, formatSeconds, humanize } from "@/lib/format";
import type { OpsCopyHealth, OpsDecisionLatency } from "@/types/ops";

function Delay({ label, data, realtime }: { label: string; data: OpsDecisionLatency; realtime?: boolean }) {
  const ms = data.p95Ms;
  return (
    <Stat
      label={label}
      tone={realtime && ms !== null && ms >= 2000 ? "warning" : "neutral"}
      value={ms === null ? "No samples" : `${formatNumber(ms, 1)} ms`}
      sub={`${formatInteger(data.samples)} measured · ${formatInteger(data.invalid)} invalid` +
        (data.p50Ms != null && data.p99Ms != null ? ` · P50 ${formatNumber(data.p50Ms)} ms · P99 ${formatNumber(data.p99Ms)} ms` : "")}
    />
  );
}

export function CopyHealthPanel({ health, swap }: { health: OpsCopyHealth; swap?: number | null }) {
  return (
    <Panel title="Paper execution" meta="Receipt to decision · p95" bodyClassName="space-y-4 p-3.5">
      <StatStrip className="lg:grid-cols-4">
        <Delay label="Realtime" data={health.realtime} realtime />
        <Delay label="Recovery" data={health.recovery} />
        <Delay label="Exit retries" data={health.retries} />
        <Stat
          label="Pending exits"
          value={formatInteger(health.pendingExits)}
          tone={(health.oldestExitSeconds ?? 0) > 10 ? "negative" : "neutral"}
          sub={health.oldestExitSeconds === null ? "None waiting" : `Oldest ${formatSeconds(health.oldestExitSeconds)}`}
        />
      </StatStrip>
      <p className="text-xs text-fg-3">
        Last 15 minutes, up to 1,000 events. Includes skipped decisions per account.
        {" "}{formatInteger(health.unclassified)} without a known path. Realtime target below 2 seconds.
      </p>
      {health.eventLimitReached && <p className="text-xs text-warning">Event limit reached. Earlier decisions in this window are excluded.</p>}
      {health.closedSkips !== undefined && <KeyValues items={[
        { label: "Skipped after confirmed close", value: formatInteger(health.closedSkips) },
        { label: "Uncertain source history", value: formatInteger(health.uncertainSkips) },
        { label: "Valuation unavailable", value: formatInteger(health.valuationSkips) },
        { label: "Overdue funding · all hours", value: formatInteger(health.fundingOverdue) },
        { label: "Blocked ledgers", value: formatInteger(health.ledgerBlocks) },
      ]} />}
      <div className="grid gap-4 lg:grid-cols-2">
        <div>
          <SectionLabel>Source coverage</SectionLabel>
          <KeyValues items={[
            { label: "Realtime slots", value: `${health.connectedSources} / ${health.desiredSources} · ${humanize(health.subscriptionStatus)}` },
            { label: "Subscription update age", value: formatSeconds(health.subscriptionAgeSeconds) },
            { label: "Last disconnect", value: health.reconnectReason ? humanize(health.reconnectReason) : "None recorded" },
            { label: "Current outage", value: formatSeconds(health.outageSeconds) },
            { label: "Last reconnect to full coverage", value: formatSeconds(health.recoverySeconds) },
          ]} />
        </div>
        <div>
          <SectionLabel>Polling and recovery</SectionLabel>
          <KeyValues items={[
            { label: "Sources polled for exits", value: formatInteger(health.polledSources) },
            { label: "Open sources without coverage", value: formatInteger(health.uncoveredSources) },
            { label: "Stalled sources", value: formatInteger(health.stalledSources) },
            { label: "Oldest pending page", value: formatSeconds(health.oldestPageSeconds) },
            { label: "Waiting for a database lock", value: formatInteger(health.lockWaiters) },
            { label: "Swap in use", value: swap == null ? "Unknown" : formatBytes(swap) },
          ]} />
        </div>
      </div>
    </Panel>
  );
}
