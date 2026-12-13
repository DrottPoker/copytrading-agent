import { describe, expect, it } from "vitest";

import { parseStudyReport } from "./study-report";

describe("local study comparisons", () => {
  it("shows a missing random control separately from a zero incremental return", () => {
    const report = parseStudyReport({
      protocol: { version: "ranking-v1" }, weeks: [{}, {}],
      comparisons: {
        topMinusNext: { pairedWeeks: 2, mean: { return: "0" } },
        topMinusRandom: { pairedWeeks: 1, mean: null },
      },
    });
    expect(report.rows.map((r) => r.value)).toEqual([0, null]);
  });

  it("reads a paper pair and never turns a blocked timeout into a gain", () => {
    const pair = { protocolHash: "hash", issues: [], waitingMinusControl: { netReturn: "-0.012" } };
    expect(parseStudyReport(pair).rows[0].value).toBe(-0.012);
    const timeout = { protocolHash: "hash", timeoutHours: 24, issues: ["missing_24h"], timeoutMinusControl: null };
    expect(parseStudyReport(timeout)).toMatchObject({ study: "C", rows: [{ value: null }], issues: timeout.issues });
    expect(() => parseStudyReport({ ...pair, issues: ["unreconciled_equity"] })).toThrow();
  });

  it("uses the worst week for diversification", () => {
    const report = parseStudyReport({
      protocol: { version: "diversification-v1" }, weeks: [{}], pairedWeeks: 1,
      comparisons: { cappedMinusEqual: { worstWeek: "0.011" }, cappedMinusCashMatched: { worstWeek: "-0.003" } },
    });
    expect(report.rows.map((row) => row.value)).toEqual([0.011, -0.003]);
  });

  it("keeps unavailable tiers separate from complete comparisons and shows rejection flags", () => {
    const pair = { mean: { return: "0.002" }, reject: true };
    const report = parseStudyReport({
      protocol: { version: "selection-v1" }, weeks: [{}, {}],
      pairedWeeks: { 250: 0, 1000: 2, 10000: 1 },
      comparisons: { 250: null, 10000: null, 1000: { shrunk_minus_cost: pair, cost_minus_score: pair, shrunk_minus_score: pair } },
    });
    expect(report.rows[0]).toMatchObject({ value: 0.002, reject: true });
    expect(report.rows.slice(3).every((row) => row.value === null)).toBe(true);
  });

  it("rejects raw observations and incomplete reports", () => {
    expect(() => parseStudyReport({ protocol: { version: "ranking-v1" }, weeks: [{}] })).toThrow();
    expect(() => parseStudyReport({ study: {}, hash: "test" })).toThrow();
  });
});
