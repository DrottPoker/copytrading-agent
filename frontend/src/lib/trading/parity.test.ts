import { describe, expect, it } from "vitest";

import { liveAccount, outOfSyncParity, paperSummary, tradingAccounts } from "@/test/tradingFixtures";

import { buildAccountView } from "./accounts";
import { buildParityNotice, parityAcknowledgement } from "./parity";

describe("paper and live parity", () => {
  it("shows no warning while live is in sync with paper", () => {
    expect(buildParityNotice(tradingAccounts().copyParity)).toBeNull();
  });

  it("warns that live should not be used yet and names each difference", () => {
    const notice = buildParityNotice(outOfSyncParity());

    expect(notice?.tone).toBe("negative");
    expect(notice?.title).toBe("Live trading is not in sync with paper trading");
    expect(notice?.detail).toContain("1 way: Live reserves a market while an order is unresolved.");
    expect(notice?.detail).toContain("do not use live trading yet");
  });

  it("never presents unknown parity as in sync", () => {
    const notice = buildParityNotice(outOfSyncParity({ gaps: [] }));

    expect(notice?.detail).toContain("has not reported how live differs from paper");
  });

  it("puts the warning first on every live account", () => {
    const account = liveAccount();
    const view = buildAccountView(
      paperSummary(),
      tradingAccounts({ accounts: [account], copyParity: outOfSyncParity(), liveTradingEnabled: false }),
      { accountType: "live", key: account.key, label: account.label, live: account },
    );

    expect(view.notices.map((notice) => notice.title)).toEqual([
      "Live trading is not in sync with paper trading",
      "Live trading is turned off on the server",
    ]);
  });

  it("accepts exactly the differences the start dialog showed", () => {
    expect(parityAcknowledgement(outOfSyncParity())).toEqual(["live_order_reservations"]);
    expect(parityAcknowledgement(tradingAccounts().copyParity)).toEqual([]);
  });
});
