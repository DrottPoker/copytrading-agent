"""Test copy rules on the stored history before trying them on a paper account.

Usage:
    python -m app.cli.strategy_replay export --output history.replay.csv.gz
    python -m app.cli.strategy_replay run --input history.replay.csv.gz \
        --min-hold-hours 1 --close-dropped-days 1
    python -m app.cli.strategy_replay ranking --input history.replay.csv.gz

The export reads the configured database. The others need only the file.
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.db.session import get_sessionmaker
from app.services.replay_copies import CopyBook, build_copy_book
from app.services.replay_history import (
    RANKINGS,
    day_date,
    day_number,
    export_history,
    read_history,
)
from app.services.replay_measures import CANDIDATE_CHOSEN_THROUGH
from app.services.replay_ranking import (
    FIRST_TEST_DAY,
    REQUIRED_BEATEN,
    REQUIRED_DAYS,
    REQUIRED_T,
    MarketView,
    RankingComparison,
    RankingView,
    Verdict,
    compare_rankings,
)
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
    add_replay_arguments(run, portfolios=100)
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
    ranking = commands.add_parser(
        "ranking", help="Judge the score and the frozen candidate by what the copies earned later."
    )
    add_replay_arguments(ranking, portfolios=300)
    ranking.add_argument(
        "--from",
        dest="first_day",
        type=date.fromisoformat,
        default=FIRST_TEST_DAY,
        help=f"First day to judge. Days before {FIRST_TEST_DAY} chose the candidate.",
    )
    return parser.parse_args(argv)


def add_replay_arguments(command: argparse.ArgumentParser, *, portfolios: int) -> None:
    command.add_argument("--input", type=Path, required=True)
    command.add_argument("--cost-bps", type=float, default=6.5, help="Fees and slippage per side.")
    command.add_argument("--lag-ms", type=int, default=2500, help="Delay from source to copy.")
    command.add_argument(
        "--portfolios", type=int, default=portfolios, help="Random portfolios to compare."
    )
    command.add_argument("--seed", type=int, default=7)
    command.add_argument("--json", type=Path, default=None, help="Also write the report as JSON.")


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


def format_ranking(report: RankingComparison) -> str:
    def cells(view: RankingView) -> tuple[str, str, str, str]:
        return (
            f"{view.correlation:+.3f}" if view.correlation is not None else "n/a",
            f"{view.correlation_t:.1f}" if view.correlation_t is not None else "n/a",
            percent(view.total),
            f"{view.beaten:.0%}",
        )

    labels = (
        "Rank correlation with the later result",
        "  weekly t value",
        f"Top {report.sources} after costs",
        f"  better than random {report.sources}s",
    )
    lines = [
        f"Ranking test {day_date(report.first_day)} to {day_date(report.last_day)}, "
        f"{report.days} days, {report.cost_bps:g} bps per side, {report.lag_ms} ms delay",
        f"{report.wallets:.0f} wallets a day, {report.portfolios} random portfolios, "
        f"{report.judged_days} days with a later result",
        f"BTC over the same days: {percent(report.benchmark_return)}",
    ]
    views: tuple[tuple[str, MarketView], ...] = (
        ("As copied", report.as_copied),
        ("Without BTC's own move", report.without_market),
    )
    for title, view in views:
        lines.extend(["", f"{title:<40}{'score':>12}{'candidate':>12}"])
        rows = zip(labels, cells(view.score), cells(view.candidate), strict=True)
        lines.extend(f"{label:<40}{score:>12}{candidate:>12}" for label, score, candidate in rows)
        lines.append(f"{'  mean of the random portfolios':<40}{percent(view.random_mean):>12}")
    lines.extend(["", verdict_text(report), "", CAVEATS])
    return "\n".join(lines)


def verdict_text(report: RankingComparison) -> str:
    if report.verdict is Verdict.SEEN_DAYS:
        return (
            f"No test: the candidate was chosen on days up to {CANDIDATE_CHOSEN_THROUGH}, "
            "and some of them are included here."
        )
    if report.verdict is Verdict.TOO_EARLY:
        return (
            f"Too early: {report.judged_days} of {REQUIRED_DAYS} days have a later result. "
            "Do not act on these figures, and do not change the candidate because of them."
        )
    conditions = (
        f"a weekly t value of {REQUIRED_T:g} without BTC's own move, better than "
        f"{REQUIRED_BEATEN:.0%} of the random portfolios both ways, and a profit after costs"
    )
    if report.verdict is Verdict.HOLDS:
        return f"The candidate holds: it has {conditions}. Try it on a paper account next."
    return f"The candidate does not hold: it needs {conditions}."


def ranking_json(report: RankingComparison) -> dict[str, Any]:
    return asdict(report) | {
        "first_day": day_date(report.first_day).isoformat(),
        "last_day": day_date(report.last_day).isoformat(),
        "candidate_chosen_through": CANDIDATE_CHOSEN_THROUGH.isoformat(),
        "judged_days": report.judged_days,
        "verdict": report.verdict.value,
    }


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
        report = compare_rules(
            load_book(args, settings),
            rules,
            base_rules=base,
            portfolios=args.portfolios,
            seed=args.seed,
        )
    except (OSError, EOFError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    return deliver(args, format_report(report, seed=args.seed), report_json(report))


def ranking(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        report = compare_rankings(
            load_book(args, settings),
            live_rules(settings, cost_bps=args.cost_bps),
            first_day=day_number(args.first_day),
            portfolios=args.portfolios,
            seed=args.seed,
        )
    except (OSError, EOFError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    return deliver(args, format_ranking(report), ranking_json(report))


def load_book(args: argparse.Namespace, settings: Settings) -> CopyBook:
    return build_copy_book(
        read_history(args.input), lag_ms=args.lag_ms, window_days=settings.scoring_window_days
    )


def deliver(args: argparse.Namespace, report: str, payload: dict[str, Any]) -> int:
    print(report)
    if args.json is not None:
        args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


def main() -> None:
    args = parse_args()
    if args.command == "export":
        raise SystemExit(asyncio.run(export(args.output)))
    raise SystemExit(run(args) if args.command == "run" else ranking(args))


if __name__ == "__main__":
    main()
