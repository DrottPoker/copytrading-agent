import type { Tone } from "@/components/ui/tone";
import { toNumber } from "@/lib/format";
import type {
  AnalyticsPeriod,
  AnalyticsSkipReasonRow,
  CopyIntent,
  DrawdownLevel,
  SkipOutcome,
} from "@/types/analytics";

import { profitFactor } from "./trading/performance";

export const DEFAULT_ANALYTICS_PERIOD: AnalyticsPeriod = "reset";

export const ANALYTICS_PERIODS: Array<{ label: string; value: AnalyticsPeriod }> = [
  { label: "Since last reset", value: "reset" },
  { label: "Current copy policy", value: "policy" },
  { label: "Last 7 days", value: "7d" },
  { label: "Last 30 days", value: "30d" },
  { label: "All history", value: "all" },
];

export function parseAnalyticsPeriod(value: string | null | undefined): AnalyticsPeriod {
  return ANALYTICS_PERIODS.find((period) => period.value === value)?.value ?? DEFAULT_ANALYTICS_PERIOD;
}

export function analyticsPeriodLabel(period: AnalyticsPeriod): string {
  return ANALYTICS_PERIODS.find((item) => item.value === period)?.label ?? period;
}

/** The analytics page URL for an account and period. */
export function analyticsHref(account: string | null, period: AnalyticsPeriod): string {
  const params = new URLSearchParams();
  if (account) {
    params.set("account", account);
  }
  params.set("period", period);
  return `/analytics?${params.toString()}`;
}

/** Missed entries out of the entries the rules let through: every one is a trade paper failed to take. */
export function missedEntryTone(rate: string | null): Tone {
  const parsed = toNumber(rate);
  if (parsed === null) {
    return "neutral";
  }
  if (parsed > 0.2) {
    return "negative";
  }
  return parsed > 0.05 ? "warning" : "neutral";
}

const DRAWDOWN_LEVELS: Record<DrawdownLevel, { label: string; tone: Tone }> = {
  capped: { label: "Score capped", tone: "negative" },
  disabled: { label: "Not checked", tone: "neutral" },
  low: { label: "Low", tone: "neutral" },
  penalized: { label: "Penalized", tone: "warning" },
  unavailable: { label: "No data", tone: "warning" },
  zero_equity: { label: "Zero equity", tone: "warning" },
};

/** How deep a wallet's current drawdown is by the scoring thresholds, not whether it could be read. */
export function drawdownLevelView(level: DrawdownLevel): { label: string; tone: Tone } {
  return DRAWDOWN_LEVELS[level] ?? { label: level, tone: "warning" };
}

export const SKIP_OUTCOMES: Array<{ description: string; label: string; outcome: SkipOutcome }> = [
  {
    description: "The rules let the trade through, but it came too late or without data, or the book could not fill it.",
    label: "Missed",
    outcome: "missed",
  },
  {
    description:
      "A copy rule decided against it: risk stops, exposure caps, retained sources, or a position the source held before it was followed.",
    label: "Blocked by rules",
    outcome: "blocked",
  },
  {
    description:
      "The source fill asked for nothing: it closed a position paper never held, was folded into a later close, or the copy already had its size.",
    label: "Nothing to copy",
    outcome: "nothing_to_copy",
  },
];

/** Skip reasons by outcome, in the order of `SKIP_OUTCOMES`, leaving out empty outcomes. */
export function groupSkipReasons(rows: AnalyticsSkipReasonRow[]) {
  return SKIP_OUTCOMES.map((group) => {
    const groupRows = rows.filter((row) => row.outcome === group.outcome);
    return { ...group, count: groupRows.reduce((sum, row) => sum + row.count, 0), rows: groupRows };
  }).filter((group) => group.rows.length > 0);
}

export function copyIntentLabel(intent: CopyIntent): string {
  if (intent === "entry") {
    return "entry";
  }
  return intent === "exit" ? "exit" : "no plan";
}

/** Profit factor of gross sums sent as decimal strings; null when a sum is unknown. */
export function profitFactorOf(grossProfitUsd: string | null, grossLossUsd: string | null): number | null {
  const profit = toNumber(grossProfitUsd);
  const loss = toNumber(grossLossUsd);
  if (profit === null || loss === null) {
    return null;
  }
  return profitFactor(profit, loss);
}
