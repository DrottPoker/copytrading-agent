import { useCallback, useState } from "react";

/** Round tick values over the range, at most `count + 1` of them; callers pass a range that includes zero. */
export function niceTicks(min: number, max: number, count = 4) {
  const span = max - min || 1;
  const rough = span / count;
  const magnitude = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((factor) => factor * magnitude).find((value) => value >= rough) ?? rough;
  const ticks: number[] = [];
  for (let value = Math.ceil(min / step) * step; value <= max + step / 1000; value += step) {
    ticks.push(Number(value.toFixed(10)));
  }
  return ticks.length > 0 ? ticks : [0];
}

/** The fewest decimals, at most two, that print every tick of a ratio scale exactly as a percent. */
export function percentTickDecimals(ticks: number[]) {
  for (let decimals = 0; decimals < 2; decimals += 1) {
    if (ticks.every((tick) => Math.abs(tick * 100 - Number((tick * 100).toFixed(decimals))) < 1e-9)) {
      return decimals;
    }
  }
  return 2;
}

const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;
const TIME_TICK_STEPS = [
  15 * MINUTE_MS,
  30 * MINUTE_MS,
  HOUR_MS,
  2 * HOUR_MS,
  3 * HOUR_MS,
  6 * HOUR_MS,
  12 * HOUR_MS,
  DAY_MS,
  2 * DAY_MS,
  3 * DAY_MS,
  5 * DAY_MS,
  7 * DAY_MS,
  14 * DAY_MS,
  30 * DAY_MS,
];

export type TimeTick = { daily: boolean; timestamp: number };

/**
 * Round times between `start` and `end`, at most `maxCount` of them, counted
 * from local midnight so a tick falls on the hour or the day. `daily` ticks are
 * a day or more apart and are labelled with the date instead of the time.
 */
export function timeTicks(start: number, end: number, maxCount: number): TimeTick[] {
  const span = end - start;
  if (span <= 0 || maxCount < 1) {
    return [];
  }
  const month = TIME_TICK_STEPS[TIME_TICK_STEPS.length - 1];
  // A step fits when the range holds fewer than `maxCount` of it; past the list, whole months.
  const step =
    TIME_TICK_STEPS.find((value) => span / value < maxCount) ?? (Math.floor(span / (maxCount * month)) + 1) * month;
  const daily = step >= DAY_MS;
  const midnight = new Date(start);
  midnight.setHours(0, 0, 0, 0);
  const ticks: TimeTick[] = [];
  if (daily) {
    // Whole local days, so a daylight saving change does not shift the ticks off midnight.
    const days = step / DAY_MS;
    for (const day = new Date(midnight); day.getTime() <= end; day.setDate(day.getDate() + days)) {
      if (day.getTime() >= start) {
        ticks.push({ daily, timestamp: day.getTime() });
      }
    }
    return ticks;
  }
  const first = midnight.getTime() + Math.ceil((start - midnight.getTime()) / step) * step;
  for (let timestamp = first; timestamp <= end; timestamp += step) {
    ticks.push({ daily, timestamp });
  }
  return ticks;
}

/** Index of the sample whose x position is nearest to `x`. */
export function nearestIndex(count: number, xFor: (index: number) => number, x: number) {
  let nearest = 0;
  for (let index = 1; index < count; index += 1) {
    if (Math.abs(xFor(index) - x) < Math.abs(xFor(nearest) - x)) {
      nearest = index;
    }
  }
  return nearest;
}

/**
 * Width of the element the returned callback ref is attached to, kept current as
 * it resizes. A callback ref also measures an element that mounts after the first
 * render, such as a chart that replaces its empty state.
 */
export function useElementWidth(fallback = 800) {
  const [width, setWidth] = useState(fallback);
  const ref = useCallback((element: HTMLElement | null) => {
    if (!element) {
      return;
    }
    const update = () => {
      const next = Math.floor(element.getBoundingClientRect().width);
      if (next > 0) {
        setWidth(next);
      }
    };
    update();
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}
