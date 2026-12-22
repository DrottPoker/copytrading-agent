"use client";

import { Plus } from "lucide-react";
import type { ReactNode } from "react";

import { Dialog } from "@/components/ui/client";
import { buttonClass, Spinner } from "@/components/ui/primitives";
import { cx } from "@/lib/cx";
import { formatUsd } from "@/lib/format";
import {
  formatHoldHours,
  MAX_HOLD_HOURS,
  MAX_SOURCE_HOLD_HOURS,
  MIN_HOLD_HOURS,
  MIN_SOURCE_HOLD_HOURS,
  parseHoldHours,
  parseSourceHoldHours,
} from "@/lib/trading/experiments";
import type { PaperExperimentRules } from "@/types/paper";

export type CreateAccountDraft = {
  accountType: "paper" | "live";
  /** A paper account follows the live rules unless it is an experiment. */
  copyRules: "live" | "experiment";
  experimentJoinPreexisting: boolean;
  experimentShareCrossMarket: boolean;
  experimentWaitForMinimum: boolean;
  experimentTimeLimit: boolean;
  experimentTimeLimitHours: string;
  experimentSourceHold: boolean;
  experimentSourceHoldHours: string;
  liveLabel: string;
  liveVaultAddress: string;
  liveWalletAddress: string;
  open: boolean;
  startingBalance: string;
};

export const DEFAULT_CREATE_DRAFT: CreateAccountDraft = {
  accountType: "paper",
  copyRules: "live",
  experimentJoinPreexisting: false,
  experimentShareCrossMarket: false,
  experimentWaitForMinimum: false,
  experimentTimeLimit: false,
  experimentTimeLimitHours: "24",
  experimentSourceHold: false,
  experimentSourceHoldHours: "1",
  liveLabel: "Main wallet",
  liveVaultAddress: "",
  liveWalletAddress: "",
  open: false,
  startingBalance: "1000",
};

/** The experiment rules of a paper draft as the API takes them; null for the live rules. */
export function draftExperiment(draft: CreateAccountDraft): PaperExperimentRules | null {
  if (draft.accountType !== "paper" || draft.copyRules !== "experiment") {
    return null;
  }
  return {
    joinPreexistingOnAdd: draft.experimentJoinPreexisting,
    ...(draft.experimentShareCrossMarket ? { shareCrossMarket: true } : {}),
    ...(draft.experimentWaitForMinimum ? { waitForMinimum: true } : {}),
    retainedSourceMaxHoldHours: draft.experimentTimeLimit ? draft.experimentTimeLimitHours.trim() : null,
    ...(draft.experimentSourceHold ? { minSourceHoldHours: draft.experimentSourceHoldHours.trim() } : {}),
  };
}

/** Why a paper experiment draft cannot be created yet, or null when it can. */
export function draftExperimentProblem(draft: CreateAccountDraft): string | null {
  const experiment = draftExperiment(draft);
  if (experiment === null) {
    return null;
  }
  if (experiment.waitForMinimum && experiment.joinPreexistingOnAdd) {
    return "Waiting for the minimum requires a new source position.";
  }
  if (
    !experiment.shareCrossMarket &&
    !experiment.waitForMinimum &&
    !experiment.joinPreexistingOnAdd &&
    experiment.retainedSourceMaxHoldHours === null &&
    experiment.minSourceHoldHours === undefined
  ) {
    return "Choose at least one rule for the experiment.";
  }
  if (experiment.retainedSourceMaxHoldHours !== null && parseHoldHours(experiment.retainedSourceMaxHoldHours) === null) {
    return `Enter a time limit between ${formatHoldHours(MIN_HOLD_HOURS)} and ${formatHoldHours(MAX_HOLD_HOURS)}.`;
  }
  if (experiment.minSourceHoldHours != null && parseSourceHoldHours(experiment.minSourceHoldHours) === null) {
    return `Enter a source holding time between ${formatHoldHours(MIN_SOURCE_HOLD_HOURS)} and ${formatHoldHours(MAX_SOURCE_HOLD_HOURS)}.`;
  }
  return null;
}

const DRAFT_STORAGE_KEY = "copyagent.accounts.createAccountDraft";

/** Keeps an unfinished account form across reloads in the same tab. */
export function readCreateDraft(accountType: CreateAccountDraft["accountType"] = "paper"): CreateAccountDraft {
  const empty = { ...DEFAULT_CREATE_DRAFT, accountType };
  try {
    const key = `${DRAFT_STORAGE_KEY}.${accountType}`;
    const saved = window.sessionStorage.getItem(key);
    const raw = saved ?? window.sessionStorage.getItem(DRAFT_STORAGE_KEY);
    if (!raw) {
      return empty;
    }
    const parsed = JSON.parse(raw) as Partial<CreateAccountDraft>;
    if (parsed.accountType !== accountType) return empty;
    if (!saved) {
      window.sessionStorage.setItem(key, raw);
      window.sessionStorage.removeItem(DRAFT_STORAGE_KEY);
    }
    return {
      accountType,
      copyRules: parsed.copyRules === "experiment" ? "experiment" : "live",
      experimentShareCrossMarket: parsed.experimentShareCrossMarket === true,
      experimentWaitForMinimum: parsed.experimentWaitForMinimum === true,
      experimentJoinPreexisting: parsed.experimentJoinPreexisting === true,
      experimentTimeLimit: parsed.experimentTimeLimit === true,
      experimentTimeLimitHours:
        typeof parsed.experimentTimeLimitHours === "string"
          ? parsed.experimentTimeLimitHours
          : DEFAULT_CREATE_DRAFT.experimentTimeLimitHours,
      experimentSourceHold: parsed.experimentSourceHold === true,
      experimentSourceHoldHours:
        typeof parsed.experimentSourceHoldHours === "string"
          ? parsed.experimentSourceHoldHours
          : DEFAULT_CREATE_DRAFT.experimentSourceHoldHours,
      liveLabel: typeof parsed.liveLabel === "string" ? parsed.liveLabel : DEFAULT_CREATE_DRAFT.liveLabel,
      liveVaultAddress: typeof parsed.liveVaultAddress === "string" ? parsed.liveVaultAddress : "",
      liveWalletAddress: typeof parsed.liveWalletAddress === "string" ? parsed.liveWalletAddress : "",
      open: parsed.open === true,
      startingBalance:
        typeof parsed.startingBalance === "string" ? parsed.startingBalance : DEFAULT_CREATE_DRAFT.startingBalance,
    };
  } catch {
    return empty;
  }
}

export function writeCreateDraft(draft: CreateAccountDraft) {
  try {
    const key = `${DRAFT_STORAGE_KEY}.${draft.accountType}`;
    if (draft.open) {
      window.sessionStorage.setItem(key, JSON.stringify(draft));
    } else {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Session storage is optional.
  }
}

export function CreateAccountDialog({
  draft,
  error,
  isSubmitting,
  liveTradingEnabled,
  onChange,
  onClose,
  onSubmit,
}: {
  draft: CreateAccountDraft;
  error: string | null;
  isSubmitting: boolean;
  liveTradingEnabled: boolean;
  onChange: (patch: Partial<CreateAccountDraft>) => void;
  onClose: () => void;
  onSubmit: () => void;
}) {
  const balance = Number(draft.startingBalance);
  const experimentProblem = draftExperimentProblem(draft);
  const canCreate =
    !isSubmitting &&
    (draft.accountType === "paper"
      ? Number.isFinite(balance) && balance > 0 && experimentProblem === null
      : draft.liveLabel.trim().length > 0);
  const isExperiment = draft.accountType === "paper" && draft.copyRules === "experiment";

  return (
    <Dialog
      open={draft.open}
      onClose={onClose}
      title={isExperiment ? "New experiment" : draft.accountType === "paper" ? "New paper account" : "New live account"}
      description={draft.accountType === "paper"
        ? "Simulated capital only. The account starts stopped."
        : liveTradingEnabled
          ? "This account starts disabled. Starting it later allows real orders on Hyperliquid."
          : "This account starts disabled. Live trading is turned off on the server."}
      footer={
        <>
          <button type="button" className={buttonClass()} onClick={onClose} disabled={isSubmitting}>
            Cancel
          </button>
          <button
            type="submit"
            form="create-account-form"
            className={buttonClass({ variant: "primary" })}
            disabled={!canCreate}
          >
            {isSubmitting ? <Spinner /> : <Plus className="h-3.5 w-3.5" aria-hidden="true" />}
            Create {isExperiment ? "experiment" : draft.accountType} account
          </button>
        </>
      }
    >
      <form
        id="create-account-form"
        className="grid gap-4"
        onSubmit={(event) => {
          event.preventDefault();
          onSubmit();
        }}
      >
        {draft.accountType === "paper" ? (
          <div className="grid gap-4">
            <label className="grid gap-1">
              <span className="text-sm font-medium">Starting balance</span>
              <div className="relative">
                <span className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-sm text-fg-3">$</span>
                <input
                  data-autofocus
                  className="field w-full pl-6 tabular-nums"
                  inputMode="decimal"
                  min="0.01"
                  onChange={(event) => onChange({ startingBalance: event.target.value })}
                  step="0.01"
                  type="number"
                  value={draft.startingBalance}
                />
              </div>
              <span className="text-xs text-fg-3">
                The account copies with {formatUsd(Number.isFinite(balance) ? balance : 0)} of simulated capital.
              </span>
            </label>
            <fieldset className="grid gap-2">
              <legend className="mb-1 text-sm font-medium">Copy rules</legend>
              <div className="grid gap-2 sm:grid-cols-2">
                <TypeOption
                  active={draft.copyRules === "live"}
                  description="One source per market. Execution and risk checks can still differ from live trading."
                  label="Live rules"
                  onSelect={() => onChange({ copyRules: "live" })}
                />
                <TypeOption
                  active={draft.copyRules === "experiment"}
                  description="Changes chosen rules on purpose. Its results never predict live trading."
                  label="Experiment"
                  onSelect={() => onChange({ copyRules: "experiment" })}
                />
              </div>
              {isExperiment ? (
                <div className="grid gap-3 rounded-md border border-line px-3 py-2.5">
                  <RuleOption
                    checked={draft.experimentShareCrossMarket}
                    description="Allow multiple sources on the same side in cross margin. The first source sets the leverage."
                    label="Share a market across sources"
                    onChange={(checked) => onChange({ experimentShareCrossMarket: checked })}
                  />
                  <RuleOption
                    checked={draft.experimentWaitForMinimum}
                    description="Wait for a new position and its adds to reach the order minimum. A reduction, a change of source selection or expiry cancels the wait."
                    label="Wait for the minimum order"
                    onChange={(checked) => onChange({ experimentWaitForMinimum: checked, ...(checked ? { experimentJoinPreexisting: false } : {}) })}
                  />
                  <RuleOption
                    checked={draft.experimentJoinPreexisting}
                    description="When a source adds to a position it held before it was followed, copy the add's own share. The live rules skip these adds."
                    label="Join earlier positions on the next add"
                    onChange={(checked) => onChange({ experimentJoinPreexisting: checked, ...(checked ? { experimentWaitForMinimum: false } : {}) })}
                  />
                  <RuleOption
                    checked={draft.experimentTimeLimit}
                    description="Close a copy at market once its source has been reduce only, kept only to close its copies, for this long."
                    label="Time limit for reduce-only sources"
                    onChange={(checked) => onChange({ experimentTimeLimit: checked })}
                  >
                    {draft.experimentTimeLimit ? (
                      <HoursField
                        label="Time limit in hours"
                        max={MAX_HOLD_HOURS}
                        min={MIN_HOLD_HOURS}
                        onChange={(value) => onChange({ experimentTimeLimitHours: value })}
                        step="0.25"
                        value={draft.experimentTimeLimitHours}
                      />
                    ) : null}
                  </RuleOption>
                  <RuleOption
                    checked={draft.experimentSourceHold}
                    description="Open and grow copies only while the source typically holds its positions at least this long. A skipped source keeps its place in the selection."
                    label="Shortest holding time of a source"
                    onChange={(checked) => onChange({ experimentSourceHold: checked })}
                  >
                    {draft.experimentSourceHold ? (
                      <HoursField
                        label="Shortest source holding time in hours"
                        max={MAX_SOURCE_HOLD_HOURS}
                        min={MIN_SOURCE_HOLD_HOURS}
                        onChange={(value) => onChange({ experimentSourceHoldHours: value })}
                        step="any"
                        value={draft.experimentSourceHoldHours}
                      />
                    ) : null}
                  </RuleOption>
                  <p className="text-xs text-fg-3">
                    The rules are fixed for the life of the account. Its fills run under a copy policy of their own
                    and never mix with the accounts on the live rules.
                  </p>
                  {experimentProblem ? <p className="text-xs text-warning">{experimentProblem}</p> : null}
                </div>
              ) : null}
            </fieldset>
          </div>
        ) : (
          <div className="grid gap-3">
            <label className="grid gap-1">
              <span className="text-sm font-medium">Name</span>
              <input
                data-autofocus
                className="field"
                maxLength={120}
                onChange={(event) => onChange({ liveLabel: event.target.value })}
                placeholder="Main wallet"
                value={draft.liveLabel}
              />
            </label>
            <label className="grid gap-1">
              <span className="text-sm font-medium">Wallet address</span>
              <input
                className="field font-mono text-xs"
                onChange={(event) => onChange({ liveWalletAddress: event.target.value })}
                placeholder="Empty uses HYPERLIQUID_WALLET_ADDRESS"
                spellCheck={false}
                value={draft.liveWalletAddress}
              />
            </label>
            <label className="grid gap-1">
              <span className="text-sm font-medium">
                Vault address <span className="font-normal text-fg-3">(optional)</span>
              </span>
              <input
                className="field font-mono text-xs"
                onChange={(event) => onChange({ liveVaultAddress: event.target.value })}
                placeholder="0x..."
                spellCheck={false}
                value={draft.liveVaultAddress}
              />
            </label>
            <p className="text-xs text-fg-3">
              The signing key never leaves the server. The account needs a complete exchange reconciliation before it
              can trade.
            </p>
          </div>
        )}

        {error ? <p className="text-sm text-negative">{error}</p> : null}
      </form>
    </Dialog>
  );
}

function RuleOption({
  checked,
  children,
  description,
  label,
  onChange,
}: {
  checked: boolean;
  children?: ReactNode;
  description: string;
  label: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <div className="grid gap-0.5">
      <label className="flex items-start gap-2 text-sm font-medium">
        <input
          checked={checked}
          className="mt-0.5"
          onChange={(event) => onChange(event.target.checked)}
          type="checkbox"
        />
        <span>
          {label}
          <span className="block text-xs font-normal text-fg-3">{description}</span>
        </span>
      </label>
      {children ? <div className="pl-6">{children}</div> : null}
    </div>
  );
}

function HoursField({
  label,
  max,
  min,
  onChange,
  step,
  value,
}: {
  label: string;
  max: number;
  min: number;
  onChange: (value: string) => void;
  step: string;
  value: string;
}) {
  return (
    <label className="mt-1.5 flex items-center gap-2 text-xs text-fg-2">
      <input
        aria-label={label}
        className="field h-7 w-24 tabular-nums"
        inputMode="decimal"
        max={max}
        min={min}
        onChange={(event) => onChange(event.target.value)}
        step={step}
        type="number"
        value={value}
      />
      hours
    </label>
  );
}

function TypeOption({
  active,
  description,
  label,
  onSelect,
}: {
  active: boolean;
  description: string;
  label: string;
  onSelect: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onSelect}
      className={cx(
        "rounded-md border px-3 py-2.5 text-left transition-colors",
        active ? "border-fg bg-surface-2" : "border-line hover:border-line-strong hover:bg-surface-2",
      )}
    >
      <span className="flex items-center gap-2 text-sm font-medium">
        <span
          aria-hidden="true"
          className={cx(
            "flex h-3.5 w-3.5 items-center justify-center rounded-full border",
            active ? "border-fg" : "border-line-strong",
          )}
        >
          {active ? <span className="h-1.5 w-1.5 rounded-full bg-fg" /> : null}
        </span>
        {label}
      </span>
      <span className="mt-1 block text-xs text-fg-3">{description}</span>
    </button>
  );
}
