"use client";

import { useEffect, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode } from "react";

import { formatDateTime, formatInteger, formatPercent, formatSignedPercent, formatUsd } from "@/lib/format";
import { formatNetExposure, netExposureView, type ExposurePoint } from "@/lib/trading/performance";

import { nearestIndex, niceTicks, percentTickDecimals, useElementWidth } from "./chartLayout";
import { ChartTimeAxis } from "./ChartTimeAxis";

const HEIGHT = 300;
const PADDING = { bottom: 28, left: 66, right: 12 };

type Panel = { bottom: number; label: string; labelY: number; stroke: string; tickCount: number; top: number };

// Small multiples on one time axis, never two scales on one plot: the lean above, the market below.
const NET_PANEL: Panel = { bottom: 160, label: "Net exposure", labelY: 14, stroke: "var(--info)", tickCount: 5, top: 24 };
const BTC_PANEL: Panel = {
  bottom: HEIGHT - PADDING.bottom,
  label: "BTC change",
  labelY: 186,
  stroke: "var(--fg-2)",
  tickCount: 3,
  top: 196,
};

/**
 * Net exposure as a share of equity over time, with BTC's price change over the
 * same samples in a panel below. Pointer and arrow keys inspect one sample in
 * both panels at once. Expects at least one point.
 */
export function ExposureChart({
  caption,
  controls,
  points,
}: {
  caption: string;
  controls: ReactNode;
  points: ExposurePoint[];
}) {
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const [containerRef, width] = useElementWidth();

  useEffect(() => {
    setActiveIndex(null);
  }, [points]);

  if (points.length === 0) {
    return null;
  }

  const plotWidth = Math.max(width - PADDING.left - PADDING.right, 10);
  const firstTime = points[0].timestamp;
  const timeSpan = points[points.length - 1].timestamp - firstTime;
  const xFor = (index: number) => {
    if (points.length === 1) {
      return PADDING.left + plotWidth / 2;
    }
    const ratio = timeSpan > 0 ? (points[index].timestamp - firstTime) / timeSpan : index / (points.length - 1);
    return PADDING.left + ratio * plotWidth;
  };
  const netValues = points.map((point) => point.netExposurePct);
  const btcValues = points.map((point) => point.btcChangePct);
  const net = panelScale(NET_PANEL, netValues);
  const btc = panelScale(BTC_PANEL, btcValues.filter((value): value is number => value !== null));
  const hasBtc = btcValues.some((value) => value !== null);

  const resolved = activeIndex ?? points.length - 1;
  const active = points[resolved];
  const activeBtc = btcValues[resolved];
  const lean = formatNetExposure(netExposureView(active.longUsd, active.shortUsd, active.equityUsd));
  const btcDetail =
    active.btcPrice !== null && activeBtc !== null
      ? `BTC ${formatUsd(active.btcPrice, { decimals: 0 })}, ${formatSignedPercent(activeBtc)} in the range`
      : "no BTC price";

  const handlePointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    const bounds = event.currentTarget.getBoundingClientRect();
    const x = ((event.clientX - bounds.left) / Math.max(bounds.width, 1)) * width;
    setActiveIndex(nearestIndex(points.length, xFor, x));
  };

  const handleKeyDown = (event: ReactKeyboardEvent<SVGSVGElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
      return;
    }
    event.preventDefault();
    const step = event.key === "ArrowRight" ? 1 : -1;
    setActiveIndex((current) => Math.max(0, Math.min(points.length - 1, (current ?? points.length - 1) + step)));
  };

  return (
    <div>
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div className="min-w-0">
          <p className="text-xs text-fg-3">{caption}</p>
          <p className="text-xl font-semibold tabular-nums text-fg">{lean}</p>
          <p className="text-xs text-fg-3">
            {formatDateTime(active.at)}, long {formatUsd(active.longUsd)}, short {formatUsd(active.shortUsd)}, {btcDetail}
          </p>
        </div>
        {controls}
      </div>

      <div ref={containerRef} className="mt-2">
        <svg
          aria-label={`Chart of ${formatInteger(points.length)} exposure samples, net exposure above and BTC's change below. Use the arrow keys to inspect them.`}
          className="block h-[300px] w-full touch-none outline-none focus-visible:ring-2 focus-visible:ring-info/40"
          onKeyDown={handleKeyDown}
          onPointerLeave={() => setActiveIndex(null)}
          onPointerMove={handlePointerMove}
          role="img"
          tabIndex={0}
          viewBox={`0 0 ${width} ${HEIGHT}`}
        >
          <ChartTimeAxis
            bottom={BTC_PANEL.bottom}
            end={points[points.length - 1].timestamp}
            labelY={HEIGHT - 8}
            left={PADDING.left}
            right={PADDING.left + plotWidth}
            start={firstTime}
            top={NET_PANEL.top}
          />
          <PanelAxis format={(tick, decimals) => formatPercent(tick, { decimals })} panel={NET_PANEL} scale={net} width={width} />
          <path
            d={linePath(netValues, xFor, net.yFor)}
            fill="none"
            stroke={NET_PANEL.stroke}
            strokeLinejoin="round"
            strokeWidth="2"
          />

          <PanelAxis format={(tick, decimals) => formatSignedPercent(tick, decimals)} panel={BTC_PANEL} scale={btc} width={width} />
          {hasBtc ? (
            <path
              d={linePath(btcValues, xFor, btc.yFor)}
              fill="none"
              stroke={BTC_PANEL.stroke}
              strokeLinejoin="round"
              strokeWidth="2"
            />
          ) : (
            <text
              fill="var(--fg-3)"
              fontSize="12"
              textAnchor="middle"
              x={PADDING.left + plotWidth / 2}
              y={(BTC_PANEL.top + BTC_PANEL.bottom) / 2}
            >
              No BTC price was recorded in this range
            </text>
          )}

          <line
            stroke="var(--fg-3)"
            strokeDasharray="2 3"
            x1={xFor(resolved)}
            x2={xFor(resolved)}
            y1={NET_PANEL.top}
            y2={BTC_PANEL.bottom}
          />
          <circle
            cx={xFor(resolved)}
            cy={net.yFor(active.netExposurePct)}
            fill="var(--surface)"
            r="3.5"
            stroke={NET_PANEL.stroke}
            strokeWidth="2"
          />
          {activeBtc !== null ? (
            <circle
              cx={xFor(resolved)}
              cy={btc.yFor(activeBtc)}
              fill="var(--surface)"
              r="3.5"
              stroke={BTC_PANEL.stroke}
              strokeWidth="2"
            />
          ) : null}
        </svg>
      </div>
    </div>
  );
}

type PanelScale = { decimals: number; ticks: number[]; yFor: (value: number) => number };

/** The panel's value range, always with zero in it, so a lean or a move reads against its baseline. */
function panelScale(panel: Panel, values: number[]): PanelScale {
  let min = Math.min(0, ...values);
  let max = Math.max(0, ...values);
  if (max === min) {
    // A flat series gets a range of one percent each way, with its line in the middle.
    min -= 0.01;
    max += 0.01;
  }
  const ticks = niceTicks(min, max, panel.tickCount);
  return {
    decimals: percentTickDecimals(ticks),
    ticks,
    yFor: (value: number) => panel.top + ((max - value) / (max - min)) * (panel.bottom - panel.top),
  };
}

/** The panel's name beside a swatch of its line, its grid and tick labels, and its zero line. */
function PanelAxis({
  format,
  panel,
  scale,
  width,
}: {
  format: (tick: number, decimals: number) => string;
  panel: Panel;
  scale: PanelScale;
  width: number;
}) {
  return (
    <>
      <line
        stroke={panel.stroke}
        strokeLinecap="round"
        strokeWidth="2"
        x1={PADDING.left}
        x2={PADDING.left + 12}
        y1={panel.labelY - 4}
        y2={panel.labelY - 4}
      />
      <text fill="var(--fg-3)" fontSize="12" x={PADDING.left + 18} y={panel.labelY}>
        {panel.label}
      </text>
      {scale.ticks.map((tick) => (
        <g key={tick}>
          <line
            stroke="var(--chart-grid)"
            strokeWidth="1"
            x1={PADDING.left}
            x2={width - PADDING.right}
            y1={scale.yFor(tick)}
            y2={scale.yFor(tick)}
          />
          <text
            fill="var(--chart-axis)"
            fontSize="12"
            textAnchor="end"
            x={PADDING.left - 8}
            y={scale.yFor(tick) + 4}
            style={{ fontVariantNumeric: "tabular-nums" }}
          >
            {format(tick, scale.decimals)}
          </text>
        </g>
      ))}
      <line
        stroke="var(--chart-axis)"
        strokeOpacity="0.6"
        x1={PADDING.left}
        x2={width - PADDING.right}
        y1={scale.yFor(0)}
        y2={scale.yFor(0)}
      />
    </>
  );
}

/** An SVG path through the values that breaks where a value is missing. */
function linePath(values: Array<number | null>, xFor: (index: number) => number, yFor: (value: number) => number) {
  const segments: string[] = [];
  let drawing = false;
  values.forEach((value, index) => {
    if (value === null) {
      drawing = false;
      return;
    }
    segments.push(`${drawing ? "L" : "M"}${xFor(index).toFixed(1)} ${yFor(value).toFixed(1)}`);
    drawing = true;
  });
  return segments.join(" ");
}
