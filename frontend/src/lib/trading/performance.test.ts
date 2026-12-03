import { describe, expect, it } from "vitest";

import { paperPerformance } from "@/test/tradingFixtures";

import {
  buildClosedPnlSeries,
  buildEquitySeries,
  buildExposureSeries,
  calculatePaperPerformance,
  closedPnlAt,
  formatNetExposure,
  marketNetExposure,
  netExposureView,
  summarizeTrades,
  tradeSummaryFromStats,
  type PerformancePoint,
} from "./performance";
import type { MarketRow } from "./types";

function marketRow(coin: string, longNotionalUsd: number, shortNotionalUsd: number): MarketRow {
  return {
    coin,
    longCount: longNotionalUsd > 0 ? 1 : 0,
    longNotionalUsd,
    marginUsd: 0,
    notionalUsd: longNotionalUsd + shortNotionalUsd,
    positionCount: (longNotionalUsd > 0 ? 1 : 0) + (shortNotionalUsd > 0 ? 1 : 0),
    shortCount: shortNotionalUsd > 0 ? 1 : 0,
    shortNotionalUsd,
    unrealizedPnlUsd: 0,
  };
}

describe("trade summary", () => {
  it("matches the server statistics for the same trades", () => {
    const fromValues = summarizeTrades([10, -4, 6, 15, -6]);
    const fromServer = tradeSummaryFromStats({
      bestTradeUsd: "15",
      currentStreakCount: 1,
      currentStreakKind: "loss",
      grossLossUsd: "10",
      grossProfitUsd: "31",
      longestLossStreak: 1,
      longestWinStreak: 2,
      lossCount: 2,
      netPnlUsd: "21",
      tradeCount: 5,
      winCount: 3,
      worstTradeUsd: "-6",
    });

    expect(fromServer).toEqual(fromValues);
  });
});

describe("equity series", () => {
  it("tracks PnL from the starting balance and drawdown from the running peak", () => {
    const series = buildEquitySeries(paperPerformance(), null);

    expect(series.map((point) => point.pnlUsd)).toEqual([0, 50, 0, 80]);
    expect(series.map((point) => point.drawdownUsd)).toEqual([0, 0, 50, 0]);
    expect(series[2].drawdownPct).toBeCloseTo(50 / 1050, 10);
  });

  it("appends the live mark only when it is newer than the last snapshot", () => {
    const newer = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:16:00Z", equityUsd: 1040 });
    const older = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:14:00Z", equityUsd: 1040 });

    expect(newer).toHaveLength(5);
    expect(newer[4]).toMatchObject({ drawdownUsd: 40, isLive: true, pnlUsd: 40 });
    expect(older).toHaveLength(4);
  });

  it("carries the recorded exposure and leaves the live mark without it", () => {
    const series = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });

    expect(series[0]).toMatchObject({ btcPrice: null, longUsd: null, netExposurePct: null, shortUsd: null });
    expect(series[1]).toMatchObject({ btcPrice: 100000, longUsd: 800, shortUsd: 100 });
    expect(series[1].netExposurePct).toBeCloseTo(700 / 1050, 10);
    expect(series[3].netExposurePct).toBeCloseTo(0.25, 10);
    expect(series[4]).toMatchObject({ btcPrice: null, isLive: true, longUsd: null, netExposurePct: null });
  });
});

describe("exposure series", () => {
  it("keeps the samples that recorded exposure, with BTC's change since the first of them", () => {
    const series = buildExposureSeries(
      buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 }),
    );

    expect(series.map((point) => point.at)).toEqual([
      "2026-01-01T00:05:00Z",
      "2026-01-01T00:10:00Z",
      "2026-01-01T00:15:00Z",
    ]);
    expect(series.map((point) => point.netUsd)).toEqual([700, 800, 270]);
    expect(series.map((point) => point.btcChangePct)).toEqual([0, expect.closeTo(-0.02, 10), expect.closeTo(0.03, 10)]);
  });

  it("measures BTC's change from the first sample in the range that has a price", () => {
    const performance = paperPerformance();
    performance.equityPoints[1] = { ...performance.equityPoints[1], btcPrice: null };

    const series = buildExposureSeries(buildEquitySeries(performance, null));

    expect(series[0]).toMatchObject({ btcChangePct: null, btcPrice: null });
    expect(series[1].btcChangePct).toBe(0);
    expect(series[2].btcChangePct).toBeCloseTo(103000 / 98000 - 1, 10);
  });
});

describe("net exposure", () => {
  it("reads the lean from long minus short against equity", () => {
    expect(formatNetExposure(netExposureView(800, 100, 1000))).toBe("Long 70.0%");
    expect(formatNetExposure(netExposureView(100, 350, 1000))).toBe("Short 25.0%");
    expect(formatNetExposure(netExposureView(200, 200, 1000))).toBe("Flat");
    expect(formatNetExposure(netExposureView(0, 0, 1000))).toBe("Flat");
    expect(formatNetExposure(netExposureView(800, 100, 0))).toBe("Long $700.00");
  });

  it("sums the long and short notional of every market", () => {
    const view = marketNetExposure([marketRow("BTC", 500, 0), marketRow("ETH", 0, 200), marketRow("SOL", 50, 50)], 1000);

    expect(view).toMatchObject({ lean: "long", longUsd: 550, shortUsd: 250, usd: 300 });
    expect(view.pct).toBeCloseTo(0.3, 10);
  });
});

describe("paper performance analytics", () => {
  it("uses the server statistics and the snapshot drawdown", () => {
    const analytics = calculatePaperPerformance(paperPerformance(), { currentEquityUsd: 1070, totalPnlUsd: 70 });

    expect(analytics.drawdownBasis).toBe("equity");
    expect(analytics.tradeCount).toBe(5);
    expect(analytics.winRate).toBeCloseTo(0.6);
    expect(analytics.profitFactor).toBeCloseTo(3);
    expect(analytics.expectancyUsd).toBeCloseTo(4);
    expect(analytics.maxDrawdownUsd).toBe(50);
    expect(analytics.maxDrawdownPct).toBeCloseTo(0.047619);
    expect(analytics.currentDrawdownUsd).toBe(10);
    expect(analytics.currentDrawdownPct).toBeCloseTo(10 / 1080, 10);
    expect(analytics.recoveryFactor).toBeCloseTo(70 / 50);
  });

  it("reports the live drawdown as the max when it is deeper than every snapshot", () => {
    const analytics = calculatePaperPerformance(paperPerformance(), { currentEquityUsd: 972, totalPnlUsd: -28 });

    expect(analytics.currentDrawdownUsd).toBe(108);
    expect(analytics.maxDrawdownUsd).toBe(108);
    expect(analytics.maxDrawdownPct).toBeCloseTo(0.1, 10);
  });

  it("keeps a profit factor without losses unbounded", () => {
    const performance = paperPerformance();
    const analytics = calculatePaperPerformance(
      { ...performance, tradeStats: { ...performance.tradeStats, grossLossUsd: "0", lossCount: 0 } },
      { currentEquityUsd: 1080, totalPnlUsd: 80 },
    );

    expect(analytics.profitFactor).toBe(Infinity);
    expect(analytics.payoffRatio).toBeNull();
  });
});

describe("buildClosedPnlSeries", () => {
  const HOUR = 60 * 60 * 1000;
  const START = Date.UTC(2026, 0, 1);

  function timeline(tradeValues: number[]): PerformancePoint[] {
    let cumulative = 0;
    return tradeValues.map((tradeValue, index) => {
      cumulative += tradeValue;
      const timestamp = START + (index + 1) * HOUR;
      return {
        closedAt: new Date(timestamp).toISOString(),
        coin: "BTC",
        id: `trade-${index}`,
        timestamp,
        tradeValue,
        value: cumulative,
      };
    });
  }

  it("starts at zero and steps at each close when every trade is listed", () => {
    const series = buildClosedPnlSeries(timeline([10, -4, 6]), { closedNetUsd: 12, tradeCount: 3 });

    expect(series.knownFrom).toBeNull();
    expect(closedPnlAt(series, START)).toBe(0);
    expect(closedPnlAt(series, START + HOUR)).toBe(10);
    expect(closedPnlAt(series, START + 2.5 * HOUR)).toBe(6);
    expect(closedPnlAt(series, START + 9 * HOUR)).toBe(12);
  });

  it("lifts a shortened list by the trades it leaves out and is unknown before them", () => {
    // Five trades net 30; the three listed net 12, so the two before them net 18.
    const series = buildClosedPnlSeries(timeline([10, -4, 6]), { closedNetUsd: 30, tradeCount: 5 });

    expect(series.knownFrom).toBe(START + HOUR);
    expect(closedPnlAt(series, START + HOUR - 1)).toBeNull();
    expect(closedPnlAt(series, START + HOUR)).toBe(28);
    expect(closedPnlAt(series, START + 3 * HOUR)).toBe(30);
  });

  it("is zero for an account without closed trades and unknown when none is listed", () => {
    expect(closedPnlAt(buildClosedPnlSeries([], { closedNetUsd: 0, tradeCount: 0 }), START)).toBe(0);
    expect(closedPnlAt(buildClosedPnlSeries([], { closedNetUsd: 8, tradeCount: 2 }), START)).toBeNull();
  });
});
