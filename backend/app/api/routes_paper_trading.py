from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import db_session
from app.core.config import Settings, get_settings
from app.integrations.hyperliquid_client import HyperliquidClient
from app.schemas.paper_trading import (
    PaperAccountPerformanceResponse,
    PaperSummaryView,
    PaperTradingAccountCreateRequest,
    PaperTradingSummaryResponse,
)
from app.services.paper_experiments import PaperExperimentRules
from app.services.paper_trading_service import (
    PaperAccountControlError,
    PaperAccountCreateError,
    PaperAccountDeleteError,
    PaperAccountPerformanceNotFoundError,
    PaperAccountResetError,
    PaperPositionCloseError,
    close_paper_account_positions_manually,
    close_paper_position_manually,
    close_paper_source_positions_manually,
    create_paper_trading_account,
    delete_paper_trading_account,
    get_paper_account_performance,
    get_paper_trading_summary,
    paper_close_failures_detail,
    reset_paper_trading_account_balance,
    set_paper_trading_account_enabled,
)
from app.services.research_quality import quality_report

router = APIRouter(prefix="/paper-trading", tags=["paper-trading"])


@router.get("", response_model=PaperTradingSummaryResponse)
async def get_paper_trading_route(
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    recent_fill_limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    include_market_prices: Annotated[bool, Query()] = True,
    refresh_allocations: Annotated[bool, Query()] = False,
    view: Annotated[PaperSummaryView, Query()] = "full",
    account: Annotated[str | None, Query(max_length=200)] = None,
) -> PaperTradingSummaryResponse:
    return await get_paper_trading_summary(
        session,
        settings=settings,
        recent_fill_limit=recent_fill_limit,
        include_market_prices=include_market_prices,
        refresh_allocations=refresh_allocations,
        view=view,
        account_key=account,
    )


@router.get(
    "/accounts/{account_key}/performance",
    response_model=PaperAccountPerformanceResponse,
)
async def get_paper_account_performance_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    closed_trade_limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> PaperAccountPerformanceResponse:
    try:
        return await get_paper_account_performance(
            session,
            account_key=account_key,
            settings=settings,
            closed_trade_limit=closed_trade_limit,
        )
    except PaperAccountPerformanceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/accounts", response_model=PaperTradingSummaryResponse)
async def create_paper_account_route(
    payload: PaperTradingAccountCreateRequest,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    try:
        await create_paper_trading_account(
            session,
            account_type=payload.account_type,
            starting_balance_usd=payload.starting_balance_usd,
            settings=settings,
            experiment=(
                PaperExperimentRules(
                    share_cross_market=payload.experiment.share_cross_market,
                    wait_for_minimum=payload.experiment.wait_for_minimum,
                    join_preexisting_on_add=payload.experiment.join_preexisting_on_add,
                    retained_source_max_hold_hours=(
                        payload.experiment.retained_source_max_hold_hours
                    ),
                    min_source_hold_hours=payload.experiment.min_source_hold_hours,
                )
                if payload.experiment is not None
                else None
            ),
        )
        await session.commit()
    except PaperAccountCreateError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async with HyperliquidClient(settings) as client:
        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.delete("/accounts/{account_key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_paper_account_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    try:
        await delete_paper_trading_account(
            session,
            account_key=account_key,
            settings=settings,
        )
        await session.commit()
    except PaperAccountDeleteError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/positions/{position_id}/close", response_model=PaperTradingSummaryResponse)
async def close_paper_position_route(
    position_id: UUID,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    async with HyperliquidClient(settings) as client:
        try:
            result = await close_paper_position_manually(
                session,
                position_id=position_id,
                settings=settings,
                client=client,
            )
            await session.commit()
            if result.pending_closes:
                raise HTTPException(
                    status_code=409, detail="Close pending. Remaining quantity will be retried."
                )
        except PaperPositionCloseError as exc:
            await session.rollback()
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.post("/sources/{source_wallet}/close", response_model=PaperTradingSummaryResponse)
async def close_paper_source_positions_route(
    source_wallet: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    async with HyperliquidClient(settings) as client:
        try:
            result = await close_paper_source_positions_manually(
                session,
                source_wallet=source_wallet,
                settings=settings,
                client=client,
            )
            await session.commit()
            if result.pending_closes:
                raise HTTPException(
                    status_code=409, detail="Close pending. Remaining quantity will be retried."
                )
        except PaperPositionCloseError as exc:
            await session.rollback()
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.post("/accounts/{account_key}/reset", response_model=PaperTradingSummaryResponse)
async def reset_paper_account_balance_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    try:
        await reset_paper_trading_account_balance(
            session,
            account_key=account_key,
            settings=settings,
        )
        await session.commit()
    except PaperAccountResetError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async with HyperliquidClient(settings) as client:
        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.post("/accounts/{account_key}/start", response_model=PaperTradingSummaryResponse)
async def start_paper_account_trading_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    try:
        await set_paper_trading_account_enabled(
            session,
            account_key=account_key,
            enabled=True,
            settings=settings,
        )
        await session.commit()
    except PaperAccountControlError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async with HyperliquidClient(settings) as client:
        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.post("/accounts/{account_key}/stop", response_model=PaperTradingSummaryResponse)
async def stop_paper_account_trading_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    try:
        await set_paper_trading_account_enabled(
            session,
            account_key=account_key,
            enabled=False,
            settings=settings,
        )
        await session.commit()
    except PaperAccountControlError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async with HyperliquidClient(settings) as client:
        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.post(
    "/accounts/{account_key}/close-all-and-stop",
    response_model=PaperTradingSummaryResponse,
)
async def close_all_and_stop_paper_account_trading_route(
    account_key: str,
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PaperTradingSummaryResponse:
    try:
        await set_paper_trading_account_enabled(
            session,
            account_key=account_key,
            enabled=False,
            settings=settings,
        )
        await session.commit()
    except PaperAccountControlError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async with HyperliquidClient(settings) as client:
        # Each position closes in its own transaction; one that fails leaves the rest closed.
        close_result = await close_paper_account_positions_manually(
            session,
            account_key=account_key,
            settings=settings,
            client=client,
        )
        if close_result.failures:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Account trading was stopped, but not every position closed. "
                    f"{paper_close_failures_detail(close_result)}"
                ),
            )

        return await get_paper_trading_summary(
            session,
            settings=settings,
            client=client,
            refresh_allocations=True,
        )


@router.get("/quality")
async def paper_quality(
    session: Annotated[AsyncSession, Depends(db_session)],
    days: Annotated[int, Query(ge=1, le=30)] = 7,
    left: str | None = None,
    right: str | None = None,
) -> dict[str, object]:
    async with session.begin():
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        try:
            return await quality_report(session, days, left, right)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
