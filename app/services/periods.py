"""Closing a month (TZ §3.4): documents dated in a closed month can no longer be changed."""

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ClosedPeriod
from app.services.clock import now_utc


def month_start(d: date) -> date:
    return d.replace(day=1)


async def is_closed(session: AsyncSession, d: date) -> bool:
    return await session.get(ClosedPeriod, month_start(d)) is not None


async def close_month(session: AsyncSession, month: date, by: str) -> bool:
    """False if it was already closed."""
    m = month_start(month)
    if await session.get(ClosedPeriod, m) is not None:
        return False
    session.add(ClosedPeriod(month=m, closed_by=by, closed_at=now_utc()))
    await session.commit()
    return True


async def reopen_month(session: AsyncSession, month: date) -> bool:
    row = await session.get(ClosedPeriod, month_start(month))
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


async def closed_months(session: AsyncSession) -> list[ClosedPeriod]:
    return list((await session.scalars(select(ClosedPeriod).order_by(ClosedPeriod.month.desc()))).all())
