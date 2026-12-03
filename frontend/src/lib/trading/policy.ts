import { decimal, formatDateTime, formatInteger, pluralize } from "@/lib/format";
import type { PaperAccountPerformanceResponse, PaperPolicySegment } from "@/types/paper";

import type { AccountNotice, PolicySegmentRow } from "./types";

const ENGINE_VERSION_CHANGE = "engine_version";

export function policySegmentRows(segments: PaperPolicySegment[]): PolicySegmentRow[] {
  return segments.map((segment) => ({
    appVersions: segment.appVersions,
    changes: describePolicyChanges(segment),
    copiedFillCount: segment.copiedFillCount,
    current: segment.isCurrent,
    engineVersion: segment.engineVersion,
    fillCount: segment.fillCount,
    fingerprint: segment.policyFingerprint,
    firstFilledAt: segment.firstFilledAt,
    key: segment.policyFingerprint ?? "unrecorded",
    label:
      segment.policyFingerprint === null
        ? "Before policies were recorded"
        : segment.isCurrent
          ? "Current policy"
          : "Earlier policy",
    lastFilledAt: segment.lastFilledAt,
    netRealizedUsd: decimal(segment.realizedPnlUsd) - decimal(segment.feeUsd),
  }));
}

/** What separates a segment's policy from the current one. */
export function describePolicyChanges(segment: PaperPolicySegment): string {
  if (segment.isCurrent) {
    return "Current";
  }
  if (segment.changedSettings === null) {
    return "Not recorded";
  }
  if (segment.changedSettings.length === 0) {
    return "None";
  }
  return segment.changedSettings
    .map((name) => (name === ENGINE_VERSION_CHANGE ? "engine version" : name))
    .join(", ");
}

/** Warns when the statistics since the reset mix fills of more than one copy policy. */
export function buildPolicyMixNotice(performance: PaperAccountPerformanceResponse | null): AccountNotice | null {
  if (!performance?.policyMixed) {
    return null;
  }
  const segments = performance.policySegments;
  const earlier = segments.filter((segment) => !segment.isCurrent);
  const earlierFills = earlier.reduce((total, segment) => total + segment.fillCount, 0);
  const totalFills = segments.reduce((total, segment) => total + segment.fillCount, 0);
  const unrecorded = earlier.some((segment) => segment.policyFingerprint === null);
  const recorded = earlier.filter((segment) => segment.policyFingerprint !== null).length;
  const origin = [
    recorded > 0 ? pluralize(recorded, "earlier copy policy", "earlier copy policies") : null,
    unrecorded ? "a time before policies were recorded" : null,
  ]
    .filter(Boolean)
    .join(" and ");
  return {
    detail: `${formatInteger(earlierFills)} of ${pluralize(totalFills, "fill")} since ${formatDateTime(performance.statsStartedAt)} come from ${origin}, so these statistics are not a clean result of the current policy. Account details lists the results by policy; a balance reset starts a clean measurement.`,
    title: "Results since the reset mix copy policies",
    tone: "warning",
  };
}
