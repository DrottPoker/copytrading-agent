import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { buildClosedPnlSeries, buildEquitySeries, type PerformancePoint } from "@/lib/trading/performance";
import { paperPerformance } from "@/test/tradingFixtures";

import { PerformanceChart } from "./PerformanceChart";

function points(values: number[]): PerformancePoint[] {
  let cumulative = 0;
  return values.map((tradeValue, index) => {
    cumulative += tradeValue;
    return {
      closedAt: `2026-01-0${index + 1}T00:00:00Z`,
      coin: index % 2 === 0 ? "BTC" : "ETH",
      id: `trade-${index}`,
      timestamp: Date.UTC(2026, 0, index + 1),
      tradeValue,
      value: cumulative,
    };
  });
}

/** Closed trades at the given times, each with its net PnL. */
function closes(entries: Array<[string, number]>): PerformancePoint[] {
  let cumulative = 0;
  return entries.map(([closedAt, tradeValue], index) => {
    cumulative += tradeValue;
    return { closedAt, coin: "BTC", id: `close-${index}`, timestamp: Date.parse(closedAt), tradeValue, value: cumulative };
  });
}

describe("PerformanceChart", () => {
  it("switches between cumulative and per trade views and supports keyboard inspection", () => {
    render(<PerformanceChart equity={null} trades={points([10, -4, 6])} />);

    expect(screen.getByText("Cumulative net PnL of closed trades")).toBeInTheDocument();
    expect(screen.getByText("+$12.00")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Per trade" }));
    expect(screen.getByText("Net PnL of the trade")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "25" }));
    expect(screen.getByRole("button", { name: "25" })).toHaveAttribute("aria-pressed", "true");

    const chart = screen.getByRole("img", { name: /Chart of 3 closed trades/ });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByText(/ETH, closed Jan 2, 00:00/)).toBeInTheDocument();
    expect(screen.getByText("−$4.00")).toBeInTheDocument();
  });

  it("shows marked-to-market PnL and drawdown when equity is available", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    render(<PerformanceChart equity={equity} trades={points([10])} />);

    expect(screen.getByText("Equity PnL, marked to market")).toBeInTheDocument();
    expect(screen.getByText("+$40.00")).toBeInTheDocument();
    expect(screen.getByText(/live mark/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cumulative" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Drawdown" }));
    expect(screen.getByText("Drawdown from the equity peak")).toBeInTheDocument();
    expect(screen.getByText("−$40.00")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "7D" }));
    expect(screen.getByRole("img", { name: /Chart of 5 equity samples/ })).toBeInTheDocument();
  });

  it("splits equity PnL into closed trades and open positions and draws the legend", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    const trades = closes([
      ["2026-01-01T00:07:00Z", 10],
      ["2026-01-01T00:12:00Z", 15],
    ]);
    render(
      <PerformanceChart
        closedPnl={buildClosedPnlSeries(trades, { closedNetUsd: 25, tradeCount: 2 })}
        equity={equity}
        markers={[{ id: "a1b2", label: "Copy policy a1b2, engine 2026-12-03", timestamp: Date.parse("2026-01-01T00:08:00Z") }]}
        trades={trades}
      />,
    );

    // Live mark: equity PnL 40, of which 25 is closed and 15 still open.
    expect(screen.getByText("+$40.00")).toBeInTheDocument();
    expect(screen.getByText("+$25.00")).toBeInTheDocument();
    expect(screen.getByText("+$15.00")).toBeInTheDocument();

    const legend = within(screen.getByRole("list"));
    expect(legend.getByText("Equity PnL")).toBeInTheDocument();
    expect(legend.getByText("Closed trades")).toBeInTheDocument();
    expect(legend.getByText("Equity peak, shaded while below it")).toBeInTheDocument();
    expect(legend.getByText("Copy policy change")).toBeInTheDocument();

    // The time axis: the date at midnight, the time of day after it.
    expect(screen.getByText("Jan 1")).toBeInTheDocument();
    expect(screen.getByText("00:15")).toBeInTheDocument();

    // Back to 00:10, the first sample under the new policy: 0 equity PnL, 10 closed, 10 lost on open positions.
    const chart = screen.getByRole("img", { name: /Chart of 5 equity samples/ });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByText(/Copy policy a1b2, engine 2026-12-03 from here/)).toBeInTheDocument();
    expect(screen.getByText("+$10.00")).toBeInTheDocument();
    expect(screen.getByText("−$10.00")).toBeInTheDocument();
  });

  it("shows a policy marker while the pointer is near its line, without moving the chart", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    render(
      <PerformanceChart
        closedPnl={null}
        equity={equity}
        markers={[{ id: "a1b2", label: "Copy policy a1b2, engine 2026-12-03", timestamp: Date.parse("2026-01-01T00:08:00Z") }]}
        trades={[]}
      />,
    );
    const chart = screen.getByRole("img", { name: /Chart of 5 equity samples/ });
    const width = Number(chart.getAttribute("viewBox")?.split(" ")[2]);
    chart.getBoundingClientRect = () => ({ left: 0, width }) as DOMRect;

    const marker = within(chart).getByText(/Copy policy a1b2/, { selector: "title" }).parentElement?.querySelector("line");
    const center = Number(marker?.getAttribute("x1"));
    expect(center).toBeGreaterThan(13);
    expect(center).toBeLessThan(width - 13);

    // Sample the nearest whole pixels inside and outside both edges of the hover area.
    const left = Math.ceil(center - 12);
    const right = Math.floor(center + 12);
    for (const x of [left - 1, left, Math.round(center), right, right + 1, left]) {
      fireEvent.pointerMove(chart, { clientX: x });
      const policy = screen.queryByText(/Copy policy a1b2, engine 2026-12-03, from /);
      if (x >= left && x <= right) {
        expect(policy).toBeInTheDocument();
        expect(policy?.closest("[aria-hidden]")).toBeInTheDocument();
      } else {
        expect(policy).toBeNull();
      }
    }

    fireEvent.pointerLeave(chart);
    expect(screen.queryByText(/Copy policy a1b2, engine 2026-12-03, from /)).toBeNull();
  });

  it("leaves the split out where the closed trade level is not known", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    const trades = closes([["2026-01-01T00:12:00Z", 15]]);
    render(
      <PerformanceChart
        closedPnl={buildClosedPnlSeries(trades, { closedNetUsd: 25, tradeCount: 2 })}
        equity={equity}
        trades={trades}
      />,
    );

    expect(screen.getByText("open positions")).toBeInTheDocument();
    expect(screen.getByText("+$25.00")).toBeInTheDocument();

    // 00:10 is before the oldest listed close, so the level there is unknown.
    const chart = screen.getByRole("img", { name: /Chart of 5 equity samples/ });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.queryByText("open positions")).not.toBeInTheDocument();
  });

  it("shows a box with the values at the pointer and removes it when the pointer leaves", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    render(
      <PerformanceChart closedPnl={buildClosedPnlSeries([], { closedNetUsd: 0, tradeCount: 0 })} equity={equity} trades={[]} />,
    );
    const chart = screen.getByRole("img", { name: /Chart of 5 equity samples/ });

    expect(screen.queryByText("Open positions")).not.toBeInTheDocument();
    fireEvent.pointerMove(chart, { clientX: 0 });
    expect(screen.getByText("Open positions")).toBeInTheDocument();
    fireEvent.pointerLeave(chart);
    expect(screen.queryByText("Open positions")).not.toBeInTheDocument();
  });

  it("shows net exposure beside BTC's change and inspects both with the keyboard", () => {
    const equity = buildEquitySeries(paperPerformance(), { at: "2026-01-01T00:20:00Z", equityUsd: 1040 });
    render(<PerformanceChart equity={equity} trades={points([10])} />);

    fireEvent.click(screen.getByRole("button", { name: "Exposure" }));
    expect(screen.getByText("Net exposure, long minus short over equity")).toBeInTheDocument();
    expect(screen.getByText("Long 25.0%")).toBeInTheDocument();
    expect(screen.getByText(/long \$540\.00, short \$270\.00, BTC \$103,000, \+3\.0% in the range/)).toBeInTheDocument();

    const chart = screen.getByRole("img", { name: /Chart of 3 exposure samples/ });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(screen.getByText("Long 80.0%")).toBeInTheDocument();
    expect(screen.getByText(/BTC \$98,000, −2\.0% in the range/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "30D" }));
    expect(screen.getByText("Net exposure, long minus short over equity, last 30D")).toBeInTheDocument();
  });

  it("explains the exposure view before a snapshot records exposure", () => {
    const performance = paperPerformance({
      equityPoints: [
        { btcPrice: null, equityUsd: "1000", longNotionalUsd: null, recordedAt: "2026-01-01T00:00:00Z", shortNotionalUsd: null },
      ],
    });
    render(<PerformanceChart equity={buildEquitySeries(performance, null)} trades={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "Exposure" }));
    expect(
      screen.getByText("The exposure curve appears after the first equity snapshot that records long and short exposure."),
    ).toBeInTheDocument();
  });

  it("shows explicit empty states before the first trade and the first snapshot", () => {
    const { rerender } = render(<PerformanceChart equity={null} trades={[]} />);
    expect(screen.getByText("The curve appears after the account closes its first trade.")).toBeInTheDocument();

    rerender(<PerformanceChart equity={[]} trades={[]} />);
    expect(screen.getByText("The equity curve appears after the first equity snapshot of the account.")).toBeInTheDocument();
  });
});
