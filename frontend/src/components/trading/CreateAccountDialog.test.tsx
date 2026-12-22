import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  CreateAccountDialog,
  DEFAULT_CREATE_DRAFT,
  draftExperiment,
  draftExperimentProblem,
  readCreateDraft,
  writeCreateDraft,
  type CreateAccountDraft,
} from "./CreateAccountDialog";

const experimentDraft: CreateAccountDraft = { ...DEFAULT_CREATE_DRAFT, copyRules: "experiment", open: true };

function ControlledDialog({ onSubmit }: { onSubmit: (draft: CreateAccountDraft) => void }) {
  const [draft, setDraft] = useState<CreateAccountDraft>({ ...DEFAULT_CREATE_DRAFT, open: true });
  return (
    <CreateAccountDialog
      draft={draft}
      error={null}
      isSubmitting={false}
      liveTradingEnabled={false}
      onChange={(patch) => setDraft((current) => ({ ...current, ...patch }))}
      onClose={() => undefined}
      onSubmit={() => onSubmit(draft)}
    />
  );
}

describe("paper experiment drafts", () => {
  afterEach(() => {
    window.sessionStorage.clear();
  });

  it("send no experiment for the live rules or a live account", () => {
    expect(draftExperiment({ ...DEFAULT_CREATE_DRAFT, experimentJoinPreexisting: true })).toBeNull();
    expect(draftExperiment({ ...experimentDraft, accountType: "live" })).toBeNull();
  });

  it("send only the rules the experiment turns on", () => {
    expect(draftExperiment({ ...experimentDraft, experimentJoinPreexisting: true })).toEqual({
      joinPreexistingOnAdd: true,
      retainedSourceMaxHoldHours: null,
    });
    expect(
      draftExperiment({ ...experimentDraft, experimentTimeLimit: true, experimentTimeLimitHours: " 12 " }),
    ).toEqual({ joinPreexistingOnAdd: false, retainedSourceMaxHoldHours: "12" });
  });

  it("restores shared markets only for an explicit experiment", () => {
    const draft = { ...experimentDraft, experimentShareCrossMarket: true };
    writeCreateDraft(draft);
    expect(draftExperimentProblem(draft)).toBeNull();
    expect(draftExperiment(readCreateDraft())?.shareCrossMarket).toBe(true);
    expect(draftExperiment({ ...draft, copyRules: "live" })).toBeNull();
  });

  it("keeps minimum waiting separate from joining earlier positions", () => {
    const draft = { ...experimentDraft, experimentWaitForMinimum: true };
    expect(draftExperimentProblem(draft)).toBeNull();
    expect(draftExperiment(draft)?.waitForMinimum).toBe(true);
    expect(draftExperimentProblem({ ...draft, experimentJoinPreexisting: true })).toMatch(/new source position/);
  });

  it("ask for sources that hold long enough", () => {
    const draft = { ...experimentDraft, experimentSourceHold: true, experimentSourceHoldHours: " 4 " };
    writeCreateDraft(draft);

    expect(draftExperiment(readCreateDraft())).toEqual({
      joinPreexistingOnAdd: false,
      minSourceHoldHours: "4",
      retainedSourceMaxHoldHours: null,
    });
    expect(draftExperimentProblem(draft)).toBeNull();
    expect(draftExperimentProblem({ ...draft, experimentSourceHoldHours: "0" })).toBe(
      "Enter a source holding time between 6m and 7d.",
    );
  });

  it("need a rule and a time limit the backend accepts", () => {
    expect(draftExperimentProblem(experimentDraft)).toBe("Choose at least one rule for the experiment.");
    expect(
      draftExperimentProblem({ ...experimentDraft, experimentTimeLimit: true, experimentTimeLimitHours: "0.1" }),
    ).toBe("Enter a time limit between 15m and 30d.");
    expect(draftExperimentProblem({ ...experimentDraft, experimentTimeLimit: true })).toBeNull();
    expect(draftExperimentProblem(DEFAULT_CREATE_DRAFT)).toBeNull();
  });

  it("survive a reload of the tab", () => {
    writeCreateDraft({
      ...experimentDraft,
      experimentTimeLimit: true,
      experimentTimeLimitHours: "6",
    });

    expect(readCreateDraft()).toMatchObject({
      copyRules: "experiment",
      experimentJoinPreexisting: false,
      experimentTimeLimit: true,
      experimentTimeLimitHours: "6",
    });
  });

  it("fall back to the live rules for a draft stored before experiments", () => {
    window.sessionStorage.setItem(
      "copyagent.accounts.createAccountDraft",
      JSON.stringify({ accountType: "paper", open: true, startingBalance: "500" }),
    );

    expect(readCreateDraft()).toMatchObject({
      copyRules: "live",
      experimentJoinPreexisting: false,
      experimentTimeLimit: false,
      experimentTimeLimitHours: "24",
      startingBalance: "500",
    });
  });
});

describe("CreateAccountDialog", () => {
  it("creates a paper account on the live rules by default", () => {
    render(<ControlledDialog onSubmit={vi.fn()} />);

    expect(screen.getByRole("button", { name: /Live rules/ })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create paper account" })).toBeEnabled();
  });

  it("asks for a rule before it creates an experiment", () => {
    const onSubmit = vi.fn();
    render(<ControlledDialog onSubmit={onSubmit} />);

    fireEvent.click(screen.getByRole("button", { name: /Experiment/ }));

    const create = screen.getByRole("button", { name: "Create experiment account" });
    expect(create).toBeDisabled();
    expect(screen.getByText("Choose at least one rule for the experiment.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("checkbox", { name: /Time limit for reduce-only sources/ }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "Time limit in hours" }), { target: { value: "8" } });
    expect(create).toBeEnabled();

    fireEvent.click(screen.getByRole("checkbox", { name: /Shortest holding time of a source/ }));
    const hold = screen.getByRole("spinbutton", { name: "Shortest source holding time in hours" });
    fireEvent.change(hold, { target: { value: "" } });
    expect(create).toBeDisabled();
    fireEvent.change(hold, { target: { value: "2" } });
    expect(create).toBeEnabled();

    fireEvent.click(create);
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ copyRules: "experiment", experimentTimeLimit: true, experimentTimeLimitHours: "8" }),
    );
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ experimentSourceHold: true, experimentSourceHoldHours: "2" }),
    );
  });
});
