"""The copy policy fingerprint that separates paper results of different rules."""

from decimal import Decimal

import pytest

from app.core.config import Settings
from app.db.models import CopyPolicy
from app.services import copy_policy
from app.services.copy_policy import (
    COPY_POLICY_SETTING_NAMES,
    copy_policy_changes,
    copy_policy_fingerprint,
    copy_policy_settings,
    copy_policy_stamp,
)
from app.services.paper_experiments import PaperExperimentRules


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def test_the_policy_covers_copy_rules_scoring_simulation_and_shared_loss_limits() -> None:
    for name in (
        "trading_copy_max_entry_age_seconds",
        "trading_copy_exit_watch_seconds",
        "trading_copy_exit_watch_max_budget_share",
        "scoring_window_days",
        "scoring_weight_pnl",
        "scoring_equity_enabled",
        "scoring_copyability_cost_coverage_min_ratio",
        "paper_copy_fee_rate",
        "paper_copy_order_book_fills",
        "max_realtime_wallets",
        "live_trading_max_daily_loss_pct",
        "live_trading_hard_stop_drawdown_pct",
        "live_trading_limit_slippage_bps",
    ):
        assert name in COPY_POLICY_SETTING_NAMES

    assert "paper_copy_accounts" not in COPY_POLICY_SETTING_NAMES
    assert "paper_copy_enabled" not in COPY_POLICY_SETTING_NAMES
    # How often and how fast scoring runs changes no score.
    for name in (
        "scoring_enabled",
        "scoring_run_on_worker_start",
        "scoring_interval_seconds",
        "scoring_equity_refresh_hours",
        "scoring_equity_max_wallets_per_run",
        "scoring_equity_concurrency",
        "scoring_current_drawdown_concurrency",
        "scoring_current_drawdown_run_timeout_seconds",
        "scoring_current_drawdown_user_abstraction_refresh_hours",
    ):
        assert name not in COPY_POLICY_SETTING_NAMES


def test_the_fingerprint_changes_with_a_rule_but_not_with_a_switch_or_a_deploy() -> None:
    base = copy_policy_fingerprint(settings())

    assert copy_policy_fingerprint(settings()) == base
    assert copy_policy_fingerprint(settings(trading_copy_max_entry_age_seconds=15)) != base
    assert copy_policy_fingerprint(settings(paper_copy_fee_rate=Decimal("0.0005"))) != base
    assert copy_policy_fingerprint(settings(paper_copy_enabled=False)) == base
    assert copy_policy_fingerprint(settings(app_version="2026-12-03 abc1234")) == base
    # The score picks the sources, so a scoring rule is a copy rule.
    assert copy_policy_fingerprint(settings(scoring_min_trades=7)) != base
    assert copy_policy_fingerprint(settings(scoring_interval_seconds=1234)) == base


def test_equal_decimals_fingerprint_alike() -> None:
    whole = settings(trading_copy_max_total_exposure_multiple=Decimal("3"))
    padded = settings(trading_copy_max_total_exposure_multiple=Decimal("3.00"))

    assert copy_policy_settings(padded)["trading_copy_max_total_exposure_multiple"] == "3"
    assert copy_policy_fingerprint(whole) == copy_policy_fingerprint(padded)


def test_an_experiment_runs_a_policy_of_its_own_and_leaves_the_shared_one_alone() -> None:
    config = settings()
    shared = copy_policy_fingerprint(config)
    join = PaperExperimentRules(join_preexisting_on_add=True)
    hold = PaperExperimentRules(retained_source_max_hold_hours=Decimal("24"))

    assert copy_policy_fingerprint(config, None) == shared
    assert not any(name.startswith("experiment.") for name in copy_policy_settings(config))
    assert copy_policy_settings(config, join)["experiment.join_preexisting_on_add"] is True
    assert copy_policy_fingerprint(config, join) != shared
    assert copy_policy_fingerprint(config, hold) != shared
    assert copy_policy_fingerprint(config, join) != copy_policy_fingerprint(config, hold)
    # Equal limits fingerprint alike.
    assert copy_policy_fingerprint(
        config, PaperExperimentRules(retained_source_max_hold_hours=Decimal("24.0"))
    ) == copy_policy_fingerprint(config, hold)
    assert copy_policy_stamp(config, join).fingerprint == copy_policy_fingerprint(config, join)


def test_a_new_engine_version_is_a_new_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    base = copy_policy_fingerprint(settings())

    monkeypatch.setattr(copy_policy, "COPY_ENGINE_VERSION", "2099-01-01")

    assert copy_policy_fingerprint(settings()) != base


def test_the_stamp_carries_the_app_version_and_the_fingerprint() -> None:
    config = settings(app_version="2026-12-03 abc1234")

    stamp = copy_policy_stamp(config)

    assert stamp.app_version == "2026-12-03 abc1234"
    assert stamp.fingerprint == copy_policy_fingerprint(config)


def test_policy_changes_name_the_engine_then_the_settings() -> None:
    previous = CopyPolicy(
        fingerprint="previous",
        engine_version="2026-11-01",
        settings={"kept": 1, "changed": 2, "removed": 3},
        first_app_version="v1",
    )
    current = CopyPolicy(
        fingerprint="current",
        engine_version="2026-12-03",
        settings={"kept": 1, "changed": 4, "added": 5},
        first_app_version="v2",
    )

    # A setting the previous policy did not record has no earlier value to name.
    assert copy_policy_changes(previous, current) == [
        "engine_version",
        "changed",
        "removed",
        "new_settings",
    ]
    assert copy_policy_changes(current, current) == []


def test_live_constraints_are_explicit_and_never_include_credentials():
    controls = {name for name in Settings.model_fields if name.startswith("live_trading_")}
    assert controls - set(COPY_POLICY_SETTING_NAMES) == {"live_trading_enabled"}


def test_every_policy_input_changes_its_fingerprint():
    config = settings()
    base = copy_policy_fingerprint(config)
    for name in COPY_POLICY_SETTING_NAMES:
        changed = config.model_copy(update={name: "changed-for-test"})
        assert copy_policy_fingerprint(changed) != base, name


def test_sharing_and_waiting_have_independent_policy_histories():
    config = settings()
    assert (
        len(
            {
                copy_policy_fingerprint(
                    config, PaperExperimentRules(share_cross_market=share, wait_for_minimum=wait)
                )
                for share in (False, True)
                for wait in (False, True)
            }
        )
        == 4
    )
