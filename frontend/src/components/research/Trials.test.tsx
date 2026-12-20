import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ConfirmProvider } from "@/components/ui/client";

import { Trials } from "./Trials";

const trial = {
  id: "fake-id", kind: "B", status: "running", trialNumber: 1, registered: 1000, stage: "paper_pair",
  totalWeeks: 1, currentWeek: 1, completedWeeks: 0, accounts: { control: "paper/a", waiting: "paper/b" },
  lossBudgetUsd: "20", end: 604801000, due: 604801000, result: null,
};
const dashboard = { trials: [], engineering: ["ledger_reconciliation"], parityGaps: ["gap"], now: 10000 };

function show(fetcher: ReturnType<typeof vi.fn>) {
  vi.stubGlobal("fetch", fetcher);
  render(<ConfirmProvider><Trials /></ConfirmProvider>);
}

afterEach(() => { vi.unstubAllGlobals(); });

it("requires a loss budget and explicit confirmation before starting a paper pair", async () => {
  let started = false;
  const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      started = true;
      return Response.json(trial);
    }
    return Response.json({ ...dashboard, trials: started ? [trial] : [] });
  });
  show(fetcher);
  const start = await screen.findByRole("button", { name: "Start trial" });
  expect(start).toBeDisabled();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "B" } });
  fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "20" } });
  fireEvent.click(start);
  expect(started).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Confirm study" }));
  const link = await screen.findByRole("link", { name: "control · paper/a" });
  expect(link).toHaveAttribute("href", "/research?account=paper%2Fa");
  const posts = fetcher.mock.calls.filter(([,init]) => init?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0][1]?.body))).toMatchObject({ kind: "B", lossBudgetUsd: "20", confirmed: true });
  expect(fetcher.mock.calls.every(([url]) => url.endsWith("/research/trials"))).toBe(true);
});

it("shows missing collection on the existing research page without starting a trial", async () => {
  const evidence = {
    apiHistory: false, apiTrials: false, live: false, accountsEnabled: true,
    members: 0, selected: 0, linked: 0, activated: 0, decisions: 20, clocks: 12, books: 0,
    historyBytes: 12345, databaseBytes: 45678, issues: ["No selection recorded"],
  };
  const fetcher = vi.fn(async () => Response.json({ ...dashboard, evidence, blocked: "Disabled" }));
  show(fetcher);
  expect(await screen.findByText(/No selection recorded/)).toBeVisible();
  expect(screen.getByText(/12 of 20 decisions with clocks/)).toBeVisible();
  expect(screen.getByRole("link", { name: "Data quality" })).toHaveAttribute("href", "/research/quality");
  expect(screen.getByRole("combobox")).toHaveValue("C24");
  expect(screen.getByRole("button", { name: "Start trial" })).toBeDisabled();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("separates unavailable controls from measured short trades before selection", async () => {
  const selection = {
    eligible: 5, slots: 2, windowDays: 30,
    churn: { entered: 1, left: 1, previous: "2026-01-01T00:00:00Z" },
    active: { wallets: 1, covered: 1, timed: 4, closed: 4, within10s: 2, positiveShare: 0.25 },
    unselected: { wallets: 4, covered: 0, timed: 0, closed: 0, within10s: 0, positiveShare: null },
  };
  const evidence = { selection, issues: [], historyBytes: 123, databaseBytes: 456 };
  show(vi.fn(async () => Response.json({ ...dashboard, evidence })));
  expect(await screen.findByText(/1 of 2 slots empty · 1 joined and 1 left/)).toBeVisible();
  expect(screen.getByText("25.0%")).toBeVisible();
  expect(screen.getByText("Eligible, unselected").closest("tr")).toHaveTextContent(/0 \/ 4.*Unavailable/);
});

it("requires confirmation to cancel and keeps the outcome in the register", async () => {
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({});
    return Response.json({ ...dashboard, trials: [trial] });
  });
  show(fetcher);
  fireEvent.click(await screen.findByRole("button", { name: "Cancel trial" }));
  expect(fetcher).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "End trial" }));
  await waitFor(() => expect(fetcher.mock.calls.some(([url]) => url.endsWith("/research/trials/fake-id/cancel"))).toBe(true));
});

it("keeps an overdue sample distinct from a measured timeout cost", async () => {
  const pair = { observed: false, matched: 4, forcedExecutions: 0, forcedCompletions: 0,
    overdueSamples: 2, control: { retained: "500" }, candidate: { retained: "450" } };
  const result = { verdict: "incomplete", reasons: [], pair };
  show(vi.fn(async () => Response.json({ ...dashboard,
    trials: [{ ...trial, kind: "C72", status: "complete", result }] })));
  fireEvent.click(await screen.findByText(/#1 · Retained positions/));
  expect(screen.getByText(/Rule untested/)).toBeVisible();
  fireEvent.click(screen.getByText(/Pair details · 4 matched parts/));
  expect(screen.getByText(/Overdue samples 2/)).toBeVisible();
  expect(screen.queryByText(/Shortfall/)).toBeNull();
});

it("separates scored weeks and incomplete references in the final register", async () => {
  const top = { complete: 12, net: "0.011", fundingUsd: "-1", costUsd: "2", cash: "0", inactive: "2",
    replacements: 5, transitions: 11 };
  const tier = { weeks: 12, eligible: 300, covered: 299, unselected: 180, unselectedCovered: 179,
    arms: { top }, random: { planned: 12000, valid: 11995, net: null } };
  const diagnostics = { validation: { "1000": tier }, holdout: null };
  const result = { verdict: "continue_paper", reasons: [], diagnostics };
  show(vi.fn(async () => Response.json({ ...dashboard,
    trials: [{ ...trial, kind: "A", status: "complete", result }] })));
  fireEvent.click(await screen.findByText(/#1 · Ranking/));
  fireEvent.click(screen.getByText("Capital, coverage and turnover"));
  expect(screen.getByText(/179 of 180 outside/)).toBeVisible();
  expect(screen.getByText("Top ten").closest("tr")).toHaveTextContent(/1.100%.*5 across 11/);
  expect(screen.getByText(/11995 of 12000 complete · Mean net Unavailable/)).toBeVisible();
  expect(screen.getByText("Coverage unavailable")).toBeVisible();
});

it("keeps historical decisions visible when enrollment is disabled", async () => {
  const result = { verdict: "continue_paper", reasons: ["best_week_dependency"], difference: "0.015",
    intervals: { 2: { low: "-0.012", high: "0.03" } }, lossesUsd: { base: "10" } };
  show(vi.fn(async () => Response.json({ ...dashboard, blocked: "Disabled",
    trials: [{ ...trial, kind: "A", status: "complete", result }] })));
  expect(await screen.findByText("Disabled")).toBeInTheDocument();
  fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "20" } });
  expect(screen.getByRole("button", { name: "Start trial" })).toBeDisabled();
  expect(screen.getByText("best week dependency")).toBeInTheDocument();
  expect(screen.getByText("-1.200 pp")).toBeInTheDocument();
});
