"""Where live copy trading still differs from the paper simulation.

Paper results only predict live results where both engines follow the same
rules. The shared rules live in ``copy_decision``; every rule that paper
applies and live does not, or the other way round, is listed in
``PARITY_GAPS``. A change that alters paper behavior without the same change
in live adds an entry in the same change and bumps ``COPY_ENGINE_VERSION``.

``PARITY_REVIEWED_ENGINE_VERSION`` names the engine version this list was last
checked against. A bumped engine version without a review shows up as a gap of
its own, so live is never presented as in sync with a paper engine nobody
compared it to. Starting a live account requires acknowledging every current
gap, and the trading pages warn while any gap exists.

Paper experiment accounts (``paper_experiments``) change rules on purpose and
are outside this registry: it compares live with the paper accounts on the
live rules, and the dashboard marks an experiment's results as no forecast for
live instead.
"""

from collections.abc import Collection
from dataclasses import dataclass

from app.services.copy_policy import COPY_ENGINE_VERSION

PARITY_REVIEWED_ENGINE_VERSION = "2026-12-20.11"
UNREVIEWED_ENGINE_GAP_KEY = "unreviewed_engine_version"


@dataclass(frozen=True)
class ParityGap:
    key: str
    title: str
    detail: str
    since_engine_version: str


PARITY_GAPS: tuple[ParityGap, ...] = (
    ParityGap(
        key="paper_inbox_scheduling",
        title="Paper can price two independent sources concurrently",
        detail=(
            "The realtime inbox allows two independent sources and at most one snapshot. "
            "Ready exits get up to one second of priority across sources. "
            "Live orders use a separate durable consumer. The order in which different "
            "sources reach the same account can differ."
        ),
        since_engine_version="2026-12-20.8",
    ),
    ParityGap(
        key="paper_entry_pages",
        title="Paper refreshes inputs between groups of entry signals",
        detail=(
            "Paper groups realtime entry-only bursts by account count and rotates evaluation "
            "order. Locked pages reuse stable risk inputs until a fill or a window change. "
            "Live processes durable work per account with exchange execution."
        ),
        since_engine_version="2026-12-14.2",
    ),
    ParityGap(
        key="entry_retry_and_exit_precision",
        title="Live retries missing entry data and rounds reduce-only orders",
        detail=(
            "Live may retry an entry when account or market data is unavailable. "
            "Paper records a skip. Paper simulates proportional reductions while live "
            "sends reduce-only orders subject to exchange lot and price precision."
        ),
        since_engine_version="2026-12-12.2",
    ),
    ParityGap(
        key="paper_risk_sampling",
        title="Paper uses sampled marks and funding oracles",
        detail=(
            "Paper times marks from HTTP dispatch and retries missing marks once on "
            "entry-only pages. Periodic risk checks can refresh once outside locks for "
            "expired marks or newly held markets. Funding uses the last "
            "bounded pre-hour oracle observation, with one extra retry per incomplete DEX. "
            "Exchange settlement, collateral netting "
            "and liquidation execution can differ. Live funding requires unique attribution."
        ),
        since_engine_version="2026-12-12",
    ),
    ParityGap(
        key="paper_snapshot_liquidity",
        title="Paper uses observed order book depth",
        detail=(
            "Paper consumes one simulated book per account and exchange timestamp. "
            "Live fills and cancellations are confirmed by the exchange. "
            "Turning book fills off explicitly selects the paper slippage model."
        ),
        since_engine_version="2026-12-11.4",
    ),
    ParityGap(
        key="paper_residual_exits",
        title="Paper retries confirmed residuals by position",
        detail=(
            "Paper shares locked depth across close bursts, backs off exit retries "
            "and blocks a hard-stop restart until flat. Live must reconcile orders by client ID "
            "before any new submission."
        ),
        since_engine_version="2026-12-11.4",
    ),
    ParityGap(
        key="paper_replay_entry_age",
        title="Paper replay rechecks entry age",
        detail=(
            "Paper checks the age again at recovery. Live uses its durable execution queue "
            "and judges admission by first observation. Both check age at decision."
        ),
        since_engine_version="2026-12-11.3",
    ),
    ParityGap(
        key="paper_cash_reconciliation",
        title="Paper checks cash against its own ledger",
        detail="A paper cash discrepancy blocks new exposure. Live uses exchange reconciliation.",
        since_engine_version="2026-12-11.2",
    ),
    ParityGap(
        key="live_order_reservations",
        title="Live reserves a market while an order is unresolved",
        detail=(
            "Both controls allow one source per market. Live also blocks entries during "
            "unconfirmed orders, stale reconciliation and exchange position conflicts. "
            "Paper fills immediately. Legacy shared positions can only shrink while shared."
        ),
        since_engine_version="2026-12-12.3",
    ),
    ParityGap(
        key="live_dispatch_limits",
        title="Live applies extra checks before submission",
        detail=(
            "Live rechecks source closure and deadlines after preparing each dispatch. "
            "It also checks order rate and exchange account limits. "
            "Paper uses simulated margin and retains the position's margin mode on adds. "
            "An exchange can reject a change of leverage or margin mode."
        ),
        since_engine_version="2026-12-12.3",
    ),
)


def current_parity_gaps() -> tuple[ParityGap, ...]:
    """Every known difference between paper and live under the running engine."""

    if PARITY_REVIEWED_ENGINE_VERSION == COPY_ENGINE_VERSION:
        return PARITY_GAPS
    unreviewed = ParityGap(
        key=UNREVIEWED_ENGINE_GAP_KEY,
        title="Paper changed after live was last compared with it",
        detail=(
            f"The copy engine is version {COPY_ENGINE_VERSION}, but live parity was "
            f"last reviewed against version {PARITY_REVIEWED_ENGINE_VERSION}. Paper "
            "may follow rules live does not have yet."
        ),
        since_engine_version=COPY_ENGINE_VERSION,
    )
    return (*PARITY_GAPS, unreviewed)


def unacknowledged_parity_gaps(acknowledged: Collection[str]) -> list[ParityGap]:
    """The current gaps a live start has not acknowledged."""

    acknowledged_keys = set(acknowledged)
    return [gap for gap in current_parity_gaps() if gap.key not in acknowledged_keys]
