from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, load_app_config
from app.services.trading_core import copy_allocation_pct

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def _clear_live_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "HYPERLIQUID_NETWORK",
        "HYPERLIQUID_PRIVATE_KEY",
        "HYPERLIQUID_WALLET_ADDRESS",
        "LIVE_TRADING_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "test-dashboard-password")


def test_live_trading_config_is_loaded_from_dedicated_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.hyperliquid_network == "mainnet"
    assert settings.live_trading_enabled is False
    assert settings.live_trading_capital_mode == "unified"
    assert settings.live_trading_limit_slippage_bps == Decimal("20")
    assert settings.live_trading_min_order_notional_usd == Decimal("10")
    assert settings.live_trading_min_order_notional_buffer_usd == Decimal("0.1")
    assert settings.live_trading_max_daily_loss_pct == Decimal("0.1")
    assert settings.live_trading_max_weekly_loss_pct == Decimal("0.2")
    assert settings.live_trading_max_drawdown_pct == Decimal("0.25")
    assert settings.live_trading_max_source_loss_pct == Decimal("0.05")
    assert settings.live_trading_max_orders_per_minute == 50
    assert settings.live_trading_reduce_only_when_stopped is True
    assert settings.live_trading_reconciliation_enabled is True
    assert settings.live_trading_reconciliation_interval_seconds == 30
    assert settings.live_trading_reconciliation_lookback_minutes == 120
    assert settings.live_trading_reconciliation_max_snapshot_age_seconds == 90
    assert settings.live_trading_entry_intent_ttl_seconds == 30


def test_repository_defaults_start_without_live_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)

    settings = Settings(_env_file=None, **load_app_config())

    assert settings.live_trading_enabled is False
    assert settings.hyperliquid_private_key is None
    assert settings.hyperliquid_wallet_address is None


def test_app_config_owns_worker_ops_and_backup_status_settings() -> None:
    config = load_app_config()

    assert config["worker_heartbeat_interval_seconds"] == 60
    assert config["worker_capability_lease_ttl_seconds"] == 90
    assert config["realtime_execution_queue_size"] == 1000
    assert config["hyperliquid_info_weight_per_minute"] == 550
    assert config["ops_disk_path"] == "/"
    assert config["backup_status_enabled"] is True
    assert config["backup_status_directory"] == "/app/backups/postgres"
    assert config["backup_status_stale_seconds"] == 129600
    assert config["dashboard_auth_enabled"] is True


def test_env_example_contains_only_deployment_specific_values() -> None:
    allowed_keys = {
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "DATABASE_URL",
        "DATABASE_URL_DIRECT",
        "REDIS_URL",
        "HYPERLIQUID_PRIVATE_KEY",
        "HYPERLIQUID_WALLET_ADDRESS",
        "LIVE_TRADING_ENABLED",
        "DASHBOARD_AUTH_USERNAME",
        "DASHBOARD_AUTH_PASSWORD",
        "DASHBOARD_DOMAIN",
    }
    configured_keys: set[str] = set()
    for raw_line in (REPOSITORY_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        candidate = raw_line.strip()
        if candidate.startswith("# "):
            candidate = candidate[2:].strip()
        if not candidate or "=" not in candidate:
            continue
        configured_keys.add(candidate.split("=", 1)[0].strip())

    assert configured_keys == allowed_keys


def _clear_dashboard_auth_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    # Environment values take precedence over init kwargs, so CI variables must not leak in.
    for key in (
        "APP_ENV",
        "DASHBOARD_AUTH_ENABLED",
        "DASHBOARD_AUTH_USERNAME",
        "DASHBOARD_AUTH_PASSWORD",
        "LIVE_TRADING_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)


def test_production_dashboard_auth_requires_configured_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_dashboard_auth_env_overrides(monkeypatch)

    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "12345678")
    settings = Settings(_env_file=None, app_env="production")
    assert settings.dashboard_auth_password == "12345678"

    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "1234567")
    with pytest.raises(
        ValueError,
        match="DASHBOARD_AUTH_PASSWORD must contain at least 8 characters in production",
    ):
        Settings(_env_file=None, app_env="production")

    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "12345678")
    monkeypatch.setenv("DASHBOARD_AUTH_USERNAME", " ")
    with pytest.raises(ValueError, match="DASHBOARD_AUTH_USERNAME must not be empty"):
        Settings(_env_file=None, app_env="production")

    monkeypatch.setenv("DASHBOARD_AUTH_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "change-me")
    with pytest.raises(
        ValueError,
        match="DASHBOARD_AUTH_PASSWORD must be changed before production startup",
    ):
        Settings(_env_file=None, app_env="production")

    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "12345678")
    monkeypatch.setenv("DASHBOARD_AUTH_ENABLED", "false")
    with pytest.raises(ValueError, match="DASHBOARD_AUTH_ENABLED=false is not allowed"):
        Settings(_env_file=None, app_env="production")


def test_development_dashboard_auth_accepts_short_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_dashboard_auth_env_overrides(monkeypatch)
    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "dev")

    settings = Settings(_env_file=None, app_env="development")

    assert settings.dashboard_auth_password == "dev"


def test_app_config_loads_wallet_pool_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.wallet_pool_page_limit == 300


def test_shared_trading_config_is_loaded_from_dedicated_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()

    assert config["trading_copy_top_wallet_count"] == 10
    assert Decimal(str(config["trading_copy_max_total_allocation_pct"])) == Decimal("1.0")
    assert Decimal(str(config["trading_copy_max_source_exposure_multiple"])) == Decimal("3")
    assert Decimal(str(config["trading_copy_max_total_exposure_multiple"])) == Decimal("3")
    assert Decimal(str(config["trading_copy_max_net_exposure_multiple"])) == Decimal("1.5")
    assert Decimal(str(config["trading_copy_max_coin_exposure_multiple"])) == Decimal("0.5")
    assert Decimal(str(config["trading_copy_min_order_notional_usd"])) == Decimal("10")
    assert Decimal(str(config["trading_copy_min_order_round_up_ratio"])) == Decimal("0.5")
    assert config["trading_copy_max_entry_age_seconds"] == 20
    assert Decimal(str(config["trading_copy_max_price_drift_bps"])) == Decimal("30")
    assert config["trading_copy_use_live_mid_price"] is True
    assert config["trading_copy_market_price_cache_enabled"] is True
    assert config["trading_copy_market_price_cache_stale_seconds"] == 2
    assert config["trading_copy_market_price_cache_refresh_seconds"] == 1
    assert config["trading_copy_market_price_cache_dexes"] == []
    assert config["trading_copy_source_state_cache_max_age_seconds"] == 15
    assert config["trading_copy_source_state_refresh_seconds"] == 5
    assert config["trading_copy_exit_watch_seconds"] == 5
    assert config["trading_copy_exit_watch_max_budget_share"] == 0.25
    assert "paper_copy_top_wallet_count" not in config
    assert "paper_copy_max_total_allocation_pct" not in config
    assert "paper_copy_min_order_notional_usd" not in config
    assert "paper_copy_max_entry_age_seconds" not in config


def test_prune_config_loads_low_score_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.wallet_prune_low_score_min_closed_trades == 40
    # Just above the copy minimum of 50: prune clears the bottom, the copy
    # ranking picks the top.
    assert settings.wallet_prune_low_score_threshold == Decimal("55")
    assert settings.wallet_prune_low_score_threshold > settings.trading_copy_min_source_score
    assert settings.wallet_prune_low_score_operator == "lt"


def test_scoring_config_bounds_live_current_drawdown_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.scoring_current_drawdown_enabled is True
    assert settings.scoring_current_drawdown_concurrency == 8
    assert settings.scoring_current_drawdown_run_timeout_seconds == 300
    assert settings.scoring_current_drawdown_user_abstraction_refresh_hours == 24


def test_discovery_config_rechecks_leaderboard_subaccounts_daily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.discovery_import_subaccounts_enabled is True
    assert settings.discovery_import_subaccounts_recheck_hours == 24


def test_discovery_config_screens_the_leaderboard_and_retries_rejections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert "hyperliquid_leaderboard_screen" in settings.discovery_default_sources
    assert settings.discovery_import_source_limits["hyperliquid_leaderboard_screen"] == 150
    assert settings.discovery_import_source_limits["hyperdash_cohorts"] == 300
    assert settings.discovery_import_retry_rejected_after_days == 14
    assert settings.discovery_hyperliquid_screen_min_account_value_usd == Decimal("5000")
    assert settings.discovery_hyperliquid_screen_max_account_value_usd == Decimal("2000000")
    assert settings.discovery_hyperliquid_screen_require_positive_week_pnl is True


def test_discovery_config_reads_only_the_sources_that_give_lasting_wallets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    settings = Settings(_env_file=None, **load_app_config())

    assert settings.discovery_default_sources == [
        "hyperliquid_leaderboard_screen",
        "hyperliquid_builder_fills",
        "hyperliquid_vault_leaders_week",
        "hyperliquid_vault_leaders",
        "hyperdash_tagged",
        "hyperdash_cohorts",
        "hyperdash_cohorts_very_profitable",
        "hyperdash_cohorts_extremely_profitable",
        "hyperdash_copytrading",
    ]
    assert settings.discovery_hyperliquid_screen_min_all_time_to_month_pnl_ratio == Decimal("0.9")
    assert len(settings.discovery_hyperliquid_builder_fills_builders) == 10
    assert settings.discovery_hyperliquid_builder_fills_days == 30
    assert settings.discovery_hyperliquid_builder_fills_min_net_pnl_usd == Decimal("1000")
    assert settings.discovery_import_source_limits["hyperliquid_builder_fills"] == 300
    # Read once a day: every fourth import, with room for a run that starts early.
    assert settings.discovery_import_source_min_interval_hours == {"hyperliquid_builder_fills": 20}


def test_leaderboard_screen_bounds_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="discovery_hyperliquid_screen_min_month_roi"):
        Settings(
            _env_file=None,
            discovery_hyperliquid_screen_min_month_roi=Decimal("2"),
            discovery_hyperliquid_screen_max_month_roi=Decimal("1"),
        )


def test_underwater_add_penalty_must_start_below_its_full_ratio() -> None:
    with pytest.raises(ValueError, match="scoring_risk_underwater_add_penalty_start_ratio"):
        Settings(
            _env_file=None,
            scoring_risk_underwater_add_penalty_start_ratio=Decimal("0.6"),
            scoring_risk_underwater_add_full_penalty_ratio=Decimal("0.6"),
        )


def test_strategy_scoring_config_is_loaded_from_files(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert settings.scoring_min_trades == 20
    assert settings.scoring_equity_enabled is True
    assert settings.scoring_equity_refresh_hours == 6
    assert settings.scoring_equity_max_wallets_per_run == 60
    assert settings.scoring_profitability_weight_equity_return == Decimal("0.5")
    assert settings.scoring_profitability_equity_return_full_score_at == Decimal("0.3")
    assert settings.scoring_profitability_roi_full_score_at == Decimal("0.02")
    assert settings.scoring_consistency_profit_distribution_full_score_ratio == Decimal("0.5")
    assert settings.scoring_risk_loss_ratio_penalty_max == Decimal("25")
    assert settings.scoring_risk_losing_trade_rate_penalty_per_ratio == Decimal("10")
    assert settings.scoring_risk_equity_drawdown_full_penalty_ratio == Decimal("0.4")
    assert settings.scoring_risk_underwater_add_penalty_start_ratio == Decimal("0.2")
    assert settings.scoring_risk_underwater_add_full_penalty_ratio == Decimal("0.6")
    assert settings.scoring_risk_underwater_add_penalty_max == Decimal("35")
    assert settings.scoring_copyability_reference_equity_usd == Decimal("1000")
    assert settings.scoring_copyability_small_copy_min_ratio == Decimal("0.5")
    assert settings.scoring_copyability_cost_coverage_min_ratio == Decimal("1.5")
    assert settings.scoring_copyability_cost_coverage_retain_ratio == Decimal("1.2")
    assert settings.scoring_copyability_cost_coverage_max_score == Decimal("45")
    assert settings.scoring_copyability_cost_coverage_slippage_bps == Decimal("5")
    assert settings.scoring_shrinkage_full_credibility_trades == 40
    assert settings.discovery_quality_min_closed_trades == 20
    assert settings.discovery_quality_max_drawdown_pct == Decimal("0.4")
    assert settings.discovery_promotion_readmit_archived_after_days == 30
    assert settings.discovery_promotion_readmit_recheck_hours == 24
    assert settings.wallet_prune_min_closed_trades == 20
    assert settings.wallet_prune_max_drawdown_pct == Decimal("0.5")


def test_paper_market_simulation_config_is_loaded_from_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    settings = Settings(_env_file=None, **load_app_config())

    assert settings.paper_copy_order_book_fills is True
    assert settings.paper_copy_funding_enabled is True
    assert settings.paper_copy_liquidation_enabled is True
    assert settings.paper_copy_loss_limits_enabled is True
    assert settings.paper_copy_risk_check_seconds == 15
    assert settings.paper_copy_equity_snapshot_seconds == 300


def test_paper_config_does_not_seed_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_live_env_overrides(monkeypatch)
    config = load_app_config()
    settings = Settings(_env_file=None, **config)

    assert "paper_copy_accounts" not in config
    assert settings.paper_copy_accounts == []
    assert settings.paper_copy_recovery_interval_seconds == 15
    assert settings.realtime_subscription_refresh_seconds == 15


def test_source_state_refresh_must_be_shorter_than_the_cache_age() -> None:
    with pytest.raises(ValueError, match="trading_copy_source_state_refresh_seconds"):
        Settings(
            _env_file=None,
            trading_copy_source_state_cache_max_age_seconds=5,
            trading_copy_source_state_refresh_seconds=5,
        )

    disabled = Settings(
        _env_file=None,
        trading_copy_source_state_cache_max_age_seconds=0,
        trading_copy_source_state_refresh_seconds=5,
    )
    assert disabled.trading_copy_source_state_cache_max_age_seconds == 0


def test_each_of_the_ten_copied_sources_gets_ten_percent() -> None:
    settings = Settings(_env_file=None)

    assert settings.trading_copy_top_wallet_count == 10
    assert copy_allocation_pct(settings) == Decimal("0.1")


def test_allocation_budget_cannot_exceed_the_total_exposure_cap() -> None:
    with pytest.raises(ValidationError, match="must not exceed"):
        Settings(
            _env_file=None,
            trading_copy_max_total_allocation_pct=Decimal("4"),
            trading_copy_max_total_exposure_multiple=Decimal("3"),
        )


def test_app_config_shares_the_hyperliquid_budget_between_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    settings = Settings(_env_file=None, **load_app_config())

    assert settings.hyperliquid_info_shared_budget_enabled is True
    assert settings.hyperliquid_info_shared_weight_per_minute == 1100
    assert settings.hyperliquid_info_shared_burst_weight == 275
    assert settings.hyperliquid_info_execution_reserve_weight == 120
    assert settings.hyperliquid_info_weight_per_minute == 550


def test_shared_burst_must_fit_the_reserve_and_the_heaviest_request() -> None:
    with pytest.raises(ValueError, match="hyperliquid_info_shared_burst_weight"):
        Settings(
            _env_file=None,
            hyperliquid_info_shared_burst_weight=150,
            hyperliquid_info_execution_reserve_weight=60,
        )


def test_pool_reimport_runs_an_hour_after_the_previous_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_live_env_overrides(monkeypatch)
    settings = Settings(_env_file=None, **load_app_config())

    assert settings.pool_fill_import_interval_seconds == 3600
    assert settings.pool_fill_import_min_wallet_interval_seconds == 1800


@pytest.mark.parametrize(("pool_import", "expected"), [(True, 3600), (False, 600)])
def test_the_scoring_round_follows_the_pool_import_while_it_runs(
    pool_import: bool, expected: int
) -> None:
    settings = Settings(
        _env_file=None,
        pool_fill_import_enabled=pool_import,
        pool_fill_import_interval_seconds=3600,
        scoring_interval_seconds=600,
    )

    assert settings.scoring_round_interval_seconds == expected


@pytest.mark.parametrize(
    ("app_env", "domain", "expected"),
    [
        ("production", ":80", True),
        ("production", " :8080 ", True),
        ("production", "http://dashboard.example.com", True),
        ("production", "dashboard.example.com", False),
        ("production", "https://dashboard.example.com", False),
        # Unknown outside Compose, and local development is always plain HTTP.
        ("production", None, False),
        ("development", ":80", False),
    ],
)
def test_plain_http_dashboard_is_detected_in_production(
    monkeypatch: pytest.MonkeyPatch,
    app_env: str,
    domain: str | None,
    expected: bool,
) -> None:
    # Environment variables win over arguments, so set what the test depends on there.
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DASHBOARD_AUTH_ENABLED", "true")
    monkeypatch.setenv("DASHBOARD_AUTH_PASSWORD", "a-long-private-password")
    monkeypatch.delenv("DASHBOARD_DOMAIN", raising=False)
    settings = Settings(_env_file=None, dashboard_domain=domain)

    assert settings.dashboard_served_over_plain_http is expected
