import { CheckCircle2, Circle } from "lucide-react";
import Link from "next/link";

import { Badge, Panel, Pnl, PnlPercent, StatusDot } from "@/components/ui/primitives";
import { formatUsd, pluralize } from "@/lib/format";
import { paperAccountSummary } from "@/lib/trading/accounts";
import { formatHoldHours } from "@/lib/trading/experiments";
import type { PaperExperimentRules, PaperTradingAccount } from "@/types/paper";

function ruleNames(rules: PaperExperimentRules | null | undefined) {
  if (!rules) return "Standard";
  return [
    rules.waitForMinimum && "Wait for minimum",
    rules.shareCrossMarket && "Shared market",
    rules.joinPreexistingOnAdd && "Join on add",
    rules.retainedSourceMaxHoldHours != null && `Exit after ${formatHoldHours(rules.retainedSourceMaxHoldHours)}`,
    rules.minSourceHoldHours != null && `Sources holding ${formatHoldHours(rules.minSourceHoldHours)}+`,
  ].filter(Boolean).join(" + ") || "Experiment";
}

export function ResearchAccounts({
  accounts,
  onSelect,
  selectedKey,
}: {
  accounts: PaperTradingAccount[];
  onSelect: (key: string) => void;
  selectedKey: string | null;
}) {
  const experiments = accounts.filter((account) => account.experiment).length;
  return (
    <Panel
      title="Paper accounts"
      meta={`${accounts.length} total · ${pluralize(experiments, "experiment")}`}
      description="Select an account to inspect its positions and history. Returns use each account's own starting balance."
    >
      <div className="max-h-96 overflow-auto md:max-h-80">
        <table className="data-table account-table research-table">
          <thead className="md:sticky md:top-0 md:bg-surface">
            <tr>
              <th>Account</th>
              <th>Copy rules</th>
              <th>Status</th>
              <th className="num">Start</th>
              <th className="num">Equity</th>
              <th className="num">Total PnL</th>
              <th className="num">Return</th>
              <th className="num">Open</th>
              <th aria-label="Details" />
            </tr>
          </thead>
          <tbody>
            {accounts.map((paper) => {
              const account = paperAccountSummary(paper);
              const active = selectedKey === account.key;
              const Indicator = active ? CheckCircle2 : Circle;
              return (
                <tr key={account.key} className={active ? "bg-info/8" : undefined}>
                  <td data-label="Account">
                    <button
                      type="button"
                      aria-pressed={active}
                      className="inline-flex cursor-pointer items-center gap-2 font-medium hover:underline"
                      onClick={() => onSelect(account.key)}
                    >
                      <Indicator className={active ? "size-4 text-info" : "size-4 text-fg-3"} aria-hidden="true" />
                      {account.label}
                    </button>
                  </td>
                  <td data-label="Copy rules"><Badge tone={account.experiment ? "warning" : "neutral"}>{ruleNames(paper.experiment)}</Badge></td>
                  <td data-label="Status"><StatusDot tone={account.stateTone} label={account.stateLabel} title={account.stateDetail ?? undefined} /></td>
                  <td data-label="Start" className="num">{formatUsd(paper.startingBalanceUsd)}</td>
                  <td data-label="Equity" className="num">{formatUsd(account.equityUsd)}</td>
                  <td data-label="Total PnL" className="num"><Pnl value={account.totalPnlUsd} /></td>
                  <td data-label="Return" className="num"><PnlPercent value={account.returnPct} /></td>
                  <td data-label="Open" className="num">{account.openPositionCount}</td>
                  <td data-label="Details" className="space-x-3">
                    <Link
                      href={`/research/quality?account=${encodeURIComponent(account.key)}`}
                      aria-label={`Data quality for ${account.label}`}
                      className="text-xs font-medium text-info hover:underline"
                    >
                      Quality
                    </Link>
                    <Link
                      href={`/analytics?account=${encodeURIComponent(account.key)}`}
                      aria-label={`Analytics for ${account.label}`}
                      className="text-xs font-medium text-info hover:underline"
                    >
                      Analytics
                    </Link>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}
