import { dateMs, decimal, formatDateTime, formatInteger, pluralize } from "@/lib/format";
import type { PaperAccountPerformanceResponse, PaperPolicySegment } from "@/types/paper";

import type { AccountNotice, PolicySegmentRow } from "./types";

// Markers the API sends among the setting names.
const CHANGE_LABELS: Record<string, string> = {
  engine_version: "engine version",
  new_settings: "settings not recorded then",
};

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
  return segment.changedSettings.map((name) => CHANGE_LABELS[name] ?? name).join(", ");
}

/** A moment the equity chart marks on its time axis. */
export type ChartMarker = { id: string; label: string; timestamp: number };

/**
 * When the account moved to another copy policy since its reset. An earlier
 * policy is placed at its first fill, the only time kept for it; the current
 * one at its recorded start, which also marks a policy that has no fill yet.
 */
export function policyChangeMarkers(performance: PaperAccountPerformanceResponse): ChartMarker[] {
  const startedAt = dateMs(performance.statsStartedAt);
  const markers: ChartMarker[] = [];
  let currentListed = false;
  performance.policySegments.forEach((segment, index) => {
    if (segment.policyFingerprint === null) {
      return;
    }
    currentListed = currentListed || segment.isCurrent;
    if (index === 0) {
      // The policy the account was reset under is no change.
      return;
    }
    const at = segment.isCurrent && performance.policyStartedAt ? performance.policyStartedAt : segment.firstFilledAt;
    markers.push({
      id: segment.policyFingerprint,
      label: `Copy policy ${segment.policyFingerprint}${segment.engineVersion ? `, engine ${segment.engineVersion}` : ""}`,
      timestamp: dateMs(at),
    });
  });
  if (!currentListed && performance.policyStartedAt && performance.policySegments.length > 0) {
    markers.push({
      id: performance.policyFingerprint,
      label: `Copy policy ${performance.policyFingerprint}, no fills yet`,
      timestamp: dateMs(performance.policyStartedAt),
    });
  }
  return markers
    .filter((marker) => marker.timestamp > startedAt)
    .sort((left, right) => left.timestamp - right.timestamp);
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
