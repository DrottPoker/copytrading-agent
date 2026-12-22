"""Copy rules a paper experiment account changes on purpose.

Every paper account follows the live copy rules unless it is an experiment. An
experiment account changes named rules from this module, fixed when the account
is created, so a variant runs next to the live rules against the same sources.
It differs from live by design: its rules are part of its copy policy
fingerprint, so its fills never share a policy with an account on the live
rules, and the dashboard never presents its results as a forecast for live.
Live never applies these rules, so they are not parity gaps; ``PARITY_GAPS``
compares live with the accounts on the live rules.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.db.models import PaperTradingAccount

SHARE_CROSS_MARKET = "share_cross_market"
WAIT_FOR_MINIMUM = "wait_for_minimum"
JOIN_PREEXISTING_ON_ADD = "join_preexisting_on_add"
RETAINED_SOURCE_MAX_HOLD_HOURS = "retained_source_max_hold_hours"
MIN_SOURCE_HOLD_HOURS = "min_source_hold_hours"
# Policy setting names of the rules carry this prefix, apart from the settings.
EXPERIMENT_POLICY_PREFIX = "experiment."
SECONDS_PER_HOUR = Decimal("3600")


@dataclass(frozen=True)
class PaperExperimentRules:
    # An add to a position the source held before it was copied opens a copy
    # sized by the add alone; that copy's later adds copy their own size only,
    # so the part the source held before is never copied.
    join_preexisting_on_add: bool = False
    # A copy closes at market once its source has been reduce only, kept only
    # to close its copies, for this many hours. None leaves it to the source.
    retained_source_max_hold_hours: Decimal | None = None
    # Copies open and grow only while the source typically holds its positions
    # at least this many hours. Exits always follow. None copies every source.
    min_source_hold_hours: Decimal | None = None

    wait_for_minimum: bool = False
    share_cross_market: bool = False

    def __post_init__(self) -> None:
        if self.join_preexisting_on_add and self.wait_for_minimum:
            raise ValueError("Waiting for the minimum requires a new source position.")

    @property
    def changes_rules(self) -> bool:
        return (
            self.share_cross_market
            or self.wait_for_minimum
            or self.join_preexisting_on_add
            or self.retained_source_max_hold_hours is not None
            or self.min_source_hold_hours is not None
        )

    @property
    def retained_source_max_hold(self) -> timedelta | None:
        if self.retained_source_max_hold_hours is None:
            return None
        return timedelta(seconds=float(self.retained_source_max_hold_hours * SECONDS_PER_HOUR))

    def blocks_source_hold(self, typical_hold_hours: Decimal | None) -> bool:
        """Whether the source holds too briefly to copy; an unknown time blocks too."""

        if self.min_source_hold_hours is None:
            return False
        return typical_hold_hours is None or typical_hold_hours < self.min_source_hold_hours

    def payload(self) -> dict[str, Any]:
        """The rules the experiment changes, as stored on the account."""

        payload: dict[str, Any] = {}
        if self.share_cross_market:
            payload[SHARE_CROSS_MARKET] = True
        if self.wait_for_minimum:
            payload[WAIT_FOR_MINIMUM] = True
        if self.join_preexisting_on_add:
            payload[JOIN_PREEXISTING_ON_ADD] = True
        if self.retained_source_max_hold_hours is not None:
            payload[RETAINED_SOURCE_MAX_HOLD_HOURS] = hours_text(
                self.retained_source_max_hold_hours
            )
        if self.min_source_hold_hours is not None:
            payload[MIN_SOURCE_HOLD_HOURS] = hours_text(self.min_source_hold_hours)
        return payload

    def policy_settings(self) -> dict[str, Any]:
        """The rules as copy policy settings, which the account's fingerprint covers."""

        return {
            f"{EXPERIMENT_POLICY_PREFIX}{name}": value for name, value in self.payload().items()
        }


def experiment_rules_from_payload(
    payload: Mapping[str, Any] | None,
) -> PaperExperimentRules | None:
    """The rules stored on an account; None for an account on the live rules."""

    if not payload:
        return None
    rules = PaperExperimentRules(
        share_cross_market=payload.get(SHARE_CROSS_MARKET) is True,
        wait_for_minimum=payload.get(WAIT_FOR_MINIMUM) is True,
        join_preexisting_on_add=payload.get(JOIN_PREEXISTING_ON_ADD) is True,
        retained_source_max_hold_hours=positive_decimal_or_none(
            payload.get(RETAINED_SOURCE_MAX_HOLD_HOURS)
        ),
        min_source_hold_hours=positive_decimal_or_none(payload.get(MIN_SOURCE_HOLD_HOURS)),
    )
    return rules if rules.changes_rules else None


def account_experiment_rules(account: PaperTradingAccount) -> PaperExperimentRules | None:
    return experiment_rules_from_payload(account.experiment_rules)


def hours_text(hours: Decimal) -> str:
    return format(hours.normalize(), "f")


def positive_decimal_or_none(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation, ValueError:
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None
