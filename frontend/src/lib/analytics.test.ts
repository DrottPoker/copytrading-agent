import { describe, expect, it } from "vitest";

import type { AnalyticsSkipReasonRow } from "@/types/analytics";

import {
  analyticsHref,
  analyticsPeriodLabel,
  copyIntentLabel,
  drawdownLevelView,
  groupSkipReasons,
  missedEntryTone,
  parseAnalyticsPeriod,
  profitFactorOf,
} from "./analytics";

function skipRow(overrides: Partial<AnalyticsSkipReasonRow>): AnalyticsSkipReasonRow {
  return {
    count: 1,
    intent: "entry",
    known: true,
    lastSeenAt: "2026-12-01T12:00:00Z",
    outcome: "missed",
    pct: "0.1",
    reason: "source_fill_too_old",
    ...overrides,
  };
}

describe("analytics scope", () => {
  it("reads known periods and falls back to the last reset", () => {
    expect(parseAnalyticsPeriod("7d")).toBe("7d");
    expect(parseAnalyticsPeriod("policy")).toBe("policy");
    expect(parseAnalyticsPeriod("90d")).toBe("reset");
    expect(parseAnalyticsPeriod(null)).toBe("reset");
    expect(analyticsPeriodLabel("30d")).toBe("Last 30 days");
  });

  it("links to an account and period, or a period alone", () => {
    expect(analyticsHref("paper default", "all")).toBe("/analytics?account=paper+default&period=all");
    expect(analyticsHref(null, "reset")).toBe("/analytics?period=reset");
  });
});

describe("copy outcome views", () => {
  it("warns about missed entries before they dominate", () => {
    expect(missedEntryTone(null)).toBe("neutral");
    expect(missedEntryTone("0.05")).toBe("neutral");
    expect(missedEntryTone("0.051")).toBe("warning");
    expect(missedEntryTone("0.2")).toBe("warning");
    expect(missedEntryTone("0.21")).toBe("negative");
  });

  it("groups skip reasons by outcome in a fixed order and drops empty outcomes", () => {
    const groups = groupSkipReasons([
      skipRow({ count: 4, outcome: "nothing_to_copy", reason: "no_matching_paper_position" }),
      skipRow({ count: 2, outcome: "missed" }),
      skipRow({ count: 3, intent: "exit", outcome: "missed", reason: "paper_ioc_unfilled" }),
    ]);

    expect(groups.map((group) => [group.outcome, group.count, group.rows.length])).toEqual([
      ["missed", 5, 2],
      ["nothing_to_copy", 4, 1],
    ]);
    expect(groups[0]?.label).toBe("Missed");
  });

  it("names the intent of a skip", () => {
    expect(copyIntentLabel("entry")).toBe("entry");
    expect(copyIntentLabel("exit")).toBe("exit");
    expect(copyIntentLabel("unknown")).toBe("no plan");
  });
});

describe("result views", () => {
  it("shows a drawdown by depth, not by whether it could be read", () => {
    expect(drawdownLevelView("low")).toEqual({ label: "Low", tone: "neutral" });
    expect(drawdownLevelView("penalized")).toEqual({ label: "Penalized", tone: "warning" });
    expect(drawdownLevelView("capped")).toEqual({ label: "Score capped", tone: "negative" });
    expect(drawdownLevelView("unavailable").label).toBe("No data");
  });

  it("computes a profit factor from decimal strings", () => {
    expect(profitFactorOf("30", "20")).toBe(1.5);
    expect(profitFactorOf("30", "0")).toBe(Infinity);
    expect(profitFactorOf("0", "0")).toBeNull();
    expect(profitFactorOf(null, "20")).toBeNull();
  });
});
