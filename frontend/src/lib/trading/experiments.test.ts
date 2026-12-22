import { describe, expect, it } from "vitest";

import {
  buildExperimentNotice,
  describeExperiment,
  experimentRuleDetail,
  experimentRuleLines,
  formatHoldHours,
  JOIN_PREEXISTING_ON_ADD,
  parseHoldHours,
  parseSourceHoldHours,
  RETAINED_SOURCE_MAX_HOLD_HOURS,
  timeLimitDueAt,
} from "./experiments";

const both = { joinPreexistingOnAdd: true, retainedSourceMaxHoldHours: "24" };

describe("paper experiment rules", () => {
  it("writes time limits as durations", () => {
    expect(formatHoldHours("0.25")).toBe("15m");
    expect(formatHoldHours("1.5")).toBe("1h 30m");
    expect(formatHoldHours(24)).toBe("24h");
    expect(formatHoldHours("720")).toBe("30d");
    expect(formatHoldHours(null)).toBe("-");
  });

  it("names each changed rule in a fixed order", () => {
    expect(experimentRuleLines(both)).toEqual([
      "joins a source's earlier position on its next add, with the add's share only",
      "closes a copy at market once its source has been reduce only for 24h",
    ]);
    expect(experimentRuleLines({ joinPreexistingOnAdd: false, retainedSourceMaxHoldHours: "2" })).toEqual([
      "closes a copy at market once its source has been reduce only for 2h",
    ]);
    expect(experimentRuleLines({ ...both, joinPreexistingOnAdd: false, minSourceHoldHours: "1" })).toEqual([
      "closes a copy at market once its source has been reduce only for 24h",
      "opens and grows copies only for sources that typically hold for at least 1h",
    ]);
    expect(describeExperiment({ joinPreexistingOnAdd: true, retainedSourceMaxHoldHours: null })).toBe(
      "Joins a source's earlier position on its next add, with the add's share only.",
    );
  });

  it("warns that an experiment is no forecast for live, and stays quiet for the live rules", () => {
    const notice = buildExperimentNotice(both);

    expect(notice?.tone).toBe("warning");
    expect(notice?.title).toBe("Experiment: this account does not follow the live rules");
    expect(notice?.detail).toContain("no forecast for live");
    expect(notice?.detail).toContain("reduce only for 24h");
    expect(buildExperimentNotice(null)).toBeNull();
    expect(buildExperimentNotice(undefined)).toBeNull();
  });

  it("explains what a rule did to a fill", () => {
    expect(experimentRuleDetail(JOIN_PREEXISTING_ON_ADD)).toBe("experiment: joined the source's earlier position");
    expect(experimentRuleDetail(RETAINED_SOURCE_MAX_HOLD_HOURS)).toBe(
      "experiment: time limit for a reduce-only source",
    );
    expect(experimentRuleDetail("a_newer_rule")).toBe("experiment: a newer rule");
    expect(experimentRuleDetail(null)).toBeNull();
  });

  it("finds when the time limit closes a copy", () => {
    expect(timeLimitDueAt("2026-01-01T12:00:00Z", both)?.toISOString()).toBe("2026-01-02T12:00:00.000Z");
    expect(timeLimitDueAt(null, both)).toBeNull();
    expect(timeLimitDueAt("2026-01-01T12:00:00Z", { ...both, retainedSourceMaxHoldHours: null })).toBeNull();
    expect(timeLimitDueAt("2026-01-01T12:00:00Z", null)).toBeNull();
  });

  it("accepts the time limits the backend accepts", () => {
    expect(parseHoldHours("0.25")).toBe(0.25);
    expect(parseHoldHours(" 720 ")).toBe(720);
    expect(parseHoldHours("0.2")).toBeNull();
    expect(parseHoldHours("721")).toBeNull();
    expect(parseHoldHours("")).toBeNull();
    expect(parseHoldHours("soon")).toBeNull();
    expect(parseSourceHoldHours("0.1")).toBe(0.1);
    expect(parseSourceHoldHours("168")).toBe(168);
    expect(parseSourceHoldHours("0.05")).toBeNull();
    expect(parseSourceHoldHours("169")).toBeNull();
  });
});
