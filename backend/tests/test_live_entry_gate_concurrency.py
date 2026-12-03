from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.db.models import AuditLog, TradingAccount
from app.services import copy_parity
from app.services.copy_parity import ParityGap, current_parity_gaps
from app.services.copy_policy import COPY_ENGINE_VERSION
from app.services.live_reconciliation_service import LiveReconciliationResult
from app.services.live_trading_errors import LiveAccountDeleteError, LiveTradingServiceError
from app.services.live_trading_service import (
    delete_live_trading_account,
    start_live_trading_account,
    stop_live_trading_account,
)
from tests.fakes.live_modules import patch_live


class StartSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commit_count = 0
        self.flush_count = 0

    def add(self, value: Any) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.commit_count += 1

    async def flush(self) -> None:
        self.flush_count += 1


def live_account() -> TradingAccount:
    return TradingAccount(
        key="live_test",
        account_type="live",
        label="Live Test",
        status="enabled",
        network="testnet",
        wallet_address="0x" + "2" * 40,
        lifecycle_version=0,
        realized_pnl_usd=Decimal("0"),
        fee_usd=Decimal("0"),
    )


def make_testnet_settings() -> Settings:
    settings = Settings()
    settings.hyperliquid_network = "testnet"
    return settings


def every_parity_gap() -> list[str]:
    return [gap.key for gap in current_parity_gaps()]


@pytest.mark.asyncio
async def test_start_does_not_overwrite_newer_lifecycle_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = live_account()
    account.status = "disabled"
    session = StartSession()
    lock_count = 0

    @asynccontextmanager
    async def fake_job_lock(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        nonlocal lock_count
        lock_count += 1
        if lock_count == 3:
            account.lifecycle_version += 1
            account.status_reason = "newer_stop_command"
        yield

    async def fake_load_account(*_args: object, **_kwargs: object) -> TradingAccount:
        return account

    async def fake_reconciliation(*_args: object, **_kwargs: object) -> LiveReconciliationResult:
        return LiveReconciliationResult(
            account_key=account.key,
            user_address=account.wallet_address or "",
            status="complete",
        )

    patch_live(monkeypatch, "validate_live_trading_configuration", lambda *_: None)
    patch_live(monkeypatch, "job_lock", fake_job_lock)
    patch_live(monkeypatch, "load_live_account_for_update", fake_load_account)
    patch_live(monkeypatch, "run_live_trading_account_reconciliation", fake_reconciliation)

    with pytest.raises(LiveTradingServiceError, match="lifecycle changed"):
        await start_live_trading_account(
            session,  # type: ignore[arg-type]
            account_key=account.key,
            settings=make_testnet_settings(),
            info_client=object(),  # type: ignore[arg-type]
            actor="admin",
            acknowledged_parity_gaps=every_parity_gap(),
        )

    assert account.status == "disabled"
    assert account.lifecycle_version == 1
    assert account.status_reason == "newer_stop_command"


@pytest.mark.asyncio
async def test_stop_on_disabled_account_advances_lifecycle_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = live_account()
    account.status = "disabled"
    session = StartSession()

    @asynccontextmanager
    async def fake_job_lock(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        yield

    async def fake_load_account(*_args: object, **_kwargs: object) -> TradingAccount:
        return account

    async def fake_cancel(*_args: object, **_kwargs: object) -> int:
        return 0

    async def fake_source_sync(*_args: object, **_kwargs: object) -> int:
        return 0

    patch_live(monkeypatch, "job_lock", fake_job_lock)
    patch_live(monkeypatch, "load_live_account_for_update", fake_load_account)
    patch_live(monkeypatch, "cancel_unsent_live_entries", fake_cancel)
    patch_live(monkeypatch, "synchronize_live_copy_account_source_activity", fake_source_sync)

    stopped = await stop_live_trading_account(
        session,  # type: ignore[arg-type]
        account_key=account.key,
        actor="admin",
    )

    assert stopped.status == "disabled"
    assert stopped.lifecycle_version == 1
    assert stopped.status_reason == "stopped_by_dashboard"


@pytest.mark.asyncio
async def test_start_captures_source_baselines_before_enabling_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = live_account()
    account.status = "disabled"
    session = StartSession()
    lifecycle_calls: list[tuple[str, set[str], str]] = []
    activation_epochs: list[datetime] = []

    @asynccontextmanager
    async def fake_job_lock(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        yield

    async def fake_load_account(*_args: object, **_kwargs: object) -> TradingAccount:
        return account

    async def fake_reconciliation(*_args: object, **_kwargs: object) -> LiveReconciliationResult:
        return LiveReconciliationResult(
            account_key=account.key,
            user_address=account.wallet_address or "",
            status="complete",
        )

    async def no_incomplete_close(*_args: object, **_kwargs: object) -> bool:
        return False

    async def active_sources(*_args: object, **_kwargs: object) -> set[str]:
        return {"0xsource"}

    async def owned_sources(*_args: object, **_kwargs: object) -> set[str]:
        return {"0xretained"}

    async def sync_sources(*_args: object, **kwargs: object) -> int:
        lifecycle_calls.append(("sync", set(kwargs["eligible_source_wallets"]), account.status))
        return 0

    async def no_loss_history(*_args: object, **_kwargs: object) -> None:
        return None

    async def activate_sources(*_args: object, **kwargs: object) -> list[object]:
        lifecycle_calls.append(("activate", set(kwargs["source_wallets"]), account.status))
        assert kwargs["entry_eligible_source_wallets"] == {"0xsource"}
        activation_epochs.append(kwargs["now"])
        return []

    patch_live(monkeypatch, "validate_live_trading_configuration", lambda *_: None)
    patch_live(monkeypatch, "validate_live_account_can_start", lambda *_args, **_kwargs: None)
    patch_live(monkeypatch, "job_lock", fake_job_lock)
    patch_live(monkeypatch, "load_live_account_for_update", fake_load_account)
    patch_live(monkeypatch, "run_live_trading_account_reconciliation", fake_reconciliation)
    patch_live(monkeypatch, "live_account_has_incomplete_close_operation", no_incomplete_close)
    patch_live(monkeypatch, "live_account_loss_state", no_loss_history)
    patch_live(monkeypatch, "load_active_live_copy_source_wallets", active_sources)
    patch_live(monkeypatch, "load_owned_live_copy_source_wallets", owned_sources)
    patch_live(monkeypatch, "synchronize_live_copy_account_source_activity", sync_sources)
    patch_live(monkeypatch, "activate_live_copy_account_sources", activate_sources)

    started = await start_live_trading_account(
        session,  # type: ignore[arg-type]
        account_key=account.key,
        settings=make_testnet_settings(),
        info_client=object(),  # type: ignore[arg-type]
        actor="admin",
        acknowledged_parity_gaps=every_parity_gap(),
    )

    assert lifecycle_calls == [
        ("sync", {"0xsource"}, "disabled"),
        ("activate", {"0xsource", "0xretained"}, "disabled"),
    ]
    assert started.status == "enabled"
    assert activation_epochs == [started.status_changed_at]
    (audit,) = [row for row in session.added if isinstance(row, AuditLog)]
    assert audit.action == "live_account.start"
    assert audit.payload is not None
    assert audit.payload["acknowledgedParityGaps"] == every_parity_gap()
    assert audit.payload["copyEngineVersion"] == COPY_ENGINE_VERSION


@pytest.mark.asyncio
async def test_start_refuses_until_every_difference_from_paper_is_acknowledged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gaps = (
        ParityGap(key="first", title="First gap", detail="", since_engine_version="v"),
        ParityGap(key="second", title="Second gap", detail="", since_engine_version="v"),
    )
    reconciled: list[str] = []

    async def tracking_reconciliation(*_args: object, **_kwargs: object) -> None:
        reconciled.append("reconciled")

    monkeypatch.setattr(copy_parity, "PARITY_GAPS", gaps)
    monkeypatch.setattr(copy_parity, "PARITY_REVIEWED_ENGINE_VERSION", COPY_ENGINE_VERSION)
    patch_live(monkeypatch, "validate_live_trading_configuration", lambda *_: None)
    patch_live(monkeypatch, "run_live_trading_account_reconciliation", tracking_reconciliation)

    with pytest.raises(LiveTradingServiceError) as refused:
        await start_live_trading_account(
            StartSession(),  # type: ignore[arg-type]
            account_key="live_test",
            settings=make_testnet_settings(),
            info_client=object(),  # type: ignore[arg-type]
            actor="admin",
            acknowledged_parity_gaps=["first"],
        )

    assert refused.value.status_code == 409
    assert "Second gap" in refused.value.detail
    assert "First gap" not in refused.value.detail
    # Nothing reaches the exchange before the operator accepts the differences.
    assert reconciled == []


@pytest.mark.asyncio
async def test_archive_reconciles_before_trusting_flat_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = live_account()
    account.status = "disabled"
    account.last_reconciled_at = datetime.now(UTC)
    account.config_payload = {
        "lastReconciliation": {
            "status": "complete",
            "unifiedAvailableUsd": "100",
        }
    }
    session = StartSession()
    reconciliation_called = False

    @asynccontextmanager
    async def fake_job_lock(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        yield

    async def fake_load_account(*_args: object, **_kwargs: object) -> TradingAccount:
        return account

    async def fake_reconciliation(*_args: object, **_kwargs: object) -> LiveReconciliationResult:
        nonlocal reconciliation_called
        reconciliation_called = True
        account.status = "exit_only"
        account.lifecycle_version += 1
        account.status_reason = "external_exposure_detected"
        return LiveReconciliationResult(
            account_key=account.key,
            user_address=account.wallet_address or "",
            status="complete",
            open_positions=1,
        )

    patch_live(monkeypatch, "job_lock", fake_job_lock)
    patch_live(monkeypatch, "load_live_account_for_update", fake_load_account)
    patch_live(monkeypatch, "run_live_trading_account_reconciliation", fake_reconciliation)

    with pytest.raises(LiveAccountDeleteError, match="Disable the live account"):
        await delete_live_trading_account(
            session,  # type: ignore[arg-type]
            account_key=account.key,
            settings=make_testnet_settings(),
            info_client=object(),  # type: ignore[arg-type]
            actor="admin",
        )

    assert reconciliation_called is True
    assert account.archived_at is None
    assert account.status == "exit_only"
