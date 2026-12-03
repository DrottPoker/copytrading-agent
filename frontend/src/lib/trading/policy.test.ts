import { describe, expect, it } from "vitest";

import {
  paperAccount,
  paperPerformance,
  paperSummary,
  policySegment,
  tradingAccounts,
} from "@/test/tradingFixtures";

import { buildAccountOptions, buildAccountView } from "./accounts";
import { buildPolicyMixNotice, describePolicyChanges, policySegmentRows } from "./policy";

const MIXED_SEGMENTS = [
  policySegment({
    appVersions: [],
    changedSettings: null,
    engineVersion: null,
    fillCount: 30,
    isCurrent: false,
    policyFingerprint: null,
  }),
  policySegment({
    appVersions: ["2026-11-20 0f1e2d3"],
    changedSettings: ["engine_version", "trading_copy_max_entry_age_seconds"],
    engineVersion: "2026-11-20",
    fillCount: 8,
    isCurrent: false,
    policyFingerprint: "a1b2c3d4e5f6",
  }),
  policySegment({ fillCount: 12 }),
];

describe("copy policy results", () => {
  it("shows no notice while one policy made every fill since the reset", () => {
    expect(buildPolicyMixNotice(paperPerformance())).toBeNull();
    expect(buildPolicyMixNotice(null)).toBeNull();
  });

  it("warns when the statistics mix policies and counts the earlier fills", () => {
    const notice = buildPolicyMixNotice(paperPerformance({ policyMixed: true, policySegments: MIXED_SEGMENTS }));

    expect(notice?.tone).toBe("warning");
    expect(notice?.title).toBe("Results since the reset mix copy policies");
    expect(notice?.detail).toContain("38 of 50 fills");
    expect(notice?.detail).toContain("1 earlier copy policy and a time before policies were recorded");
  });

  it("labels each policy and names what changed from the current one", () => {
    const rows = policySegmentRows(MIXED_SEGMENTS);

    expect(rows.map((row) => row.label)).toEqual(["Before policies were recorded", "Earlier policy", "Current policy"]);
    expect(rows.map((row) => row.changes)).toEqual([
      "Not recorded",
      "engine version, trading_copy_max_entry_age_seconds",
      "Current",
    ]);
    // 20 realized minus 1 in fees.
    expect(rows[2].netRealizedUsd).toBe(19);
    expect(describePolicyChanges(policySegment({ changedSettings: [], isCurrent: false }))).toBe("None");
    expect(
      describePolicyChanges(policySegment({ changedSettings: ["engine_version", "new_settings"], isCurrent: false })),
    ).toBe("engine version, settings not recorded then");
  });

  it("puts the notice and the policy rows on the paper account view", () => {
    const summary = paperSummary({ accounts: [paperAccount()] });
    const option = buildAccountOptions(summary, tradingAccounts())[0];

    const view = buildAccountView(
      summary,
      tradingAccounts(),
      option,
      paperPerformance({ policyMixed: true, policySegments: MIXED_SEGMENTS }),
    );

    expect(view.notices.map((notice) => notice.title)).toContain("Results since the reset mix copy policies");
    expect(view.policySegments).toHaveLength(3);
  });
});
