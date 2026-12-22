"""The copy rules a paper experiment account changes, as stored and as fingerprinted."""

from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.paper_trading import (
    PaperExperimentRulesRequest,
    PaperTradingAccountCreateRequest,
)
from app.services.paper_experiments import (
    JOIN_PREEXISTING_ON_ADD,
    MIN_SOURCE_HOLD_HOURS,
    RETAINED_SOURCE_MAX_HOLD_HOURS,
    PaperExperimentRules,
    experiment_rules_from_payload,
)


def test_the_payload_stores_only_the_rules_an_experiment_changes() -> None:
    assert PaperExperimentRules(join_preexisting_on_add=True).payload() == {
        JOIN_PREEXISTING_ON_ADD: True
    }
    assert PaperExperimentRules(retained_source_max_hold_hours=Decimal("24.0")).payload() == {
        RETAINED_SOURCE_MAX_HOLD_HOURS: "24"
    }
    assert PaperExperimentRules(min_source_hold_hours=Decimal("1.0")).payload() == {
        MIN_SOURCE_HOLD_HOURS: "1"
    }
    assert PaperExperimentRules().payload() == {}
    assert not PaperExperimentRules().changes_rules


def test_stored_rules_read_back_as_the_same_experiment() -> None:
    rules = PaperExperimentRules(
        join_preexisting_on_add=True,
        retained_source_max_hold_hours=Decimal("0.50"),
        min_source_hold_hours=Decimal("1"),
    )

    assert experiment_rules_from_payload(rules.payload()) == PaperExperimentRules(
        join_preexisting_on_add=True,
        retained_source_max_hold_hours=Decimal("0.5"),
        min_source_hold_hours=Decimal("1"),
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {JOIN_PREEXISTING_ON_ADD: False},
        {JOIN_PREEXISTING_ON_ADD: "true"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: None},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: "0"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: "-1"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: "NaN"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: "Infinity"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: "soon"},
        {RETAINED_SOURCE_MAX_HOLD_HOURS: True},
        {MIN_SOURCE_HOLD_HOURS: "0"},
        {MIN_SOURCE_HOLD_HOURS: "long"},
    ],
)
def test_rules_that_change_nothing_read_as_the_live_rules(payload: dict | None) -> None:
    assert experiment_rules_from_payload(payload) is None


def test_the_time_limit_reads_as_a_duration() -> None:
    rules = PaperExperimentRules(retained_source_max_hold_hours=Decimal("1.5"))

    assert rules.retained_source_max_hold == timedelta(hours=1, minutes=30)
    assert PaperExperimentRules(join_preexisting_on_add=True).retained_source_max_hold is None


def test_the_shortest_holding_time_blocks_quick_and_unknown_sources() -> None:
    rules = PaperExperimentRules(min_source_hold_hours=Decimal("1"))

    assert rules.changes_rules
    assert rules.policy_settings() == {"experiment.min_source_hold_hours": "1"}
    assert rules.blocks_source_hold(None)
    assert rules.blocks_source_hold(Decimal("0.9999"))
    assert not rules.blocks_source_hold(Decimal("1"))
    assert not PaperExperimentRules(join_preexisting_on_add=True).blocks_source_hold(None)


def test_policy_settings_name_the_rules_apart_from_the_settings() -> None:
    rules = PaperExperimentRules(
        join_preexisting_on_add=True,
        retained_source_max_hold_hours=Decimal("48"),
    )

    assert rules.policy_settings() == {
        "experiment.join_preexisting_on_add": True,
        "experiment.retained_source_max_hold_hours": "48",
    }


def test_an_experiment_request_must_change_a_rule() -> None:
    with pytest.raises(ValidationError, match="must change at least one rule"):
        PaperExperimentRulesRequest()

    request = PaperTradingAccountCreateRequest.model_validate(
        {
            "account_type": "paper",
            "starting_balance_usd": "1000",
            "experiment": {"join_preexisting_on_add": True},
        }
    )
    assert request.experiment is not None
    assert request.experiment.join_preexisting_on_add
    assert request.experiment.retained_source_max_hold_hours is None


@pytest.mark.parametrize("hours", ["0.2", "721"])
def test_an_experiment_time_limit_stays_between_a_quarter_hour_and_thirty_days(
    hours: str,
) -> None:
    with pytest.raises(ValidationError):
        PaperExperimentRulesRequest(retained_source_max_hold_hours=Decimal(hours))

    for allowed in ("0.25", "720"):
        request = PaperExperimentRulesRequest(retained_source_max_hold_hours=Decimal(allowed))
        assert request.retained_source_max_hold_hours == Decimal(allowed)


def test_an_experiment_can_ask_for_a_source_holding_time_between_six_minutes_and_a_week() -> None:
    for refused in ("0.05", "169"):
        with pytest.raises(ValidationError):
            PaperExperimentRulesRequest(min_source_hold_hours=Decimal(refused))
    for allowed in ("0.1", "168"):
        request = PaperExperimentRulesRequest.model_validate({"minSourceHoldHours": allowed})
        assert request.min_source_hold_hours == Decimal(allowed)


def test_an_account_request_without_an_experiment_follows_the_live_rules() -> None:
    request = PaperTradingAccountCreateRequest.model_validate(
        {"account_type": "paper", "starting_balance_usd": "1000"}
    )

    assert request.experiment is None


def test_cross_sharing_is_opt_in_and_round_trips_alone():
    request = PaperExperimentRulesRequest.model_validate({"shareCrossMarket": True})
    assert request.share_cross_market
    rules = PaperExperimentRules(share_cross_market=True)
    assert rules.changes_rules and rules.payload() == {"share_cross_market": True}
    assert experiment_rules_from_payload(rules.payload()) == rules
    assert not PaperExperimentRules(wait_for_minimum=True).share_cross_market
