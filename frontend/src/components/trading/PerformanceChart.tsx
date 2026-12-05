"use client";

import { useEffect, useId, useMemo, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode } from "react";

import { Segmented } from "@/components/ui/client";
import { Pnl } from "@/components/ui/primitives";
import { cx } from "@/lib/cx";
import { formatDateTime, formatInteger, formatPercent, formatSignedUsd, formatUsd } from "@/lib/format";
import {
  buildExposureSeries,
  closedPnlAt,
  type ClosedPnlSeries,
  type EquityPoint,
  type PerformancePoint,
} from "@/lib/trading/performance";
import type { ChartMarker } from "@/lib/trading/policy";

import { nearestIndex, niceTicks, useElementWidth } from "./chartLayout";
import { ChartTimeAxis } from "./ChartTimeAxis";
import { ExposureChart } from "./ExposureChart";

type ChartMode = "pnl" | "drawdown" | "exposure" | "cumulative" | "trade";
type TimeRange = "1d" | "7d" | "30d" | "all";
type TradeRange = 25 | 50 | 100 | "all";

const HEIGHT = 300;
const PADDING = { bottom: 28, left: 66, right: 12, top: 12 };
const DAY_MS = 24 * 60 * 60 * 1000;
const TIME_RANGE_MS: Record<TimeRange, number> = { "1d": DAY_MS, "7d": 7 * DAY_MS, "30d": 30 * DAY_MS, all: Infinity };
const OPEN_POSITIONS_HINT =
  "Equity PnL minus the closed trades: the unrealized PnL of the open positions with their fees, funding and partial closes.";

type Sample = {
  /** Net PnL of the closed trades at the sample; null where it is not known or does not apply. */
  closed: number | null;
  detail: string;
  /** Distance below the equity peak; zero outside the equity views. */
  drawdownPct: number;
  drawdownUsd: number;
  id: string;
  label: string;
  timestamp: number;
  value: number;
};

type TooltipRow = { label: string; value: ReactNode };

/**
 * Account performance, inspectable with pointer and arrow keys. With an equity
 * series it shows marked-to-market PnL over the closed trade level and under
 * the equity peak, drawdown, and net exposure over time; closed trades are
 * always available as a per trade view.
 */
export function PerformanceChart({
  closedPnl = null,
  equity,
  markers = [],
  trades,
}: {
  /** The closed trade level drawn behind the equity curve. */
  closedPnl?: ClosedPnlSeries | null;
  equity: EquityPoint[] | null;
  /** Moments marked on the time axis, such as a copy policy change. */
  markers?: ChartMarker[];
  trades: PerformancePoint[];
}) {
  const hasEquity = equity !== null;
  const [mode, setMode] = useState<ChartMode>(hasEquity ? "pnl" : "cumulative");
  const [timeRange, setTimeRange] = useState<TimeRange>("all");
  const [tradeRange, setTradeRange] = useState<TradeRange>("all");
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  // Pointer position in chart units; null while the keyboard inspects the chart.
  const [pointerX, setPointerX] = useState<number | null>(null);
  const [containerRef, width] = useElementWidth();
  const chartId = useId().replaceAll(":", "");
  const resolvedMode: ChartMode = hasEquity
    ? mode === "cumulative"
      ? "pnl"
      : mode
    : mode === "pnl" || mode === "drawdown" || mode === "exposure"
      ? "cumulative"
      : mode;
  const timeBased = resolvedMode === "pnl" || resolvedMode === "drawdown" || resolvedMode === "exposure";

  const visibleEquity = useMemo(() => {
    const points = equity ?? [];
    const end = points.length > 0 ? points[points.length - 1].timestamp : 0;
    return points.filter((point) => point.timestamp >= end - TIME_RANGE_MS[timeRange]);
  }, [equity, timeRange]);
  const exposure = useMemo(
    () => (resolvedMode === "exposure" ? buildExposureSeries(visibleEquity) : []),
    [resolvedMode, visibleEquity],
  );

  const samples = useMemo<Sample[]>(() => {
    if (resolvedMode === "exposure") {
      return [];
    }
    if (timeBased) {
      return visibleEquity.map((point) => ({
        closed: resolvedMode === "pnl" && closedPnl ? closedPnlAt(closedPnl, point.timestamp) : null,
        detail:
          resolvedMode === "pnl"
            ? `equity ${formatUsd(point.equityUsd)}${point.isLive ? ", live mark" : ""}`
            : `${formatPercent(-point.drawdownPct, { decimals: 2 })} from the peak`,
        drawdownPct: point.drawdownPct,
        drawdownUsd: point.drawdownUsd,
        id: point.at,
        label: formatDateTime(point.at),
        timestamp: point.timestamp,
        value: resolvedMode === "pnl" ? point.pnlUsd : -point.drawdownUsd,
      }));
    }
    const visible = tradeRange === "all" ? trades : trades.slice(-tradeRange);
    // The cumulative curve of a shorter range starts from the value before the range.
    const offset = visible.length === trades.length ? 0 : trades[trades.length - visible.length - 1].value;
    return visible.map((point) => ({
      closed: null,
      detail: `trade ${formatSignedUsd(point.tradeValue)}`,
      drawdownPct: 0,
      drawdownUsd: 0,
      id: point.id,
      label: `${point.coin}, closed ${formatDateTime(point.closedAt)}`,
      timestamp: point.timestamp,
      value: resolvedMode === "cumulative" ? point.value - offset : point.tradeValue,
    }));
  }, [closedPnl, resolvedMode, timeBased, tradeRange, trades, visibleEquity]);

  useEffect(() => {
    setActiveIndex(null);
  }, [samples]);

  const modeOptions: Array<{ label: string; value: ChartMode }> = hasEquity
    ? [
        { label: "PnL", value: "pnl" },
        { label: "Drawdown", value: "drawdown" },
        { label: "Exposure", value: "exposure" },
        { label: "Per trade", value: "trade" },
      ]
    : [
        { label: "Cumulative", value: "cumulative" },
        { label: "Per trade", value: "trade" },
      ];
  const controls = (
    <div className="flex flex-wrap items-center gap-2">
      <Segmented<ChartMode> label="Chart mode" value={resolvedMode} onChange={setMode} options={modeOptions} />
      {timeBased ? (
        <Segmented<TimeRange>
          label="Time range"
          value={timeRange}
          onChange={setTimeRange}
          options={[
            { label: "1D", value: "1d" },
            { label: "7D", value: "7d" },
            { label: "30D", value: "30d" },
            { label: "All", value: "all" },
          ]}
        />
      ) : (
        <Segmented<TradeRange>
          label="Trade range"
          value={tradeRange}
          onChange={setTradeRange}
          options={[
            { label: "25", value: 25 },
            { label: "50", value: 50 },
            { label: "100", value: 100 },
            { label: "All", value: "all" },
          ]}
        />
      )}
    </div>
  );

  const rangeCaption = timeBased
    ? timeRange === "all"
      ? ""
      : `, last ${timeRange.toUpperCase()}`
    : tradeRange === "all"
      ? ""
      : `, last ${tradeRange} trades`;

  if (resolvedMode === "exposure" ? exposure.length === 0 : samples.length === 0) {
    return (
      <div>
        <div className="flex justify-end">{controls}</div>
        <div className="mt-2 flex h-[300px] items-center justify-center rounded-md border border-dashed border-line px-4 text-center text-sm text-fg-3">
          {resolvedMode === "exposure"
            ? "The exposure curve appears after the first equity snapshot that records long and short exposure."
            : timeBased
              ? "The equity curve appears after the first equity snapshot of the account."
              : "The curve appears after the account closes its first trade."}
        </div>
      </div>
    );
  }

  if (resolvedMode === "exposure") {
    return (
      <ExposureChart
        caption={`Net exposure, long minus short over equity${rangeCaption}`}
        controls={controls}
        points={exposure}
      />
    );
  }

  const values = samples.map((sample) => sample.value);
  const firstTime = samples[0].timestamp;
  const lastTime = samples[samples.length - 1].timestamp;
  const timeSpan = lastTime - firstTime;
  const plotLeft = PADDING.left;
  const plotRight = Math.max(width - PADDING.right, plotLeft + 10);
  const plotWidth = plotRight - plotLeft;
  const plotBottom = HEIGHT - PADDING.bottom;
  const plotHeight = plotBottom - PADDING.top;
  const xForTime = (timestamp: number) =>
    timeSpan > 0 ? plotLeft + ((timestamp - firstTime) / timeSpan) * plotWidth : plotLeft + plotWidth / 2;
  const xFor = (index: number) => {
    if (samples.length === 1) {
      return plotLeft + plotWidth / 2;
    }
    return timeBased && timeSpan > 0
      ? xForTime(samples[index].timestamp)
      : plotLeft + (index / (samples.length - 1)) * plotWidth;
  };

  // The closed trade level over the visible time, as horizontal runs joined by a step at each close.
  const closedRuns =
    resolvedMode === "pnl" && closedPnl && timeSpan > 0 ? closedLevelRuns(closedPnl, firstTime, lastTime) : [];
  const scaleValues = [...values, ...closedRuns.map((run) => run.value)];
  const minValue = Math.min(0, ...scaleValues);
  const maxValue = Math.max(0, ...scaleValues);
  const span = maxValue - minValue || 1;
  const yFor = (value: number) => PADDING.top + ((maxValue - value) / span) * plotHeight;
  const zeroY = yFor(0);
  const point = (index: number, value: number) => `${xFor(index).toFixed(1)} ${yFor(value).toFixed(1)}`;
  const line = values.map((value, index) => `${index === 0 ? "M" : "L"}${point(index, value)}`).join(" ");
  const area = `${line} L${xFor(values.length - 1).toFixed(1)} ${zeroY.toFixed(1)} L${xFor(0).toFixed(1)} ${zeroY.toFixed(1)} Z`;
  const peaks = samples.map((sample) => sample.value + sample.drawdownUsd);
  const showPeak = resolvedMode === "pnl" && samples.some((sample) => sample.drawdownUsd > 0);
  const peakLine = peaks.map((peak, index) => `${index === 0 ? "M" : "L"}${point(index, peak)}`).join(" ");
  // Between the peak and the curve: how far and how long equity stayed under water.
  const underwater = `${peakLine} ${[...values]
    .map((value, index) => `L${point(index, value)}`)
    .reverse()
    .join(" ")} Z`;
  const closedLine = closedRuns
    .map((run, index) => {
      const y = yFor(run.value).toFixed(1);
      return `${index === 0 ? "M" : "L"}${xForTime(run.from).toFixed(1)} ${y} L${xForTime(run.to).toFixed(1)} ${y}`;
    })
    .join(" ");
  const visibleMarkers =
    timeBased && timeSpan > 0
      ? markers.filter((marker) => marker.timestamp >= firstTime && marker.timestamp <= lastTime)
      : [];

  const ticks = niceTicks(minValue, maxValue, 5);
  const resolved = activeIndex ?? samples.length - 1;
  const activeSample = samples[resolved];
  const activeValue = values[resolved];
  const activeX = xFor(resolved);
  const previousTime = resolved > 0 ? samples[resolved - 1].timestamp : firstTime - 1;
  // A marker is a thin line between two samples, so the pointer only has to be near it.
  const activeMarker =
    pointerX !== null
      ? nearestMarker(visibleMarkers, xForTime, pointerX)
      : visibleMarkers.findLast(
          (marker) => marker.timestamp > previousTime && marker.timestamp <= activeSample.timestamp,
        );
  const lineBased = resolvedMode !== "trade";
  const activeStroke = !lineBased ? "var(--fg-3)" : activeValue < 0 ? "var(--negative)" : "var(--positive)";
  const barWidth = Math.max(2, Math.min(12, (plotWidth / samples.length) * 0.6));
  const caption =
    resolvedMode === "pnl"
      ? "Equity PnL, marked to market"
      : resolvedMode === "drawdown"
        ? "Drawdown from the equity peak"
        : resolvedMode === "cumulative"
          ? "Cumulative net PnL of closed trades"
          : "Net PnL of the trade";
  const openUsd = activeSample.closed !== null ? activeValue - activeSample.closed : null;

  const tooltipRows: TooltipRow[] =
    resolvedMode === "pnl"
      ? [
          { label: "Equity PnL", value: <Pnl value={activeValue} /> },
          ...(activeSample.closed !== null && openUsd !== null
            ? [
                { label: "Closed trades", value: <Pnl value={activeSample.closed} /> },
                { label: "Open positions", value: <Pnl value={openUsd} /> },
              ]
            : []),
          ...(activeSample.drawdownUsd > 0
            ? [
                {
                  label: "From the peak",
                  value: (
                    <span className="tabular-nums text-fg-2">
                      {formatSignedUsd(-activeSample.drawdownUsd)} ({formatPercent(-activeSample.drawdownPct, { decimals: 1 })})
                    </span>
                  ),
                },
              ]
            : []),
        ]
      : resolvedMode === "drawdown"
        ? [
            { label: "Drawdown", value: <Pnl value={activeValue} /> },
            {
              label: "Of the peak",
              value: <span className="tabular-nums text-fg-2">{formatPercent(-activeSample.drawdownPct, { decimals: 2 })}</span>,
            },
          ]
        : [{ label: resolvedMode === "cumulative" ? "Cumulative" : "Trade", value: <Pnl value={activeValue} /> }];

  const handlePointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    const bounds = event.currentTarget.getBoundingClientRect();
    const x = ((event.clientX - bounds.left) / Math.max(bounds.width, 1)) * width;
    setActiveIndex(nearestIndex(samples.length, xFor, x));
    setPointerX(x);
  };

  const handlePointerLeave = () => {
    setActiveIndex(null);
    setPointerX(null);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<SVGSVGElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
      return;
    }
    event.preventDefault();
    setPointerX(null);
    const step = event.key === "ArrowRight" ? 1 : -1;
    setActiveIndex((current) => Math.max(0, Math.min(samples.length - 1, (current ?? samples.length - 1) + step)));
  };

  return (
    <div>
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div className="min-w-0">
          <p className="text-xs text-fg-3">
            {caption}
            {rangeCaption}
          </p>
          <p
            className={cx(
              "text-xl font-semibold tabular-nums",
              activeValue > 0 ? "text-positive" : activeValue < 0 ? "text-negative" : "text-fg",
            )}
          >
            {formatSignedUsd(activeValue)}
          </p>
          {/* Under the pointer the policy shows in the box at the chart: here it wraps and moves the chart. */}
          <p className="text-xs text-fg-3">
            {activeSample.label}, {activeSample.detail}
            {activeMarker && pointerX === null ? `; ${activeMarker.label} from here` : ""}
          </p>
          {activeSample.closed !== null && openUsd !== null ? (
            <p className="text-xs text-fg-3">
              Closed trades <Pnl className="font-medium" value={activeSample.closed} />
              <span className="mx-1.5 text-fg-4">+</span>
              <span className="cursor-help border-b border-dotted border-fg-4" title={OPEN_POSITIONS_HINT}>
                open positions
              </span>{" "}
              <Pnl className="font-medium" value={openUsd} />
            </p>
          ) : null}
        </div>
        {controls}
      </div>

      <div ref={containerRef} className="relative mt-2">
        <svg
          aria-label={
            timeBased
              ? `Chart of ${formatInteger(samples.length)} equity samples. Use the arrow keys to inspect them.`
              : `Chart of ${formatInteger(samples.length)} closed trades. Use the arrow keys to inspect trades.`
          }
          className="block h-[300px] w-full touch-none outline-none focus-visible:ring-2 focus-visible:ring-info/40"
          onKeyDown={handleKeyDown}
          onPointerLeave={handlePointerLeave}
          onPointerMove={handlePointerMove}
          role="img"
          tabIndex={0}
          viewBox={`0 0 ${width} ${HEIGHT}`}
        >
          <defs>
            {/* The curve is green above zero and red below it, so each half gets its own clip and fade. */}
            <clipPath id={`${chartId}-plot`}>
              <rect height={plotHeight} width={plotWidth} x={plotLeft} y={PADDING.top} />
            </clipPath>
            <clipPath id={`${chartId}-above`}>
              <rect height={Math.max(zeroY - PADDING.top, 0)} width={plotWidth} x={plotLeft} y={PADDING.top} />
            </clipPath>
            <clipPath id={`${chartId}-below`}>
              <rect height={Math.max(plotBottom - zeroY, 0)} width={plotWidth} x={plotLeft} y={zeroY} />
            </clipPath>
            <linearGradient gradientUnits="userSpaceOnUse" id={`${chartId}-gain`} x1="0" x2="0" y1={PADDING.top} y2={zeroY}>
              <stop offset="0%" stopColor="var(--positive)" stopOpacity="0.2" />
              <stop offset="100%" stopColor="var(--positive)" stopOpacity="0" />
            </linearGradient>
            <linearGradient gradientUnits="userSpaceOnUse" id={`${chartId}-loss`} x1="0" x2="0" y1={zeroY} y2={plotBottom}>
              <stop offset="0%" stopColor="var(--negative)" stopOpacity="0" />
              <stop offset="100%" stopColor="var(--negative)" stopOpacity="0.2" />
            </linearGradient>
          </defs>
          {ticks.map((tick) => (
            <g key={tick}>
              <line stroke="var(--chart-grid)" strokeWidth="1" x1={plotLeft} x2={plotRight} y1={yFor(tick)} y2={yFor(tick)} />
              <text
                fill="var(--chart-axis)"
                fontSize="12"
                textAnchor="end"
                x={plotLeft - 8}
                y={yFor(tick) + 4}
                style={{ fontVariantNumeric: "tabular-nums" }}
              >
                {formatUsd(tick, { compact: true, decimals: Math.abs(tick) < 10 ? 2 : 0 })}
              </text>
            </g>
          ))}
          {timeBased ? (
            <ChartTimeAxis
              bottom={plotBottom}
              end={lastTime}
              labelY={HEIGHT - 8}
              left={plotLeft}
              right={plotRight}
              start={firstTime}
              top={PADDING.top}
            />
          ) : (
            <>
              <text fill="var(--chart-axis)" fontSize="12" x={plotLeft} y={HEIGHT - 8}>
                {formatDateTime(firstTime)}
              </text>
              <text fill="var(--chart-axis)" fontSize="12" textAnchor="end" x={plotRight} y={HEIGHT - 8}>
                {formatDateTime(lastTime)}
              </text>
            </>
          )}
          <line stroke="var(--chart-axis)" strokeOpacity="0.6" x1={plotLeft} x2={plotRight} y1={zeroY} y2={zeroY} />
          {lineBased ? (
            <>
              {showPeak ? (
                <g clipPath={`url(#${chartId}-plot)`}>
                  <path d={underwater} fill="var(--negative)" fillOpacity="0.07" />
                  <path d={peakLine} fill="none" stroke="var(--fg-4)" strokeDasharray="4 4" strokeWidth="1" />
                </g>
              ) : null}
              <g clipPath={`url(#${chartId}-above)`}>
                <path d={area} fill={`url(#${chartId}-gain)`} />
                <path d={line} fill="none" stroke="var(--positive)" strokeLinejoin="round" strokeWidth="1.75" />
              </g>
              <g clipPath={`url(#${chartId}-below)`}>
                <path d={area} fill={`url(#${chartId}-loss)`} />
                <path d={line} fill="none" stroke="var(--negative)" strokeLinejoin="round" strokeWidth="1.75" />
              </g>
              {closedLine ? (
                <path
                  clipPath={`url(#${chartId}-plot)`}
                  d={closedLine}
                  fill="none"
                  stroke="var(--fg-2)"
                  strokeLinejoin="round"
                  strokeWidth="1.25"
                />
              ) : null}
            </>
          ) : (
            values.map((value, index) => (
              <rect
                key={samples[index].id}
                fill={value >= 0 ? "var(--positive)" : "var(--negative)"}
                height={Math.max(Math.abs(zeroY - yFor(value)), 1)}
                opacity={index === resolved ? 1 : 0.55}
                rx="1"
                width={barWidth}
                x={xFor(index) - barWidth / 2}
                y={Math.min(yFor(value), zeroY)}
              />
            ))
          )}
          {visibleMarkers.map((marker) => {
            const x = xForTime(marker.timestamp);
            const active = marker === activeMarker;
            return (
              <g key={`${marker.id}-${marker.timestamp}`}>
                <title>{`${marker.label}, ${formatDateTime(marker.timestamp)}`}</title>
                <line
                  stroke="var(--info)"
                  strokeDasharray={active ? undefined : "3 3"}
                  strokeOpacity={active ? 1 : 0.8}
                  strokeWidth={active ? 2 : 1}
                  x1={x}
                  x2={x}
                  y1={PADDING.top}
                  y2={plotBottom}
                />
                <path d={`M${x - 4} ${PADDING.top} L${x + 4} ${PADDING.top} L${x} ${PADDING.top + 6} Z`} fill="var(--info)" />
              </g>
            );
          })}
          <line stroke="var(--fg-3)" strokeDasharray="2 3" x1={activeX} x2={activeX} y1={PADDING.top} y2={plotBottom} />
          <circle cx={activeX} cy={yFor(activeValue)} fill="var(--surface)" r="3.5" stroke={activeStroke} strokeWidth="2" />
        </svg>
        {/* New samples clear the inspected point, so the box waits for the next pointer move. */}
        {pointerX !== null && activeIndex !== null ? (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute top-2 z-10 w-max max-w-72 rounded-md border border-line bg-surface px-2.5 py-1.5 text-xs shadow-md"
            style={{
              left: `${(activeX / width) * 100}%`,
              transform: activeX > width / 2 ? "translateX(calc(-100% - 12px))" : "translateX(12px)",
            }}
          >
            <p className="text-fg-3">{activeSample.label}</p>
            <dl className="mt-1 grid grid-cols-[auto_auto] gap-x-3 gap-y-0.5">
              {tooltipRows.map((row) => (
                <div key={row.label} className="contents">
                  <dt className="whitespace-nowrap text-fg-3">{row.label}</dt>
                  <dd className="whitespace-nowrap text-right font-medium">{row.value}</dd>
                </div>
              ))}
            </dl>
            {activeMarker ? (
              <p className="mt-1 text-info">
                {activeMarker.label}, from {formatDateTime(activeMarker.timestamp)}
              </p>
            ) : null}
          </div>
        ) : null}
      </div>

      {resolvedMode === "pnl" ? (
        <ul className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-2xs text-fg-3">
          <LegendItem label="Equity PnL" stroke="var(--positive)" />
          {closedLine ? <LegendItem label="Closed trades" stroke="var(--fg-2)" /> : null}
          {showPeak ? <LegendItem dash="4 4" label="Equity peak, shaded while below it" stroke="var(--fg-4)" /> : null}
          {visibleMarkers.length > 0 ? <LegendItem dash="3 3" label="Copy policy change" stroke="var(--info)" /> : null}
        </ul>
      ) : null}
    </div>
  );
}

// How close the pointer must be to a marker line, in chart units, which are CSS pixels.
const MARKER_HOVER_RADIUS = 12;

function nearestMarker(
  markers: ChartMarker[],
  xForTime: (timestamp: number) => number,
  x: number,
): ChartMarker | undefined {
  let nearest: ChartMarker | undefined;
  let nearestDistance = MARKER_HOVER_RADIUS;
  for (const marker of markers) {
    const distance = Math.abs(xForTime(marker.timestamp) - x);
    // Markers are in time order, so the later of two equally near ones wins.
    if (distance <= nearestDistance) {
      nearest = marker;
      nearestDistance = distance;
    }
  }
  return nearest;
}

function LegendItem({ dash, label, stroke }: { dash?: string; label: string; stroke: string }) {
  return (
    <li className="flex items-center gap-1.5">
      <svg aria-hidden="true" height="8" width="18">
        <line stroke={stroke} strokeDasharray={dash} strokeWidth="2" x1="0" x2="18" y1="4" y2="4" />
      </svg>
      {label}
    </li>
  );
}

/**
 * The closed trade level between `start` and `end` as horizontal runs, one per
 * level, starting where the level is known. Joining the runs draws the steps.
 */
function closedLevelRuns(series: ClosedPnlSeries, start: number, end: number) {
  const from = Math.max(start, series.knownFrom ?? start);
  const level = closedPnlAt(series, from);
  if (level === null || from > end) {
    return [];
  }
  const runs = [{ from, to: end, value: level }];
  for (const step of series.steps) {
    if (step.timestamp <= from || step.timestamp > end) {
      continue;
    }
    runs[runs.length - 1].to = step.timestamp;
    runs.push({ from: step.timestamp, to: end, value: step.value });
  }
  return runs;
}
