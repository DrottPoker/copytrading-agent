import { beforeEach, describe, expect, it, vi } from "vitest";

import TradingPage from "@/app/trading/page";
import { getPaperTradingSummary, getTradingAccounts } from "@/lib/api";
import { liveAccount, paperAccount, paperSummary, tradingAccounts } from "@/test/tradingFixtures";

import ResearchPage from "./page";

vi.mock("next/navigation", () => ({
  redirect: (href: string) => { throw new Error(href); },
}));
vi.mock("next/headers", () => ({
  cookies: async () => ({ get: () => ({ value: "remembered" }) }),
}));
vi.mock("@/lib/api", () => ({
  getPaperTradingSummary: vi.fn(),
  getTradingAccounts: vi.fn(),
  emptyTradingAccounts: () => ({ accounts: [] }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getPaperTradingSummary).mockResolvedValue(paperSummary({ accounts: [paperAccount({ key: "a+b" })] }));
  vi.mocked(getTradingAccounts).mockResolvedValue(tradingAccounts({ accounts: [liveAccount()] }));
});

describe("workspace routes", () => {
  it("loads paper accounts without requesting live accounts", async () => {
    const page = await ResearchPage({ searchParams: Promise.resolve({ account: "a+b", create: "paper" }) });
    expect(page.props).toMatchObject({ accountType: "paper", initialCreate: true, initialAccountKey: "a+b" });
    expect(getPaperTradingSummary).toHaveBeenCalledWith({
      account: "a+b", view: "research", includeMarketPrices: false, recentFillLimit: 250,
    });
    expect(getTradingAccounts).not.toHaveBeenCalled();
  });

  it("requests only the remembered account's details when the URL has no account", async () => {
    const page = await ResearchPage({});
    expect(getPaperTradingSummary).toHaveBeenCalledWith(expect.objectContaining({
      account: "remembered", view: "research",
    }));
    expect(page.props.initialAccountKey).toBeNull();
  });

  it("redirects old paper bookmarks before a live form can open", async () => {
    await expect(TradingPage({ searchParams: Promise.resolve({ create: "paper" }) })).rejects.toThrow("/research?create=paper");
    expect(getTradingAccounts).not.toHaveBeenCalled();
    await expect(TradingPage({ searchParams: Promise.resolve({ account: "a+b" }) })).rejects.toThrow("/research?account=a%2Bb");
  });

  it("leaves a live bookmark in Trading", async () => {
    const page = await TradingPage({ searchParams: Promise.resolve({ account: "live-test" }) });
    expect(page.props).toMatchObject({ accountType: "live", initialCreate: false, initialAccountKey: "live-test" });
  });
});
