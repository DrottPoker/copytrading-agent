import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { WalletScore, WalletScoreDetail } from "@/types/wallet";

import { ScoreDetailsDialog } from "./ScoreDetailsDialog";

const ADDRESS = "0x1111111111111111111111111111111111111111";

function walletScore(): WalletScore {
  return {
    consistencyScore: "70",
    copyabilityScore: "80",
    copyablePnlUsd: "2000",
    currentDrawdownPct: "0",
    currentDrawdownStatus: "ok",
    id: "score-1",
    maxDrawdownPct: "0.03",
    openPositionStressPct: "0",
    penaltyScore: "0",
    pnlScore: "60",
    profitFactor: null,
    realizedDrawdownPct: "0",
    recencyScore: "100",
    riskScore: "90",
    score: "36.00",
    tradeCount: 50,
    updatedAt: "2026-12-03T12:00:00Z",
    walletAddress: ADDRESS,
    winRate: "0.6",
  };
}

function scoreDetail(overrides: Partial<WalletScoreDetail> = {}): WalletScoreDetail {
  return {
    componentDetails: [
      {
        detail: "Copyability scores whether the wallet's trades are practical to follow at our copy size.",
        items: [
          {
            contribution: null,
            detail: "Gross realized PnL against the cost of copying the same trades.",
            effect: "cap",
            key: "cost_coverage",
            label: "Edge over copy cost",
            score: null,
            value: "1.2000",
            valueKind: "multiple",
            weight: null,
          },
        ],
        key: "copyability",
        label: "Copyability",
        score: "80",
        weight: "0.15",
        weightedScore: "12",
      },
    ],
    currentAccountValueUsd: "1000",
    currentDrawdownPct: "0",
    currentDrawdownStatus: "ok",
    currentMarginUsagePct: "0.1",
    currentNotionalExposurePct: "1",
    currentUnrealizedPnlUsd: "0",
    fillCount: 180,
    finalScoreBeforeCap: "74.00",
    grossProfitUsd: "2000",
    grossScore: "74.00",
    ignoredFillCount: 0,
    liquidationCount: 0,
    liquidationEventCount: 0,
    liquidationFillCount: 0,
    liveRiskScoreCap: null,
    minTrades: 20,
    netPnlUsd: "2000",
    openPositionStressPct: "0",
    openTradeCount: 1,
    penaltyItems: [],
    penaltyScore: "0",
    realizedDrawdownPct: "0",
    recencyScore: "100",
    sampleCap: null,
    tradeCount: 50,
    walletAddress: ADDRESS,
    windowDays: 60,
    ...overrides,
  };
}

function openDialog(detail: WalletScoreDetail) {
  render(<ScoreDetailsDialog score={walletScore()} scoreDetail={detail} />);
  fireEvent.click(screen.getByRole("button", { name: "Show every input" }));
  const cell = screen.getByText("Copy cap").closest("div");
  if (!cell) {
    throw new Error("Copy cap summary is missing");
  }
  return cell;
}

describe("ScoreDetailsDialog", () => {
  it("shows the lower copy cap with what triggers it", () => {
    const copyCap = openDialog(
      scoreDetail({ costCoverageRatio: "1.2000", costCoverageScoreCap: "36.00", smallCopyScoreCap: "40.00" }),
    );

    expect(within(copyCap).getByText("36.0")).toBeInTheDocument();
    expect(within(copyCap).getByText("Realized edge too thin for copy costs")).toBeInTheDocument();
  });

  it("names the small-trade cap when it is the lower one", () => {
    const copyCap = openDialog(scoreDetail({ costCoverageScoreCap: "36.00", smallCopyScoreCap: "22.50" }));

    expect(within(copyCap).getByText("22.5")).toBeInTheDocument();
    expect(within(copyCap).getByText("Most trades fall below our minimum order")).toBeInTheDocument();
  });

  it("shows no copy cap while neither applies, and the edge as a multiple", () => {
    const copyCap = openDialog(scoreDetail());

    expect(within(copyCap).getByText("None")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "1.2×" })).toBeInTheDocument();
  });
});
