"""Opt-in real Postgres entry burst matrix with deterministic market inputs."""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from math import ceil
from time import perf_counter

import pytest
from sqlalchemy import event, select

from app.db.models import PaperCopyFill
from app.services import paper_trading_service as paper
from app.services.decision_history import digest

from .test_paper_copy_activation import (
    SOURCE,
    NoFees,
    account,
    copy_market,  # noqa: F401
    seed,
    settings,
    source_fill,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("copy_market")]


def percentile(values, fraction):
    return round(sorted(values)[ceil(len(values) * fraction) - 1], 1)


@pytest.mark.parametrize("accounts", [1, 3, 6, 7])
@pytest.mark.parametrize("count", [10, 44, 100, 500])
async def test_entry_burst(integration_sessionmaker, accounts, count, monkeypatch):
    async with integration_sessionmaker() as session:
        await seed(session, *(account(key=f"trial_{i}") for i in range(1, accounts)))
        engine = session.get_bind()
    calls = Counter()
    sql_ms = Counter()

    def before(conn, cursor, statement, params, context, many):
        context.burst_started = perf_counter()

    def after(conn, cursor, statement, params, context, many):
        elapsed_ms = (perf_counter() - context.burst_started) * 1000
        match = re.search(r"\b(?:FROM|INTO|UPDATE)\s+(\w+)", statement)
        name = statement.split(maxsplit=1)[0] + "/" + (match[1] if match else "other")
        calls[name] += 1
        sql_ms[name] += elapsed_ms

    reads = Counter()

    def track(owner, method):
        original = getattr(owner, method)

        async def measured(*args, **kwargs):
            reads[method] += 1
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner, method, measured)

    track(paper.QuoteCache, "fetch")
    track(paper, "load_paper_order_books")
    track(paper, "load_source_account_states")
    config = settings(trading_copy_max_decision_age_seconds=20)
    received = datetime.now(UTC)
    fills = [source_fill(f"burst-{i:04}", at=received, start_position=str(i)) for i in range(count)]
    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    start = perf_counter()
    try:
        async with integration_sessionmaker() as session:
            await paper.process_paper_copy_fills(
                session,
                source_wallet=SOURCE,
                fills=fills,
                settings=config,
                first_observed_at_by_fill_id={f["externalFillId"]: received for f in fills},
                client=object(),
                fee_schedule=NoFees(),
            )
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    statements = sum(calls.values())
    elapsed = (perf_counter() - start) * 1000
    async with integration_sessionmaker() as session:
        rows = list(await session.scalars(select(PaperCopyFill)))
    assert len(rows) == len({(r.account_key, r.source_fill_id) for r in rows}) == count * accounts
    by_signal = defaultdict(list)
    batches = set()
    outcomes = Counter()
    first = Counter()
    for row in rows:
        data = row.raw_payload["diagnostics"]
        batches.add(data["batch"]["id"])
        first[row.account_key] += int(data["accountTurn"] == 0)
        at = datetime.fromisoformat(row.raw_payload["trace"]["decidedAt"])
        by_signal[data["signalId"]].append(((at - received).total_seconds() * 1000, row))
        outcomes[row.skipped_reason or row.action] += 1
    assert len(by_signal) == count
    assert all(len(group) == accounts for group in by_signal.values())
    gaps = [max(t for t, _ in group) - min(t for t, _ in group) for group in by_signal.values()]
    disagreements = sum(
        len({(r.action, r.skipped_reason, r.size) for _, r in group}) > 1
        for group in by_signal.values()
    )
    delays = [t for group in by_signal.values() for t, _ in group]
    outcome_hash = digest(
        sorted(
            (r.account_key, r.source_fill_id, r.action, r.skipped_reason, r.size, r.fee_usd)
            for r in rows
        )
    )
    print(" SQL calls/ms", {key: (calls[key], round(ms)) for key, ms in sql_ms.most_common(9)})
    print(
        f" burst={count} accounts={accounts} elapsed={elapsed:.0f}ms sql={statements}"
        f" n={len(delays)} p50={percentile(delays, 0.5)}ms p95={percentile(delays, 0.95)}ms"
        f" p99={percentile(delays, 0.99)}ms"
        f" first={min(first.values())}-{max(first.values())} gap95={percentile(gaps, 0.95)}ms"
        f" different={disagreements} batches={len(batches)} {dict(outcomes)}"
        f" digest={outcome_hash[:16]}"
    )
    assert outcomes["open"] == accounts
    assert max(first.values()) - min(first.values()) <= 1
    assert sum(first.values()) == count
    assert len(batches) == ceil(count / paper.entry_page_size(accounts))
    assert statements <= 3 * count * accounts + 30 * len(batches)
    assert calls["SELECT/paper_account_equity_snapshots"] <= accounts * len(batches)
    assert calls["INSERT/paper_copy_fills"] <= count
    assert reads["load_source_account_states"] == len(batches)
    assert len(batches) <= reads["fetch"] <= 2 * len(batches)
    assert len(batches) <= reads["load_paper_order_books"] <= 2 * len(batches)
