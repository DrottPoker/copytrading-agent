import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ConfirmProvider } from "@/components/ui/client";
import { readRememberedAccount, rememberSelectedAccount } from "@/lib/selected-account";
import { liveAccount, paperAccount, paperSummary, tradingAccounts } from "@/test/tradingFixtures";

import { DEFAULT_CREATE_DRAFT, readCreateDraft, writeCreateDraft } from "./CreateAccountDialog";
import { TradingWorkspace } from "./TradingWorkspace";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

const experiment = paperAccount({
  key: "experiment/X",
  label: "Trial X",
  experiment: { joinPreexistingOnAdd: false, waitForMinimum: true, retainedSourceMaxHoldHours: null },
});
const paper = paperSummary({
  accounts: [paperAccount(), experiment],
  recovery: {
    pendingFunding: 108, missingOracles: 108, missingRates: 0, pendingFundingHours: 3,
    pendingExits: 0, oldestExitAt: null, oldestPendingAt: null,
    duplicateRate: "0", replayAgeSeconds: null, stalledPasses: 0,
  },
});
const live = tradingAccounts({ accounts: [liveAccount({ status: "disabled" })] });

function mount(accountType: "live" | "paper", key: string | null = null) {
  window.history.replaceState(null, "", accountType === "paper" ? "/research" : "/trading");
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/accounts/live") && init?.method === "POST") return Response.json(live.accounts[0]);
    if (url.includes("/performance")) return Response.json({}, { status: 503 });
    return Response.json(url.includes("/paper-trading") ? paper : live);
  });
  vi.stubGlobal("fetch", fetcher);
  render(
    <ConfirmProvider>
      <TradingWorkspace accountType={accountType} initialAccountKey={key} initialCreate={false}
        initialSummary={paper} initialTradingAccounts={live} />
    </ConfirmProvider>,
  );
  return fetcher;
}

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

describe("account workspaces", () => {
  it("requests one history, skips overlapping polls and discards late account responses", async () => {
    const initial = { ...paper, detailAccountKey: "paper-test" };
    const requests: { url: URL; signal?: AbortSignal | null; resolve: (response: Response) => void }[] = [];
    vi.stubGlobal("fetch", (path: string, init?: RequestInit) => {
      if (path.includes("/performance")) return Promise.resolve(Response.json({}, { status: 503 }));
      return new Promise<Response>((resolve) => {
        requests.push({ url: new URL(path, window.location.href), signal: init?.signal, resolve });
      });
    });
    vi.useFakeTimers();
    try {
      const { unmount } = render(
        <ConfirmProvider>
          <TradingWorkspace accountType="paper" initialAccountKey={null} initialCreate={false}
            initialSummary={initial} initialTradingAccounts={live} />
        </ConfirmProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "Trial X" }));
      expect(screen.getByText("Loading copy sources and history")).toBeInTheDocument();
      expect(requests[0].url.searchParams.get("view")).toBe("research");
      expect(requests[0].url.searchParams.get("account")).toBe(experiment.key);
      expect(requests[0].url.searchParams.get("recent_fill_limit")).toBe("250");
      await act(() => vi.advanceTimersByTimeAsync(8000));
      expect(requests).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "Paper test" }));
      expect(requests[0].signal?.aborted).toBe(true);
      expect(requests[1].url.searchParams.get("account")).toBe("paper-test");
      await act(async () => requests[1].resolve(Response.json(initial)));
      await act(async () => requests[0].resolve(Response.json({ ...paper, detailAccountKey: experiment.key })));
      expect(screen.queryByText("Loading copy sources and history")).toBeNull();
      expect(screen.getByRole("button", { name: "Paper test" })).toHaveAttribute("aria-pressed", "true");
      await act(() => vi.advanceTimersByTimeAsync(4000));
      expect(requests).toHaveLength(3);
      unmount();
      expect(requests[2].signal?.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["live", "paper"] as const)("scopes the funding warning in %s", (type) => {
    mount(type);
    expect(Boolean(screen.queryByText("Paper funding is incomplete"))).toBe(type === "paper");
  });

  it("isolates experiments and keeps the selected live account out of analytics", async () => {
    rememberSelectedAccount(experiment.key);
    writeCreateDraft({ ...DEFAULT_CREATE_DRAFT, copyRules: "experiment", open: true });
    const fetcher = mount("live", "live-test");
    expect(screen.getByRole("tab", { name: /Live test/ })).toBeInTheDocument();
    expect(screen.queryByText("Trial X")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(readRememberedAccount()).toBe(experiment.key);
    expect(readRememberedAccount("live")).toBe("live-test");
    fireEvent.click(screen.getByRole("button", { name: "New live account" }));
    expect(screen.queryByRole("button", { name: /Experiment/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create live account" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([url, init]) =>
      url.endsWith("/trading/accounts/live") && init?.method === "POST" &&
      JSON.parse(String(init.body)).status === "disabled")).toBe(true));
    expect(readCreateDraft().copyRules).toBe("experiment");
    expect(fetcher.mock.calls.some(([url]) => url.includes("/performance"))).toBe(false);
  });

  it("keeps live actions unavailable on a stale account link", () => {
    mount("live", "archived-paper");
    expect(screen.getByText("Account unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start trading" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: /Live test/ }));
    fireEvent.click(screen.getByRole("button", { name: "Start trading" }));
    expect(screen.getByText("Start live trading in Live test?")).toBeInTheDocument();
  });

  it("opens a new experiment directly and requires a changed rule", () => {
    mount("paper");
    fireEvent.click(screen.getByRole("button", { name: "New experiment" }));
    expect(screen.getByRole("button", { name: "Create experiment account" })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /Wait for the minimum order/ }));
    expect(screen.getByRole("button", { name: "Create experiment account" })).toBeEnabled();
  });

  it("compares paper runs, selects the requested performance and creates only paper accounts", async () => {
    writeCreateDraft({ ...DEFAULT_CREATE_DRAFT, accountType: "live", open: true });
    const fetcher = mount("paper");
    expect(screen.queryByText("Live test")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText("Wait for minimum")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Trial X" }));
    expect(window.location.search).toBe("?account=experiment%2FX");
    expect(screen.getByRole("link", { name: "Analytics for Trial X" })).toHaveAttribute("href", "/analytics?account=experiment%2FX");
    expect(readRememberedAccount()).toBe(experiment.key);
    fireEvent.click(screen.getByRole("button", { name: "New paper account" }));
    expect(screen.queryByLabelText("Wallet address")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create paper account" }));
    await waitFor(() => expect(fetcher.mock.calls.some(([url, init]) =>
      url.endsWith("/paper-trading/accounts") && init?.method === "POST" &&
      JSON.parse(String(init.body)).accountType === "paper")).toBe(true));
    expect(fetcher.mock.calls.some(([url]) => url.includes("experiment%2FX/performance"))).toBe(true);
    expect(fetcher.mock.calls.every(([url]) => url.includes("/paper-trading"))).toBe(true);
    expect(readCreateDraft("live").open).toBe(true);
  });
});
