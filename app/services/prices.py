"""Prices (TZ §2.4): there is no fixed price in the product card. The courier types the price
of every line; the bot suggests the last price for this client and the price of the day.
The price in an invoice is fixed: later prices of the day never recalculate it."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DailyPrice, Product, Sale, SaleItem
from app.i18n import t
from app.services.catalog import ImportResult, _by_name, _norm_name
from app.services.clock import today_local
from app.services.vat import q2


@dataclass(frozen=True)
class PriceHint:
    price_ex: Decimal  # without VAT
    rate: Decimal  # VAT percent of that price
    day: date


async def price_of_day(session: AsyncSession, product_id: int, day: date | None = None) -> PriceHint | None:
    """The latest price of the day set on or before `day`: it is valid until the next change."""
    day = day or today_local()
    row = await session.scalar(
        select(DailyPrice)
        .where(DailyPrice.product_id == product_id, DailyPrice.day <= day)
        .order_by(DailyPrice.day.desc())
        .limit(1)
    )
    if row is None:
        return None
    product = await session.get(Product, product_id)
    from app.services.vat import rate_of

    return PriceHint(row.price, rate_of(product.default_vat_kind if product else "12"), row.day)


async def last_price(session: AsyncSession, client_id: int, product_id: int) -> PriceHint | None:
    """Price of this product in the latest (not deleted) invoice of this client."""
    row = (
        await session.execute(
            select(SaleItem.price_ex_vat, SaleItem.vat_rate, Sale.sale_date)
            .join(Sale)
            .where(Sale.client_id == client_id, SaleItem.product_id == product_id, Sale.is_deleted.is_(False))
            .order_by(Sale.sale_date.desc(), Sale.number.desc(), SaleItem.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return PriceHint(q2(row[0]), row[1], row[2])


async def set_daily_price(session: AsyncSession, product_id: int, day: date, price: Decimal, by: str) -> bool:
    """Create or replace the price of the day. True if created."""
    row = await session.scalar(select(DailyPrice).where(DailyPrice.product_id == product_id, DailyPrice.day == day))
    if row is None:
        session.add(DailyPrice(product_id=product_id, day=day, price=q2(price), set_by=by))
        return True
    row.price, row.set_by = q2(price), by
    return False


async def import_prices(session: AsyncSession, rows: list[dict], by: str, lang: str | None = None) -> ImportResult:
    """Prices of the day from a file (product name, price without VAT, date; empty date = today)."""
    res = ImportResult()
    for row in rows:
        product = await _by_name(session, Product, _norm_name(row["name"]))
        if product is None:
            res.warnings.append(t(lang, "xl.price_unknown_product", name=row["name"]))
            continue
        if await set_daily_price(session, product.id, row.get("day") or today_local(), Decimal(row["price"]), by):
            res.created += 1
        else:
            res.updated += 1
        await session.flush()
    await session.commit()
    return res


# ---------- reports ----------


@dataclass
class PriceRow:
    day: date
    number: int
    client: str
    product: str
    qty: Decimal
    price_ex: Decimal
    entered: Decimal
    mode: str
    by: str


async def price_history(
    session: AsyncSession,
    date_from: date,
    date_to: date,
    *,
    product_id: int | None = None,
    client_id: int | None = None,
    courier_id: int | None = None,
) -> list[PriceRow]:
    """ "Prices by shipments": product, client, price, who typed it, date."""
    from app.db.models import Client, Courier

    stmt = (
        select(
            Sale.sale_date,
            Sale.number,
            Client.name,
            Product.name,
            SaleItem.qty,
            SaleItem.price_ex_vat,
            SaleItem.entered_price,
            SaleItem.entered_mode,
            Courier.name,
        )  # fmt: skip
        .join(Sale, SaleItem.sale_id == Sale.id)
        .join(Client, Sale.client_id == Client.id)
        .join(Product, SaleItem.product_id == Product.id)
        .join(Courier, Sale.courier_id == Courier.tg_id)
        .where(Sale.is_deleted.is_(False), Sale.sale_date >= date_from, Sale.sale_date <= date_to)
        .order_by(Sale.sale_date.desc(), Sale.number.desc(), SaleItem.id)
    )
    if product_id:
        stmt = stmt.where(SaleItem.product_id == product_id)
    if client_id:
        stmt = stmt.where(Sale.client_id == client_id)
    if courier_id:
        stmt = stmt.where(Sale.courier_id == courier_id)
    return [PriceRow(*r) for r in (await session.execute(stmt)).all()]


async def average_price(session: AsyncSession, product_id: int, date_from: date, date_to: date) -> Decimal | None:
    """Average selling price without VAT, weighted by quantity."""
    row = (
        await session.execute(
            select(func.sum(SaleItem.sum_ex), func.sum(SaleItem.qty))
            .join(Sale)
            .where(
                SaleItem.product_id == product_id,
                Sale.is_deleted.is_(False),
                Sale.sale_date >= date_from,
                Sale.sale_date <= date_to,
            )
        )
    ).first()
    if not row or not row[1]:
        return None
    return q2(Decimal(row[0]) / Decimal(row[1]))
