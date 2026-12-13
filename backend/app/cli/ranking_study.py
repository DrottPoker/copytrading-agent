"""Studies A, D and E. Freeze the pool, observe once and compare portfolios offline."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.cli.decision_study import append, records
from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.integrations.hyperliquid_client import HyperliquidClient
from app.services import selection_study
from app.services.decision_history import canonical
from app.services.decision_study import freeze_study
from app.services.diversification_report import report as diversification_report
from app.services.diversification_study import allocation, history, validate_plan
from app.services.paper_funding import fetch_rates
from app.services.ranking_study import HOUR, WEEK, eligibility, protocol, report, validate
from app.services.selection_report import report as selection_report
from app.services.study_observer import clock, observe
from app.services.trading_core import copy_min_order_notional_usd


async def enroll(args: argparse.Namespace) -> None:
    settings = get_settings()
    factory = get_sessionmaker(settings)
    if not factory:
        raise ValueError("Enrollment requires recorded decision history")
    async with factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        header = await freeze_study(
            session,
            start=datetime.now(UTC),
            horizon=timedelta(milliseconds=WEEK),
            interval=args.interval_seconds,
            controls=0,
            seed=args.seed,
            ranked_universe=True,
        )
    header["ranking"] = protocol(
        header,
        fee_bps=settings.paper_copy_fee_rate * 10000,
        slippage_bps=settings.paper_copy_slippage_bps,
    )
    validate(header)
    extra: dict[str, Any] = {}
    if path := getattr(args, "diversification_history", None):
        stream = records(path)
        prior, _ = next(stream)
        evidence = history(header, prior, (row for row, _ in stream))
        plan = allocation(header, evidence)
        header["diversification"] = plan
        extra = {k: plan[k] for k in ("clusters", "cash", "sparsePairs")}
    if path := getattr(args, "selection_history", None):
        stream = records(path)
        prior, _ = next(stream)
        mapping = getattr(args, "family_map", None)
        families = json.loads(mapping.read_text(encoding="utf-8")) if mapping else {}
        selection = selection_study.freeze(
            header,
            prior,
            (row for row, _ in stream),
            copy_min_order_notional_usd(settings),
            families,
        )
        header["selection"] = selection
        extra["selectionCandidates"] = {
            t: len(row["scores"]) for t, row in selection["tiers"].items()
        }
    if extra and clock() - header["start"] > header["intervalMs"]:
        raise ValueError("History processing exceeded one interval. No study created.")
    blocked = [w for w in header["ranking"]["ranked"] if eligibility(header, w)]
    fingerprint = append(args.file, header)
    print(
        canonical(
            {
                "manifest": fingerprint,
                "wallets": len(header["ranking"]["ranked"]),
                "ineligibleEvidence": blocked,
                "end": header["end"],
                **extra,
            }
        )
    )


async def observe_week(path: Path, *, once: bool) -> None:
    stream = records(path)
    header, previous = next(stream)
    if "diversification" in header:
        validate_plan(header)
    if "selection" in header:
        selection_study.validate_plan(header)
    elif "diversification" not in header:
        validate(header)
    coins: set[str] = set()
    through = last = header["start"]
    for batch, fingerprint in stream:
        previous = fingerprint
        through, last = batch["through"], batch["observed"]
        coins.update(fill["coin"] for r in batch.get("wallets", {}).values() for fill in r["fills"])
    if through >= header["end"]:
        return
    if clock() >= header["end"]:
        print(append(path, {"through": header["end"], "observed": clock()}, previous))
        return
    async with HyperliquidClient(get_settings()) as client:
        while through < header["end"]:
            if clock() >= header["end"]:
                print(append(path, {"through": header["end"], "observed": clock()}, previous))
                return
            since = max(header["start"], through - 1000)
            batch = await observe(client, header, since, coins)
            now = batch["through"]
            if now <= through:
                raise ValueError("Observation time did not advance")
            # Read the settled rate on the first two passes after each UTC hour.
            hour = now // HOUR * HOUR
            if coins and hour > header["start"] and now - hour <= 2 * header["intervalMs"]:
                when = datetime.fromtimestamp(hour / 1000, UTC)
                rates = await fetch_rates(client, {c: when for c in sorted(coins)})
                batch["rates"] = {str(hour): {c: r[when] for c, r in rates.items() if when in r}}
            batch["observed"] = clock()
            if batch["observed"] <= last or batch["observed"] < now:
                raise ValueError("Invalid receipt clock")
            last = batch["observed"]
            through = now
            previous = append(path, batch, previous)
            print(previous, flush=True)
            if once or through >= header["end"]:
                return
            if last - through > header["intervalMs"]:
                raise ValueError("Collection exceeded the frozen interval. Check API capacity.")
            wake = min(through + header["intervalMs"], header["end"])
            await asyncio.sleep(max(0, wake - clock()) / 1000)


def offline(
    paths: list[Path], *, diversification: bool = False, selection: bool = False
) -> dict[str, Any]:
    def weeks():
        for path in paths:
            stream = records(path)
            header, _ = next(stream)
            yield header, (row for row, _ in stream)

    if selection:
        return selection_report(weeks())
    return diversification_report(weeks()) if diversification else report(weeks())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("--seed", type=int, default=7)
    freeze.add_argument("--interval-seconds", type=int, default=300)
    freeze.add_argument("--file", type=Path, required=True)
    freeze.add_argument(
        "--diversification-history",
        type=Path,
        help="Freeze Study D from the preceding completed Study A week",
    )
    freeze.add_argument(
        "--selection-history",
        type=Path,
        help="Freeze Study E from the preceding complete ranking week",
    )
    freeze.add_argument(
        "--family-map",
        type=Path,
        help="Private JSON mapping of wallet addresses to family labels for Study E",
    )
    collect = commands.add_parser("observe")
    collect.add_argument("--file", type=Path, required=True)
    collect.add_argument("--once", action="store_true")
    compare = commands.add_parser("report")
    compare.add_argument("files", type=Path, nargs="+")
    compare.add_argument("--output", type=Path)
    mode = compare.add_mutually_exclusive_group()
    mode.add_argument(
        "--diversification",
        action="store_true",
        help="Compare frozen exposure groups instead of rank bands",
    )
    mode.add_argument(
        "--selection", action="store_true", help="Compare frozen Study E selections by capital tier"
    )
    args = parser.parse_args()
    if args.command == "freeze":
        if args.family_map and not args.selection_history:
            parser.error("--family-map requires --selection-history")
        asyncio.run(enroll(args))
    elif args.command == "observe":
        asyncio.run(observe_week(args.file, once=args.once))
    else:
        result = offline(args.files, diversification=args.diversification, selection=args.selection)
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(canonical(result) + "\n")
            print(canonical(result["comparisons"]))
        else:
            print(canonical(result))


if __name__ == "__main__":
    main()
