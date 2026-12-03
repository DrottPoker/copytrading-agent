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
