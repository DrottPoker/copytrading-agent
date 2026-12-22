"""Test copy rules on the stored history before trying them on a paper account.

Usage:
    python -m app.cli.strategy_replay export --output history.replay.csv.gz
    python -m app.cli.strategy_replay run --input history.replay.csv.gz \
        --min-hold-hours 1 --close-dropped-days 1

The export reads the configured database. The run needs only the file.
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.db.session import get_sessionmaker
from app.services.replay_copies import build_copy_book
from app.services.replay_history import RANKINGS, day_date, export_history, read_history
from app.services.strategy_replay import (
    ReplayComparison,
    ReplayResult,
    ReplayRules,
    compare_rules,
)

CAVEATS = (
    "Left out: funding, liquidations, minimum orders, one owner per market, total and net "
    "exposure caps, and the size of the order book. Copies keep following a source's adds "
    "after it was dropped or became too quick. Wallets leave the history when they are "
    "archived. One market period; test a rule on paper before trusting it."
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="Write the stored history to one file.")
    export.add_argument("--output", required=True, help="A file, or - for standard output.")
    run = commands.add_parser("run", help="Compare changed rules with the live rules.")
    run.add_argument("--input", type=Path, required=True)
    run.add_argument("--rank", choices=RANKINGS, default="score", help="Score that ranks sources.")
    run.add_argument("--sources", type=int, default=None, help="Defaults to the live setting.")
    run.add_argument("--retain-rank", type=int, default=None, help="Defaults to 1.2 x sources.")
    run.add_argument("--min-score", type=float, default=None, help="Defaults to the live setting.")
    run.add_argument(
        "--min-hold-hours",
        type=float,
        default=None,
        help="Skip entries of sources that typically hold for less than this.",
    )
    run.add_argument(
        "--replace-quick",
        action="store_true",
        help="Give the place of a skipped source to the next in rank.",
    )
    run.add_argument(
        "--close-dropped-days",
        type=int,
        default=None,
        help="Close a dropped source's copies at the end of this day; 1 is the day it was dropped.",
    )
    run.add_argument("--cost-bps", type=float, default=6.5, help="Fees and slippage per side.")
    run.add_argument("--lag-ms", type=int, default=2500, help="Delay from source to copy.")
    run.add_argument("--portfolios", type=int, default=100, help="Random portfolios to compare.")
    run.add_argument("--seed", type=int, default=7)
    run.add_argument("--json", type=Path, default=None, help="Also write the report as JSON.")
    return parser.parse_args(argv)


def live_rules(settings: Settings, *, cost_bps: float) -> ReplayRules:
    return ReplayRules(
        sources=settings.trading_copy_top_wallet_count,
        retain_rank=settings.trading_copy_source_retain_rank,
        min_score=float(settings.trading_copy_min_source_score),
        exposure_cap=float(settings.trading_copy_max_source_exposure_multiple),
        cost_bps=cost_bps,
    )


def changed_rules(base: ReplayRules, args: argparse.Namespace) -> ReplayRules:
    sources = args.sources if args.sources is not None else base.sources
    retain_rank = args.retain_rank
    if retain_rank is None:
        retain_rank = base.retain_rank if sources == base.sources else round(sources * 1.2)
    return replace(
        base,
        rank=args.rank,
        sources=sources,
        retain_rank=retain_rank,
        min_score=args.min_score if args.min_score is not None else base.min_score,
        min_hold_hours=args.min_hold_hours,
        replace_quick=args.replace_quick,
        close_dropped_days=args.close_dropped_days,
    )


def percent(value: float | None) -> str:
    return f"{value:+.1%}" if value is not None else "n/a"


def result_rows(result: ReplayResult, *, seed: int) -> list[tuple[str, str]]:
    first, second = result.halves
    interval = result.source_interval(seed=seed)
    return [
        ("Result after costs", percent(result.total)),
        ("  first half", percent(first)),
        ("  second half", percent(second)),
        ("Largest drawdown", f"{result.max_drawdown:.1%}"),
        ("Costs paid", f"{result.cost:.1%}"),
        ("Weekly t value", f"{result.weekly_t:.1f}" if result.weekly_t is not None else "n/a"),
        (
            "95% range over sources",
            f"{percent(interval[0])} to {percent(interval[1])}" if interval else "n/a",
        ),
        ("Without the best source", percent(result.without_best(1))),
        ("Without the best three", percent(result.without_best(3))),
        ("Average exposure", f"{result.average_exposure:.2f}x"),
        ("Sources copied", str(len(result.by_source))),
        ("Copies opened", str(result.copies)),
    ]


def hold_label(low: float, high: float) -> str:
    def text(hours: float) -> str:
        return f"{hours:g} h" if hours >= 1 else f"{hours * 60:g} min"

    if low == 0:
        return f"under {text(high)}"
    return f"over {text(low)}" if high == float("inf") else f"{text(low)} to {text(high)}"


def format_report(report: ReplayComparison, *, seed: int) -> str:
    changes = [
        f"{name}={value}"
        for name, value in asdict(report.rules).items()
        if value != getattr(report.base_rules, name)
    ]
    lines = [
        f"Replay {day_date(report.first_day)} to {day_date(report.last_day)}, "
        f"{report.base_rules.cost_bps:g} bps per side, {report.lag_ms} ms delay",
        f"Changed: {', '.join(changes) or 'nothing'}",
        f"BTC over the same days: {percent(report.benchmark_return)}",
        "",
        f"{'':<26}{'live rules':>20}{'changed rules':>20}",
    ]
    for (label, base), (_, changed) in zip(
        result_rows(report.base, seed=seed), result_rows(report.changed, seed=seed), strict=True
    ):
        lines.append(f"{label:<26}{base:>20}{changed:>20}")
    if report.random_better is not None:
        count = len(report.random_base)
        base_mean = sum(report.random_base) / count
        changed_mean = sum(report.random_changed) / count
        lines.extend(
            [
                f"{'Random sources, mean':<26}{percent(base_mean):>20}{percent(changed_mean):>20}",
                "",
                f"The changed rules did better in {report.random_better:.0%} of {count} random "
                "portfolios.",
            ]
        )
    lines.extend(["", "Copied profit before costs by how long the source held, all wallets:"])
    low = 0.0
    for item in report.hold_classes:
        edge = f"{item.edge_bps:+.1f} bps" if item.edge_bps is not None else "n/a"
        lines.append(f"  {hold_label(low, item.up_to_hours):<16}{item.positions:>9}{edge:>14}")
        low = item.up_to_hours
    lines.extend(
        [f"  Break-even is about {report.base_rules.cost_bps:g} bps per traded side.", "", CAVEATS]
    )
    return "\n".join(lines)


def report_json(report: ReplayComparison) -> dict[str, Any]:
    payload = asdict(report)
    payload["first_day"] = day_date(report.first_day).isoformat()
    payload["last_day"] = day_date(report.last_day).isoformat()
    for item in payload["hold_classes"]:
        if item["up_to_hours"] == float("inf"):
            item["up_to_hours"] = None
    for name, result in (("base", report.base), ("changed", report.changed)):
        payload[name].update(total=result.total, max_drawdown=result.max_drawdown)
    payload["random_better"] = report.random_better
    return payload


async def export(output: str) -> int:
    settings = get_settings()
    sessionmaker = get_sessionmaker(settings)
    if sessionmaker is None:
        print("DATABASE_URL is not configured.", file=sys.stderr)
        return 2
    async with sessionmaker() as session:
        if output == "-":
            await export_history(session, sys.stdout.buffer)
            sys.stdout.buffer.flush()
        else:
            with Path(output).open("wb") as target:
                await export_history(session, target)
    return 0


def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        base = live_rules(settings, cost_bps=args.cost_bps)
        rules = changed_rules(base, args)
        book = build_copy_book(
            read_history(args.input),
            lag_ms=args.lag_ms,
            window_days=settings.scoring_window_days,
        )
        report = compare_rules(
            book, rules, base_rules=base, portfolios=args.portfolios, seed=args.seed
        )
    except (OSError, EOFError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    print(format_report(report, seed=args.seed))
    if args.json is not None:
        args.json.write_text(json.dumps(report_json(report), indent=2) + "\n", encoding="utf-8")
    return 0


def main() -> None:
    args = parse_args()
    raise SystemExit(asyncio.run(export(args.output)) if args.command == "export" else run(args))


if __name__ == "__main__":
    main()
