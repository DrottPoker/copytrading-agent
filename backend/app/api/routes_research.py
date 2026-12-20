"""Authenticated dashboard access to research data and preregistered trials."""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import db_session
from app.core.config import Settings, get_settings
from app.db.models import ResearchTrial
from app.services.paper_trading_service import PaperAccountCreateError
from app.services.ranking_study import Row
from app.services.research_timing import timing_report
from app.services.research_trials import dashboard, finish, public, start, unavailable

router = APIRouter(prefix="/research", tags=["research"])
Session = Annotated[AsyncSession, Depends(db_session)]
Config = Annotated[Settings, Depends(get_settings)]


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID = Field(alias="requestId")
    kind: Literal["A", "B", "C24", "C72", "D", "E"]
    loss: Decimal = Field(alias="lossBudgetUsd", gt=0, le=1000, decimal_places=2, max_digits=6)
    confirmed: Literal[True]


@router.get("/timing")
async def copy_timing(session: Session, days: Annotated[int, Query(ge=1, le=30)] = 7) -> Row:
    return await timing_report(session, days)


@router.get("/trials")
async def list_trials(session: Session, settings: Config) -> Row:
    return await dashboard(session, settings)


@router.post("/trials")
async def enroll(payload: Enrollment, session: Session, settings: Config) -> Row:
    if reason := unavailable(settings):
        raise HTTPException(403, reason)
    try:
        async with session.begin():
            trial = await start(session, settings, payload.request_id, payload.kind, payload.loss)
        return public(trial)
    except (ValueError, PaperAccountCreateError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/trials/{identity}/cancel")
async def cancel(identity: UUID, session: Session, settings: Config) -> Row:
    if reason := unavailable(settings):
        raise HTTPException(403, reason)
    async with session.begin():
        trial = await session.scalar(
            select(ResearchTrial)
            .where(ResearchTrial.id == identity)
            .with_for_update(skip_locked=True)
        )
        if not trial:
            raise HTTPException(409, "Unknown trial or observation in progress. Refresh and retry.")
        if trial.status != "running":
            raise HTTPException(409, "This trial already ended")
        await finish(
            session,
            settings,
            trial,
            "cancelled",
            {"verdict": "incomplete", "reasons": ["operator_cancelled"]},
        )
    return public(trial)
