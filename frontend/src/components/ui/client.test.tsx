import { act, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { Stopwatch, TimeAgo } from "./client";

afterEach(() => vi.useRealTimers());

it("shares one clock per precision and releases it after the last timestamp unmounts", () => {
  vi.useFakeTimers();
  const now = new Date("2026-12-01T10:00:00Z");
  vi.setSystemTime(now);
  const timers = vi.getTimerCount();
  const { unmount } = render(
    <>
      <TimeAgo value={now} />
      <TimeAgo value={now} />
      <Stopwatch since={now} />
      <Stopwatch since={now} />
    </>,
  );
  expect(vi.getTimerCount()).toBe(timers + 2);
  act(() => vi.advanceTimersByTime(15_000));
  expect(screen.getAllByText("15s ago")).toHaveLength(2);
  expect(screen.getAllByText("0:15")).toHaveLength(2);
  unmount();
  expect(vi.getTimerCount()).toBe(timers);
});
