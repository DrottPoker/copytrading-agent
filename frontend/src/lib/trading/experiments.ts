import { formatSeconds, toNumber } from "@/lib/format";
import type { PaperExperimentRules } from "@/types/paper";

import type { AccountNotice } from "./types";

/** Rule names as the backend stores them on experiment fills. */
export const JOIN_PREEXISTING_ON_ADD = "join_preexisting_on_add";
export const RETAINED_SOURCE_MAX_HOLD_HOURS = "retained_source_max_hold_hours";

/** The time limit an experiment can set, in hours, as the backend accepts it. */
export const MIN_HOLD_HOURS = 0.25;
export const MAX_HOLD_HOURS = 720;

/** The shortest typical holding time an experiment can ask of its sources, in hours. */
export const MIN_SOURCE_HOLD_HOURS = 0.1;
export const MAX_SOURCE_HOLD_HOURS = 168;

const SECONDS_PER_HOUR = 3600;

/** A time limit in hours as a duration, for example "45m", "24h", or "3d". */
export function formatHoldHours(hours: string | number | null | undefined): string {
  const parsed = toNumber(hours);
  return parsed === null ? "-" : formatSeconds(parsed * SECONDS_PER_HOUR);
}

/** The rules an experiment changes, one short phrase each, in a fixed order. */
export function experimentRuleLines(rules: PaperExperimentRules): string[] {
  return [
    rules.shareCrossMarket ? "allows sources to share the same side of a market in cross margin" : null,
    rules.waitForMinimum ? "waits for a new position to reach the minimum order before copying it" : null,
    rules.joinPreexistingOnAdd ? "joins a source's earlier position on its next add, with the add's share only" : null,
    rules.retainedSourceMaxHoldHours !== null
      ? `closes a copy at market once its source has been reduce only for ${formatHoldHours(rules.retainedSourceMaxHoldHours)}`
      : null,
    rules.minSourceHoldHours != null
      ? `opens and grows copies only for sources that typically hold for at least ${formatHoldHours(rules.minSourceHoldHours)}`
      : null,
  ].filter((line): line is string => line !== null);
}

/** The rules as one sentence, for lists and details. */
export function describeExperiment(rules: PaperExperimentRules): string {
  const text = experimentRuleLines(rules).join("; ");
  return text ? `${text.charAt(0).toUpperCase()}${text.slice(1)}.` : "Follows the live rules.";
}

/** Says first, on every experiment account, that its results never stand for live trading. */
export function buildExperimentNotice(rules: PaperExperimentRules | null | undefined): AccountNotice | null {
  if (!rules) {
    return null;
  }
  return {
    detail: `On purpose, this account ${experimentRuleLines(rules).join(" and ")}. Live trading never does, so these results are no forecast for live. Its fills run under a copy policy of their own and never mix with the accounts on the live rules.`,
    title: "Experiment: this account does not follow the live rules",
    tone: "warning",
  };
}

/** What an experiment rule did to one fill, for the execution history. */
export function experimentRuleDetail(rule: string | null | undefined): string | null {
  if (!rule) {
    return null;
  }
  if (rule === "wait_for_minimum") {
    return "Experiment opening after the proportional target reached the order minimum";
  }
  if (rule === JOIN_PREEXISTING_ON_ADD) {
    return "experiment: joined the source's earlier position";
  }
  if (rule === RETAINED_SOURCE_MAX_HOLD_HOURS) {
    return "experiment: time limit for a reduce-only source";
  }
  return `experiment: ${rule.replaceAll("_", " ")}`;
}

/** When the time limit closes a copy of a reduce-only source, or null when none applies. */
export function timeLimitDueAt(
  sourceRetainedAt: string | null | undefined,
  rules: PaperExperimentRules | null | undefined,
): Date | null {
  const hours = toNumber(rules?.retainedSourceMaxHoldHours);
  const since = sourceRetainedAt ? new Date(sourceRetainedAt) : null;
  if (hours === null || since === null || Number.isNaN(since.getTime())) {
    return null;
  }
  return new Date(since.getTime() + hours * SECONDS_PER_HOUR * 1000);
}

/** A time limit typed in the dashboard, or null when it is outside what the backend accepts. */
export function parseHoldHours(value: string): number | null {
  return parseHoursBetween(value, MIN_HOLD_HOURS, MAX_HOLD_HOURS);
}

/** A shortest source holding time typed in the dashboard, or null when the backend would refuse it. */
export function parseSourceHoldHours(value: string): number | null {
  return parseHoursBetween(value, MIN_SOURCE_HOLD_HOURS, MAX_SOURCE_HOLD_HOURS);
}

function parseHoursBetween(value: string, min: number, max: number): number | null {
  const trimmed = value.trim();
  const parsed = trimmed === "" ? null : toNumber(trimmed);
  return parsed !== null && parsed >= min && parsed <= max ? parsed : null;
}
