"""Returns and corrections (TZ §4.4): always tied to the original invoice; quantity cannot exceed
what was shipped minus what was already returned; reduce sales and the client's debt.
For an invoice with a signed ESF a corrective ESF is needed (flag + its status)."""

from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import RETURN_REASONS, Return, ReturnItem, Sale, SaleItem
from app.services import history, periods
from app.services.clock import now_utc, today_local
from app.services.sales import SaleError, item_amounts, next_number
from app.services.vat import QTY_Q, Amounts, part_amounts, sum_amounts


async def returned_qty(session: AsyncSession, sale_id: int) -> dict[int, Decimal]:
    """sale_item_id -> quantity already returned."""
    return {k: v[0] for k, v in (await _returned_lines(session, sale_id)).items()}


async def _returned_lines(session: AsyncSession, sale_id: int) -> dict[int, tuple[Decimal, Amounts]]:
    """sale_item_id -> (qty, sums) already returned."""
    rows = await session.execute(
        select(
            ReturnItem.sale_item_id,
            func.sum(ReturnItem.qty),
            func.sum(ReturnItem.sum_ex),
            func.sum(ReturnItem.vat_sum),
            func.sum(ReturnItem.total),
        )
        .join(Return)
        .where(Return.sale_id == sale_id)
        .group_by(ReturnItem.sale_item_id)
    )
    return {r[0]: (Decimal(r[1] or 0), Amounts(Decimal(r[2]), Decimal(r[3]), Decimal(r[4]))) for r in rows.all()}


async def create_return(
    session: AsyncSession,
    sale: Sale,
    *,
    lines: dict[int, Decimal],
    reason: str,
    by: str,
    day: date | None = None,
    comment: str | None = None,
) -> Return:
    """`lines`: {sale_item_id: qty to return}."""
    if reason not in RETURN_REASONS:
        raise ValueError(reason)
    if sale.is_deleted:
        raise SaleError("lock.deleted")
    day = day or today_local()
    if day < sale.sale_date:
        raise SaleError("ret.before_sale")
    if await periods.is_closed(session, day):
        raise SaleError("lock.closed_period")
    items = {i.id: i for i in sale.items}
    done = await _returned_lines(session, sale.id)
    ret = Return(
        number=await next_number(session, "return"),
        date=day,
        sale_id=sale.id,
        client_id=sale.client_id,
        reason=reason,
        comment=(comment or "").strip() or None,
        needs_corrective_esf=sale.esf_status == "signed",
        corrective_esf_status="not_issued" if sale.esf_status == "signed" else None,
        created_by=by,
        created_at=now_utc(),
    )
    for item_id, qty in lines.items():
        qty = Decimal(qty).quantize(QTY_Q)
        if qty == 0:
            continue
        item = items.get(item_id)
        if item is None:
            raise SaleError("stale")
        prev_qty, prev_sums = done.get(item_id, (Decimal(0), Amounts()))
        left = item.qty - prev_qty
        if qty < 0 or qty > left:
            raise SaleError("ret.too_much", name=item.product.name, left=format(left.normalize(), "f"))
        # the share of what is left of the line after earlier returns: returning everything
        # gives back exactly the line sums
        a = part_amounts(item_amounts(item) - prev_sums, left, qty)
        ret.items.append(ReturnItem(sale_item_id=item_id, qty=qty, sum_ex=a.ex, vat_sum=a.vat, total=a.total))
    if not ret.items:
        raise SaleError("ret.empty")
    session.add(ret)
    await session.flush()
    history.log(session, sale.id, by, "return", note=f"№{ret.number}")
    from app.services.ledger import reallocate_client

    await reallocate_client(session, sale.client_id)
    await session.commit()
    return await get_return(session, ret.id)


async def get_return(session: AsyncSession, return_id: int) -> Return | None:
    return await session.scalar(
        select(Return)
        .where(Return.id == return_id)
        .options(
            selectinload(Return.items).selectinload(ReturnItem.sale_item).selectinload(SaleItem.product),
            selectinload(Return.sale),
            selectinload(Return.client),
        )
        .execution_options(populate_existing=True)
    )


def return_totals(ret: Return) -> Amounts:
    return sum_amounts(Amounts(i.sum_ex, i.vat_sum, i.total) for i in ret.items)


async def returns_between(session: AsyncSession, date_from: date, date_to: date) -> list[Return]:
    stmt = (
        select(Return)
        .where(Return.date >= date_from, Return.date <= date_to)
        .options(
            selectinload(Return.items).selectinload(ReturnItem.sale_item).selectinload(SaleItem.product),
            selectinload(Return.client),
            selectinload(Return.sale),
        )  # fmt: skip
        .order_by(Return.date, Return.number)
    )
    return list((await session.scalars(stmt)).all())


async def delete_return(session: AsyncSession, ret: Return, by: str) -> None:
    if await periods.is_closed(session, ret.date):
        raise SaleError("lock.closed_period")
    sale_id, client_id, number = ret.sale_id, ret.client_id, ret.number
    await session.delete(ret)
    await session.flush()
    history.log(session, sale_id, by, "return_deleted", note=f"№{number}")
    from app.services.ledger import reallocate_client

    await reallocate_client(session, client_id)
    await session.commit()
