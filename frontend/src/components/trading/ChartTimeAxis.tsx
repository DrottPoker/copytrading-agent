import { formatDateTime, formatDay, formatHourMinute } from "@/lib/format";

import { timeTicks } from "./chartLayout";

// Room one tick label needs, and how near an edge a label is anchored to it.
const TICK_SPACING = 96;
const EDGE_MARGIN = 28;

/**
 * Date and time ticks under a chart whose x axis is time, with a faint grid
 * line per tick. Ticks a day or more apart, and ticks at midnight, show the
 * date; the others show the time. A range too short for ticks shows its start.
 */
export function ChartTimeAxis({
  bottom,
  end,
  labelY,
  left,
  right,
  start,
  top,
}: {
  bottom: number;
  end: number;
  labelY: number;
  left: number;
  right: number;
  start: number;
  top: number;
}) {
  const ticks = timeTicks(start, end, Math.max(2, Math.floor((right - left) / TICK_SPACING)));
  if (ticks.length === 0) {
    return (
      <text fill="var(--chart-axis)" fontSize="12" x={left} y={labelY}>
        {formatDateTime(start)}
      </text>
    );
  }
  return (
    <>
      {ticks.map((tick) => {
        const x = left + ((tick.timestamp - start) / (end - start)) * (right - left);
        const date = new Date(tick.timestamp);
        const atMidnight = date.getHours() === 0 && date.getMinutes() === 0;
        return (
          <g key={tick.timestamp}>
            <line stroke="var(--chart-grid)" strokeWidth="1" x1={x} x2={x} y1={top} y2={bottom} />
            <text
              fill="var(--chart-axis)"
              fontSize="12"
              textAnchor={x - left < EDGE_MARGIN ? "start" : right - x < EDGE_MARGIN ? "end" : "middle"}
              x={x}
              y={labelY}
              style={{ fontVariantNumeric: "tabular-nums" }}
            >
              {tick.daily || atMidnight ? formatDay(tick.timestamp) : formatHourMinute(tick.timestamp)}
            </text>
          </g>
        );
      })}
    </>
  );
}
