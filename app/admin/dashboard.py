"""Admin panel home page (TZ §5.2): sales today / this month, money received, client debts,
invoices without a signed ESF, top-5 clients and products, chart for 7 days / month / quarter."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Sale, SaleItem
from app.services import analytics, ledger
from app.services.clock import today_local
from app.services.sales import sale_totals
from app.services.vat import Amounts

RECENT = 6
PERIODS = ("7", "month", "quarter")


@dataclass
class Bar:
    label: str
    total: Decimal
    height: int  # 0..100, % of the best bar
    is_current: bool


async def _amounts(session: AsyncSession, d_from: date, d_to: date) -> Amounts:
    t = await analytics.by_period(session, analytics.Filters(d_from, d_to, group="month"), None)
    return Amounts(*t.totals[1:4]) if t.totals else Amounts()


async def _bars(session: AsyncSession, period: str, today: date) -> list[Bar]:
    if period == "quarter":  # 13 weeks
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=12)
        buckets = [(start + timedelta(weeks=i), start + timedelta(weeks=i, days=6)) for i in range(13)]
    else:
        days = 7 if period == "7" else 30
        buckets = [(today - timedelta(days=days - 1 - i),) * 2 for i in range(days)]
    per_day = await analytics.period_totals(session, analytics.Filters(buckets[0][0], today, group="day"))
    out = []
    for a, b in buckets:
        total = sum((v.total for k, v in per_day.items() if a.isoformat() <= k <= b.isoformat()), Decimal(0))
        label = a.strftime("%d.%m")
        out.append(Bar(label, total, 0, a <= today <= b))
    best = max((x.total for x in out), default=Decimal(0))
    for x in out:
        x.height = int(x.total * 100 / best) if best > 0 else 0
    return out


async def dashboard_data(session: AsyncSession, period: str = "7") -> dict:
    today = today_local()
    month = today.replace(day=1)
    period = period if period in PERIODS else "7"

    debts = await ledger.debts(session, today)
    unsigned = await session.scalar(
        select(func.count(Sale.id)).where(Sale.is_deleted.is_(False), Sale.esf_status != "signed")
    )
    f_month = analytics.Filters(month, today)
    top_clients = sorted((await analytics.by_client(session, f_month, None)).rows, key=lambda r: -r[4])[:5]
    top_products = sorted((await analytics.by_product(session, f_month, None)).rows, key=lambda r: -r[5])[:5]
    recent = (
        await session.scalars(
            select(Sale)
            .where(Sale.is_deleted.is_(False))
            .options(selectinload(Sale.items).selectinload(SaleItem.product), selectinload(Sale.client))
            .order_by(Sale.number.desc())
            .limit(RECENT)
        )
    ).all()
    return {
        "today": today,
        "period": period,
        "periods": PERIODS,
        "sales_today": await _amounts(session, today, today),
        "sales_month": await _amounts(session, month, today),
        "received_today": await ledger.received(session, today, today),
        "received_month": await ledger.received(session, month, today),
        "debt": sum((r.debt for r in debts), Decimal(0)),
        "overdue": sum((r.overdue for r in debts), Decimal(0)),
        "unsigned": int(unsigned or 0),
        "top_clients": [(r[0], r[4]) for r in top_clients],
        "top_products": [(r[0], r[5]) for r in top_products],
        "bars": await _bars(session, period, today),
        "recent": [(s, sale_totals(s).total) for s in recent],
    }
