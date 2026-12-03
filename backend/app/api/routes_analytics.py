from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import db_session
from app.core.config import Settings, get_settings
from app.schemas.analytics import (
    AnalyticsDiscoverySourceRow,
    AnalyticsPeriod,
    AnalyticsResponse,
)
from app.services.analytics_service import (
    DEFAULT_ANALYTICS_PERIOD,
    get_analytics,
    load_discovery_sources,
)

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("", response_model=AnalyticsResponse)
async def get_analytics_route(
    session: Annotated[AsyncSession, Depends(db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    account: Annotated[str | None, Query(max_length=200)] = None,
    period: Annotated[AnalyticsPeriod, Query()] = DEFAULT_ANALYTICS_PERIOD,
) -> AnalyticsResponse:
    return await get_analytics(session, settings=settings, account_key=account, period=period)


@router.get("/discovery-sources", response_model=list[AnalyticsDiscoverySourceRow])
async def get_discovery_sources_route(
    session: Annotated[AsyncSession, Depends(db_session)],
) -> list[AnalyticsDiscoverySourceRow]:
    return await load_discovery_sources(session)
