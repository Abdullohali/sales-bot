"""Audit trail of invoices (TZ §3.4): who, when, what it was and what it became."""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Sale, SaleHistory
from app.services.clock import now_utc

HEADER_FIELDS = (
    "number", "sale_date", "client_id", "delivery_point_id", "contract_id", "courier_id", "vat_scheme",
    "poa_number", "poa_date", "poa_person", "poa_pinfl", "director", "chief_accountant", "released_by",
    "comment", "esf_status", "esf_number", "esf_date", "is_deleted", "delete_reason",
)  # fmt: skip


def _plain(v):
    if isinstance(v, Decimal):
        return format(v.normalize(), "f") if v == v.to_integral_value() else str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def snapshot(sale: Sale) -> dict:
    """JSON-safe picture of an invoice (items must be loaded)."""
    data = {f: _plain(getattr(sale, f)) for f in HEADER_FIELDS}
    data["client"] = sale.client.name if sale.client else None
    data["items"] = [
        {
            "product": i.product.name if i.product else i.product_id,
            "qty": _plain(i.qty),
            "price": _plain(i.entered_price),
            "vat_kind": i.vat_kind,
            "ex": _plain(i.sum_ex),
            "vat": _plain(i.vat_sum),
            "total": _plain(i.total),
        }
        for i in sale.items
    ]
    return data


def diff(before: dict | None, after: dict | None) -> list[tuple[str, object, object]]:
    """Changed keys as (key, old, new)."""
    before, after = before or {}, after or {}
    return [(k, before.get(k), after.get(k)) for k in dict.fromkeys([*before, *after]) if before.get(k) != after.get(k)]


def log(
    session: AsyncSession,
    sale_id: int,
    actor: str,
    action: str,
    before: dict | None = None,
    after: dict | None = None,
    note: str | None = None,
) -> SaleHistory:
    row = SaleHistory(sale_id=sale_id, at=now_utc(), actor=actor, action=action, before=before, after=after, note=note)
    session.add(row)
    return row


async def history(session: AsyncSession, sale_id: int) -> list[SaleHistory]:
    rows = await session.scalars(select(SaleHistory).where(SaleHistory.sale_id == sale_id).order_by(SaleHistory.id))
    return list(rows.all())
