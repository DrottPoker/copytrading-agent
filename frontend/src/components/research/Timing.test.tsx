import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ResearchNav } from "./ResearchNav";
import { Timing } from "./Timing";

const report = {
  days: 7, asOf: "2026-12-20T03:00:00Z", enabled: 12, synced: 10, limit: 500, truncated: false,
  closures: 41, sources: 9, valid: 40, holding: { p50Ms: 18000, p95Ms: 90000 },
  thresholds: [{ ms: 2000, closed: 4, positiveShare: 0.008 }, { ms: 10000, closed: 9, positiveShare: 0.11 }],
  matched: 14, ambiguous: 2, missingClocks: 1, timed: 13, timedSources: 4, withDepth: 3,
  executed: 5, lateWithEntry: 1, beforeReceipt: 1, beforeDecision: 3,
  receipt: { p50Ms: 500, p95Ms: 750 }, processing: { p50Ms: 300, p95Ms: 650 },
  decision: { p50Ms: 800, p95Ms: 1200 },
};

afterEach(() => vi.unstubAllGlobals());

it("links to timing, splits observed delays and changes the threshold without a second request", async () => {
  const request = vi.fn(async () => Response.json(report));
  vi.stubGlobal("fetch", request);
  render(<><ResearchNav active="timing" /><Timing /></>);
  expect(screen.getByRole("link", { name: "Copy timing" })).toHaveAttribute("href", "/research/timing");
  expect(await screen.findByText("4 of 40 · 10.0%")).toBeVisible();
  expect(screen.getByText("0.80%")).toBeVisible();
  expect(screen.getByText(/1 had an entry and 2 were skipped/)).toBeVisible();
  expect(screen.getByText("24 without a match")).toBeVisible();
  expect(screen.getByText("3 of 14 with recorded depth")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "10 s" }));
  expect(screen.getByText("9 of 40 · 22.5%")).toBeVisible();
  expect(screen.getByText("11.00%")).toBeVisible();
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "30" } });
  expect(await screen.findByRole("button", { name: "10 s" })).toHaveAttribute("aria-pressed", "true");
  expect(request).toHaveBeenCalledTimes(2);
});

it("keeps unavailable results distinct from zero and warns on a capped sample", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    ...report, timed: 0, timedSources: 0, beforeReceipt: 0, beforeDecision: 0, missingClocks: 14,
    thresholds: [{ ms: 2000, closed: 0, positiveShare: null }], truncated: true,
  })));
  render(<Timing />);
  expect(await screen.findByText("Partial history")).toBeVisible();
  expect(screen.getByText("No winning trades")).toBeVisible();
  expect(screen.getByText("N/A")).toBeVisible();
  expect(screen.getByText(/No matched openings/)).toBeVisible();
  expect(screen.queryByRole("meter", { name: "Share of source profits" })).toBeNull();
});

it("discards a superseded window and lets the user retry a failed read", async () => {
  let finish!: (response: Response) => void;
  const slow = new Promise<Response>(resolve => { finish = resolve; });
  const request = vi.fn().mockReturnValueOnce(slow)
    .mockResolvedValueOnce(Response.json({ detail: "Offline" }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ ...report, days: 1, valid: 0, closures: 0, thresholds: [] }));
  vi.stubGlobal("fetch", request);
  render(<Timing />);
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "1" } });
  expect(await screen.findByText("Offline")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText("No usable holding times")).toBeVisible();
  finish(Response.json(report));
  await waitFor(() => expect(request.mock.calls[0][1].signal.aborted).toBe(true));
  expect(request.mock.calls[2][0]).toContain("/research/timing?days=1");
  expect(screen.queryByText("Source holding times")).toBeNull();
});
