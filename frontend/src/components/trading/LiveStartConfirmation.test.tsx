import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { outOfSyncParity, tradingAccounts } from "@/test/tradingFixtures";

import { LiveStartConfirmation } from "./LiveStartConfirmation";

describe("LiveStartConfirmation", () => {
  it("lists every difference from paper that starting accepts", () => {
    render(<LiveStartConfirmation parity={outOfSyncParity()} />);

    expect(screen.getByText(/Live trading is not in sync with paper trading/)).toBeInTheDocument();
    expect(screen.getByText("Paper lets several sources share a coin.")).toBeInTheDocument();
    expect(screen.getByText(/Live reserves each coin for one source/)).toBeInTheDocument();
    expect(screen.getByText("Starting accepts every difference listed.")).toBeInTheDocument();
  });

  it("only explains the start while live is in sync", () => {
    render(<LiveStartConfirmation parity={tradingAccounts().copyParity} />);

    expect(screen.getByText(/starts sending real orders/)).toBeInTheDocument();
    expect(screen.queryByText(/not in sync/)).not.toBeInTheDocument();
  });
});
