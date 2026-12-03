import { describe, expect, it } from "vitest";

import { timeTicks } from "./chartLayout";

const iso = (ticks: Array<{ timestamp: number }>) => ticks.map((tick) => new Date(tick.timestamp).toISOString());

describe("timeTicks", () => {
  it("puts ticks on the hour when the range is shorter than a day", () => {
    const ticks = timeTicks(Date.UTC(2026, 0, 1, 0, 20), Date.UTC(2026, 0, 1, 6, 10), 6);

    expect(iso(ticks)).toEqual([
      "2026-01-01T01:00:00.000Z",
      "2026-01-01T02:00:00.000Z",
      "2026-01-01T03:00:00.000Z",
      "2026-01-01T04:00:00.000Z",
      "2026-01-01T05:00:00.000Z",
      "2026-01-01T06:00:00.000Z",
    ]);
    expect(ticks.every((tick) => !tick.daily)).toBe(true);
  });

  it("puts ticks on midnight, a whole number of days apart, over a longer range", () => {
    const ticks = timeTicks(Date.UTC(2026, 0, 1, 11, 33), Date.UTC(2026, 0, 14, 12, 0), 5);

    expect(iso(ticks)).toEqual([
      "2026-01-04T00:00:00.000Z",
      "2026-01-07T00:00:00.000Z",
      "2026-01-10T00:00:00.000Z",
      "2026-01-13T00:00:00.000Z",
    ]);
    expect(ticks.every((tick) => tick.daily)).toBe(true);
  });

  it("never returns more ticks than asked for", () => {
    const start = Date.UTC(2026, 0, 1);
    for (const hours of [1, 4, 5, 24, 30, 96, 200, 2000, 200000]) {
      expect(timeTicks(start, start + hours * 60 * 60 * 1000, 4).length).toBeLessThanOrEqual(4);
    }
  });

  it("returns nothing for a range without a span", () => {
    expect(timeTicks(1000, 1000, 5)).toEqual([]);
    expect(timeTicks(2000, 1000, 5)).toEqual([]);
  });
});
