import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { Quality } from "./Quality";

const at = "2026-12-14T01:00:00Z";
const account = {
  key: "a+b", since: at, closes: 2, closeDays: 1, parts: 3, signals: 2, days: 1, sources: 1,
  counts: { technical: 1, executed: 2 }, realtime: 2, timed: 1, p95Ms: 42, unknownPath: 1,
  reasons: [["stale_mark / BTC / after_risk", 1]], funding: { pending: 1, settled: 1, missingOracle: 1 },
  versions: [{ engine: "v1", parts: 3, first: at, last: at, counts: { executed: 2 }, policies: 1, p95Ms: 42 }],
  returnPct: 0.01, drawdownPct: 0.02, excluded: 1,
};
const report = {
  asOf: at, days: 7, limit: 10000,
  options: [{ key: "a+b", label: "Wait", experiment: true }, { key: "b", label: "Control" }],
  accounts: [account, { ...account, key: "b", funding: {}, p95Ms: null, timed: 0 }],
  comparison: { shared: 2, leftOnly: 1, rightOnly: 0, excluded: { unknownVersion: 1 },
    versions: [{ engine: "v1", matched: 1, different: 1, rightExecuted: 1, leftTechnical: 1 }] },
};

afterEach(() => vi.unstubAllGlobals());

const latest = {
  positions: 3, gross: "1000", outside: "600", outsideCount: 2, outsideShare: "0.6",
  unknown: "0", unknownCount: 0, largestMarket: "BTC", largestMarketShare: "0.8",
  largestSourceShare: "0.6",
};
const exposure = { at, latest, gaps: true, coveredHours: 4, sampleHours: 10, outsideHours: 1.5, notionalHours: 900 };
const result = {
  firstMark: "2026-12-13T15:00:00Z", lastMark: at, partialWindow: false,
  equityChange: -12, netTradingReturn: "-0.012", carried: -19, new: 7, unassigned: 0, partial: false,
  realized: 1, unrealizedChange: -11, fees: 3, funding: 1, external: 0, residual: 0,
};

it("separates carried losses, new positions and the two accounts' selection coverage", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, accounts: [
      { ...account, startingBalanceUsd: "1250", result, exposure, pendingExits: 1, exitOnly: true, exitOnlyReason: "loss_limit",
        valuations: { samples: 9, missing: 2, stale: 2, unmatched: 1 } },
      { ...account, key: "b", result: null, exposure: {
        ...exposure, latest: null, coveredHours: 0, outsideHours: null, notionalHours: null,
      } },
    ],
  })));
  render(<Quality />);
  expect(await screen.findByText("−$19.00")).toBeVisible();
  expect(screen.getByText("$1,250.00")).toBeVisible();
  expect(screen.getByText("−1.200%")).toBeVisible();
  expect(screen.getByText(/2 of 9 samples without equity \(2 stale marks\)/)).toBeVisible();
  expect(screen.getByText(/Provisional · Excludes cash transfers/)).toBeVisible();
  expect(screen.getByText("+$7.00")).toBeVisible();
  expect(screen.getByText(/2 of 3 positions · 60/)).toBeVisible();
  expect(screen.getByText("Pending exits 1")).toBeVisible();
  expect(screen.getByText("loss limit")).toBeVisible();
  expect(screen.getByText("900 USD·h")).toBeVisible();
  expect(screen.getByText(/Selection coverage 4 of 10/)).toBeVisible();
  expect(screen.getByText(/No usable selection/)).toBeVisible();
  fireEvent.click(screen.getByText("How the change reconciles"));
  expect(screen.getByText("−$3.00")).toBeVisible();
});

it("shows incomplete membership and unassigned amounts without inventing a share", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, comparison: null, accounts: [{
      ...account, result: { ...result, partial: true, partialWindow: true, unassigned: -5, new: null, carried: null },
      exposure: { ...exposure, latest: { ...latest, unknown: "400", unknownCount: 1, outsideShare: null } },
    }],
  })));
  render(<Quality />);
  expect(await screen.findByText("Unassigned trading result")).toBeVisible();
  expect(screen.getByText(/only part of the return period/)).toBeVisible();
  expect(screen.getByText("−$5.00")).toBeVisible();
  expect(screen.getByText(/2 of 3 positions · N\/A/)).toBeVisible();
  expect(screen.getByText(/Selection history is incomplete/)).toBeVisible();
});

it("keeps historical gross exposure visible when no allocation was recorded", async () => {
  const legacy = { ...latest, outside: "0", outsideCount: 0, outsideShare: null, unknown: "1000", unknownCount: 3 };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, comparison: null, accounts: [{
      ...account, result: null,
      exposure: { ...exposure, latest: legacy, coveredHours: 0, outsideHours: null, notionalHours: null },
    }],
  })));
  render(<Quality />);
  expect(await screen.findByText(/Selection unknown for all 3 positions/)).toBeVisible();
  expect(screen.getByText("$1,000.00")).toBeVisible();
  expect(screen.queryByText(/0 of 3 positions/)).toBeNull();
  expect(screen.queryByText(/Time outside selection/)).toBeNull();
});

it("replaces the selections when swapping a flat account with a held position", async () => {
  const flat = { ...latest, positions: 0, gross: "0", outsideCount: 0, outside: "0", outsideShare: null };
  const a = { ...account, result, exposure };
  const b = { ...account, key: "b", result: null, exposure: { ...exposure, latest: flat } };
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ ...report, accounts: [a, b] }))
    .mockResolvedValueOnce(Response.json({ ...report, accounts: [b, a] }));
  vi.stubGlobal("fetch", fetcher);
  render(<Quality />);
  const left = await screen.findByRole("combobox", { name: /Account A/ });
  expect(left).toHaveValue("a+b");
  expect(screen.getByText(/Flat at this sample/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Swap accounts" }));
  await waitFor(() => expect(left).toHaveValue("b"));
  expect(fetcher.mock.calls[1][0]).toContain("left=b");
  expect(fetcher.mock.calls[1][0]).toContain("right=a%2Bb");
  expect(screen.getByText(/2 of 3 positions · 60/)).toBeVisible();
  expect(screen.getByText(/Flat at this sample/)).toBeVisible();
});

it("keeps the most recent window when a superseded request resolves late", async () => {
  let finish!: (response: Response) => void;
  const slow = new Promise<Response>(resolve => { finish = resolve; });
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json(report))
    .mockReturnValueOnce(slow)
    .mockResolvedValueOnce(Response.json({ ...report, accounts: [{ ...account, result, exposure }] }));
  vi.stubGlobal("fetch", fetcher);
  render(<Quality />);
  const window = await screen.findByRole("combobox", { name: /Window/ });
  fireEvent.change(window, { target: { value: "30" } });
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  fireEvent.change(window, { target: { value: "1" } });
  expect(await screen.findByText("−$19.00")).toBeVisible();
  expect(fetcher.mock.calls[1][1].signal.aborted).toBe(true);
  finish(Response.json(report));
  await slow;
  expect(screen.getByText("−$19.00")).toBeVisible();
});

it("links a specific experiment and requests a new window without writing", async () => {
  const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () => Response.json(report));
  vi.stubGlobal("fetch", fetcher);
  render(<Quality initialAccount="a+b" />);
  expect(await screen.findByText("Shared source decisions")).toBeVisible();
  expect(screen.getByText(/Missing oracle 1/)).toBeVisible();
  expect(screen.getByText(/Unknown version 1/)).toBeVisible();
  expect(screen.getAllByText("N/A").length).toBeGreaterThan(1);
  expect(fetcher.mock.calls[0][0]).toContain("left=a%2Bb");
  fireEvent.change(screen.getByRole("combobox", { name: /Window/ }), { target: { value: "30" } });
  await waitFor(() => expect(fetcher.mock.calls[1][0]).toContain("days=30"));
  expect(fetcher.mock.calls[1][0]).toContain("right=b");
  expect(fetcher.mock.calls.every(([, init]) => init.method === "GET")).toBe(true);
});

it("keeps reconstructed closes distinct from explicit evidence and reports missing denominators", async () => {
  const execution = [{
    engine: "v1", path: "recovery", parts: 8, timed: 4, p50Ms: 120, p95Ms: 450, p99Ms: 515,
    entries: 3, verifiedOpen: 2, classified: 2, late: 1, closedEvidence: 0, prevented: 2, uncertain: 1,
    bookEntries: 2, medianDepthUsd: "534.25",
    fullCloses: 1, flatTimed: 0, flatP95Ms: null, executed: 4, priced: 3, shortfallUsd: "-1.53",
    partial: 1, requested: 2,
  }];
  const fundingOrigins = [{ engine: null, path: "unknown", unresolved: 2, enabled: 6, hours: 1 }];
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, accounts: [{ ...account, execution, fundingOrigins }], comparison: null,
  })));
  render(<Quality />);
  expect(await screen.findByText(/1 of 2 classified increases · 1 unknown/)).toBeVisible();
  expect(screen.getByText(/2 confirmed closed · 1 uncertain/)).toBeVisible();
  expect(screen.getByText(/2 of 6 unresolved/)).toBeVisible();
  fireEvent.click(screen.getByText(/v1 · recovery · 8 parts/));
  expect(screen.getByText(/Median visible depth · \$534.25 · 2 of 3/)).toBeVisible();
  expect(screen.getByText(/P50 120 ms · P95 450 ms · P99 515 ms/)).toBeVisible();
  expect(screen.getByText(/flat P95 · N\/A/)).toBeVisible();
  expect(screen.getByText(/−\$1.53 · 3 of 4 priced/)).toBeVisible();
  expect(screen.queryByText(/increases with confirmed closed/)).toBeNull();
});

it("reports shared-market opportunities without inferring historical margin", async () => {
  const sharedMarket = [{ account: "A", engine: "v1", reserved: 6, increases: 2, opposite: 3,
    isolated: 1, measured: 0, peakGrossUsd: null, peakMarginUsd: null }];
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, comparison: { ...report.comparison, sharedMarket },
  })));
  render(<Quality />);
  expect(await screen.findByText(/2 increased exposure on A/)).toBeVisible();
  expect(screen.getByText(/Opposite side 3 · Isolated margin 1/)).toBeVisible();
  expect(screen.getByText(/Combined exposure measured on 0 of 2/)).toBeVisible();
  expect(screen.queryByText(/Peak margin/)).toBeNull();
});

it("warns about a capped sample and never compares it", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, accounts: [{ ...account, truncated: true }], comparison: null,
  })));
  render(<Quality />);
  expect(await screen.findByText("Partial decision history")).toBeVisible();
  expect(screen.queryByText("Shared source decisions")).toBeNull();
});

it("recovers from a removed account and shows the empty state", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ detail: "Unknown account" }, { status: 422 }))
    .mockResolvedValueOnce(Response.json({ ...report, accounts: [], options: [], comparison: null })));
  render(<Quality initialAccount="archived" />);
  fireEvent.click(await screen.findByText("Reset selection"));
  expect(await screen.findByText("No paper accounts")).toBeVisible();
});
