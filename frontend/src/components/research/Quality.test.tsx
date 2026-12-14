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
