import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SELECTED_ACCOUNT_STORAGE_KEY } from "@/lib/selected-account";

const pushMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, refresh: vi.fn() }),
}));

import { AnalyticsScopeControls } from "./AnalyticsScopeControls";

const accounts = [
  { balanceResetAt: "2026-11-20T12:00:00Z", key: "paper_main", label: "Main", policyStartedAt: null },
  { balanceResetAt: null, key: "paper_test", label: "Test", policyStartedAt: null },
];

describe("AnalyticsScopeControls", () => {
  afterEach(() => {
    pushMock.mockReset();
    window.localStorage.clear();
  });

  it("shows the account and period the page describes", () => {
    render(<AnalyticsScopeControls accountKey="paper_main" accounts={accounts} period="7d" />);

    expect(screen.getByRole("combobox", { name: "Paper account" })).toHaveValue("paper_main");
    expect(screen.getByRole("combobox", { name: "Period" })).toHaveValue("7d");
  });

  it("makes a chosen account the selected one and keeps the period", () => {
    render(<AnalyticsScopeControls accountKey="paper_main" accounts={accounts} period="30d" />);

    fireEvent.change(screen.getByRole("combobox", { name: "Paper account" }), { target: { value: "paper_test" } });

    expect(window.localStorage.getItem(SELECTED_ACCOUNT_STORAGE_KEY)).toBe("paper_test");
    expect(pushMock).toHaveBeenCalledWith("/analytics?account=paper_test&period=30d");
  });

  it("marks an experiment account in the account list", () => {
    render(
      <AnalyticsScopeControls
        accountKey="paper_main"
        accounts={[
          ...accounts,
          {
            balanceResetAt: null,
            experiment: { joinPreexistingOnAdd: true, retainedSourceMaxHoldHours: null },
            key: "experiment_1000",
            label: "Experiment 1,000 USD",
            policyStartedAt: null,
          },
        ]}
        period="reset"
      />,
    );

    expect(screen.getByRole("option", { name: "Experiment 1,000 USD (experiment)" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Main" })).toBeInTheDocument();
  });

  it("changes the period for the same account", () => {
    render(<AnalyticsScopeControls accountKey="paper_main" accounts={accounts} period="reset" />);

    fireEvent.change(screen.getByRole("combobox", { name: "Period" }), { target: { value: "policy" } });

    expect(pushMock).toHaveBeenCalledWith("/analytics?account=paper_main&period=policy");
    expect(window.localStorage.getItem(SELECTED_ACCOUNT_STORAGE_KEY)).toBeNull();
  });
});
