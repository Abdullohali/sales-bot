"""Sales (накладные): draft items, saving, editing with history, soft delete / restore, ESF status.

Rules (TZ §3):
- number: through, without gaps (counter row updated in the saving transaction);
- an invoice can be changed while its ESF is not signed and its month is not closed;
  after that only a return / correction changes the numbers;
- every change is written to sale_history.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    ESF_STATUSES,
    VAT_INCL,
    VAT_KINDS,
    VAT_SCHEMES,
    Client,
    Counter,
    DeliveryPoint,
    Product,
    Return,
    ReturnItem,
    Sale,
    SaleItem,
)
from app.services import history, periods
from app.services.catalog import client_problems, get_company, latest_contract, product_problems, strict
from app.services.clock import now_utc, today_local
from app.services.vat import (
    QTY_Q,
    Amounts,
    calc_line,
    kind_of,
    mode_of_scheme,
    price_ex_from_input,
    rate_of,
    scheme_of_mode,
    sum_amounts,
)


class SaleError(ValueError):
    """`key` is an i18n message key (app/i18n), translated by the caller with `params`."""

    def __init__(self, key: str, **params) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


# ---------- draft (lives in FSM storage, so it must be JSON-serialisable) ----------


def build_item(
    product: Product, qty: Decimal, entered_price: Decimal, mode: str, rate: Decimal, vat_kind: str | None = None
) -> dict:
    """One draft line. `mode`: how the price was typed (WITH_VAT = [НДС вкл.], NO_VAT = [+НДС]).
    `vat_kind` ("12" / "0" / "none") wins over `rate` when given."""
    qty = qty.quantize(QTY_Q)
    if qty <= 0:
        raise SaleError("sale.qty_positive")
    kind = vat_kind or kind_of(rate)
    rate = rate_of(kind)
    price_ex = price_ex_from_input(entered_price, mode, rate)
    if price_ex <= 0:
        raise SaleError("sale.price_positive")
    a = calc_line(qty, entered_price, mode, rate)
    return {
        "product_id": product.id,
        "name": product.name,
        "unit": product.unit,
        "qty": str(qty),
        "entered_price": str(entered_price),
        "mode": mode,
        "price_ex": str(price_ex),
        "vat_kind": kind,
        "vat_rate": str(rate),
        "ex": str(a.ex),
        "vat": str(a.vat),
        "total": str(a.total),
    }


def draft_item_amounts(item: dict) -> Amounts:
    kind = item.get("vat_kind") or kind_of(Decimal(item["vat_rate"]))
    return calc_line(Decimal(item["qty"]), Decimal(item["entered_price"]), item["mode"], rate_of(kind))


def draft_totals(items: list[dict]) -> Amounts:
    return sum_amounts(draft_item_amounts(i) for i in items)


# ---------- persisted sales ----------


def item_amounts(item: SaleItem) -> Amounts:
    return Amounts(ex=item.sum_ex, vat=item.vat_sum, total=item.total)


def sale_totals(sale: Sale) -> Amounts:
    return sum_amounts(item_amounts(i) for i in sale.items)


def _with_relations(stmt):
    return stmt.options(
        selectinload(Sale.items).selectinload(SaleItem.product),
        selectinload(Sale.client),
        selectinload(Sale.courier),
        selectinload(Sale.delivery_point),
        selectinload(Sale.contract),
    )


async def get_sale(session: AsyncSession, sale_id: int) -> Sale | None:
    return await session.scalar(
        _with_relations(select(Sale).where(Sale.id == sale_id)).execution_options(populate_existing=True)
    )


async def get_sale_by_number(session: AsyncSession, number: int) -> Sale | None:
    return await session.scalar(
        _with_relations(select(Sale).where(Sale.number == number)).execution_options(populate_existing=True)
    )


async def next_number(session: AsyncSession, name: str = "sale") -> int:
    """Next document number. The counter row stays locked until commit, and a rollback gives
    the number back, so numbers have no gaps."""
    res = await session.execute(
        update(Counter).where(Counter.name == name).values(value=Counter.value + 1).returning(Counter.value)
    )
    value = res.scalar_one_or_none()
    if value is None:  # fresh database: continue after the largest existing number
        model = Return if name == "return" else Sale
        value = int(await session.scalar(select(func.max(model.number))) or 0) + 1
        session.add(Counter(name=name, value=value))
        await session.flush()
    return value


def _line(it: dict) -> SaleItem:
    kind = it.get("vat_kind") or kind_of(Decimal(it["vat_rate"]))
    rate = rate_of(kind)
    qty, entered = Decimal(it["qty"]), Decimal(it["entered_price"])
    a = calc_line(qty, entered, it["mode"], rate)
    return SaleItem(
        product_id=it["product_id"],
        qty=qty,
        price_ex_vat=price_ex_from_input(entered, it["mode"], rate),
        entered_price=entered,
        entered_mode=it["mode"],
        vat_kind=kind,
        vat_rate=rate,
        sum_ex=a.ex,
        vat_sum=a.vat,
        total=a.total,
    )


async def _check_directory(session: AsyncSession, client_id: int, product_ids) -> Client:
    client = await session.get(Client, client_id)
    if client is None or not client.active:
        raise SaleError("client.unavailable")
    if strict():
        if client_problems(client):
            raise SaleError("sale.client_incomplete", name=client.name)
        for pid in dict.fromkeys(product_ids):
            product = await session.get(Product, pid)
            if product is None or product_problems(product):
                raise SaleError("sale.product_incomplete", name=product.name if product else pid)
    return client


async def create_sale(
    session: AsyncSession,
    *,
    client_id: int,
    courier_id: int,
    items: list[dict],
    sale_date: date | None = None,
    vat_scheme: str | None = None,
    delivery_point_id: int | None = None,
    contract_id: int | None = None,
    created_by: str | None = None,
    comment: str | None = None,
) -> Sale:
    if not items:
        raise SaleError("sale.no_items")
    sale_date = sale_date or today_local()
    client = await _check_directory(session, client_id, [i["product_id"] for i in items])
    if await periods.is_closed(session, sale_date):
        raise SaleError("lock.closed_period")
    if vat_scheme is None:
        vat_scheme = scheme_of_mode(items[0]["mode"])
    if vat_scheme not in VAT_SCHEMES:
        raise ValueError(vat_scheme)
    if contract_id is None:
        contract = await latest_contract(session, client.id, on=sale_date) or await latest_contract(session, client.id)
        contract_id = contract.id if contract else None
    company = await get_company(session)
    sale = Sale(
        number=await next_number(session),
        sale_date=sale_date,
        created_at=now_utc(),
        client_id=client.id,
        courier_id=courier_id,
        vat_scheme=vat_scheme,
        delivery_point_id=delivery_point_id,
        contract_id=contract_id,
        director=company.director,
        chief_accountant=company.chief_accountant,
        released_by=company.released_by,
        comment=comment,
        created_by=created_by or f"tg:{courier_id}",
    )
    for it in items:
        sale.items.append(_line(it))
    session.add(sale)
    await session.flush()
    loaded = await get_sale(session, sale.id)
    history.log(session, sale.id, sale.created_by, "create", None, history.snapshot(loaded))
    await _reallocate(session, client.id)
    await session.commit()
    loaded = await get_sale(session, sale.id)
    assert loaded is not None
    return loaded


async def list_sales(
    session: AsyncSession,
    date_from: date,
    date_to: date | None = None,
    *,
    courier_id: int | None = None,
    client_id: int | None = None,
    include_deleted: bool = False,
) -> list[Sale]:
    date_to = date_to or date_from
    stmt = select(Sale).where(Sale.sale_date >= date_from, Sale.sale_date <= date_to)
    if courier_id is not None:
        stmt = stmt.where(Sale.courier_id == courier_id)
    if client_id is not None:
        stmt = stmt.where(Sale.client_id == client_id)
    if not include_deleted:
        stmt = stmt.where(Sale.is_deleted.is_(False))
    stmt = _with_relations(stmt.order_by(Sale.number))
    return list((await session.scalars(stmt)).all())


async def _reallocate(session: AsyncSession, *client_ids: int) -> None:
    """What the client owes changed: redistribute payments (app/services/ledger.py)."""
    from app.services.ledger import reallocate_client

    for cid in dict.fromkeys(client_ids):
        await reallocate_client(session, cid)


# ---------- locks ----------


async def lock_reason(session: AsyncSession, sale: Sale, *, new_date: date | None = None) -> str | None:
    """i18n key of why the invoice cannot be changed, None if it can."""
    if sale.is_deleted:
        return "lock.deleted"
    if sale.esf_status == "signed":
        return "lock.signed"
    if await periods.is_closed(session, sale.sale_date):
        return "lock.closed_period"
    if new_date is not None and new_date != sale.sale_date and await periods.is_closed(session, new_date):
        return "lock.closed_period"
    return None


async def _returned_item_ids(session: AsyncSession, sale_id: int) -> set[int]:
    rows = await session.scalars(
        select(ReturnItem.sale_item_id).join(Return).where(Return.sale_id == sale_id).distinct()
    )
    return set(rows.all())


# ---------- editing (panel: accountant; bot: courier within N minutes) ----------

EDITABLE_HEADER = (
    "sale_date", "client_id", "delivery_point_id", "contract_id", "courier_id", "vat_scheme",
    "poa_number", "poa_date", "poa_person", "poa_pinfl", "director", "chief_accountant", "released_by", "comment",
)  # fmt: skip


async def update_sale(
    session: AsyncSession,
    sale: Sale,
    *,
    actor: str,
    header: dict | None = None,
    items: list[dict] | None = None,
    note: str | None = None,
) -> Sale:
    """Change header fields and/or replace the lines. `items`: dicts with
    product_id, qty, entered_price, vat_kind and optionally `id` of the line they replace;
    prices are read in the scheme of the invoice. Lines that have returns cannot be removed."""
    header = header or {}
    reason = await lock_reason(session, sale, new_date=header.get("sale_date"))
    if reason:
        raise SaleError(reason)
    unknown = set(header) - set(EDITABLE_HEADER)
    if unknown:
        raise ValueError(f"not editable: {unknown}")
    if header.get("vat_scheme", sale.vat_scheme) not in VAT_SCHEMES:
        raise ValueError("vat_scheme")
    before = history.snapshot(sale)
    old_client_id = sale.client_id

    client_id = header.get("client_id", sale.client_id)
    if items is not None and not items:
        raise SaleError("sale.no_items")
    product_ids = [i["product_id"] for i in items] if items is not None else [i.product_id for i in sale.items]
    if "client_id" in header or items is not None:
        await _check_directory(session, client_id, product_ids)
    point_id = header.get("delivery_point_id", sale.delivery_point_id)
    if point_id is not None:
        point = await session.get(DeliveryPoint, point_id)
        if point is None or point.client_id != client_id:
            raise SaleError("sale.bad_point")

    for k, v in header.items():
        setattr(sale, k, v)

    mode = mode_of_scheme(sale.vat_scheme)
    if items is not None:
        kept = await _returned_item_ids(session, sale.id)
        replaced = {int(i["id"]) for i in items if i.get("id")}
        if kept - replaced:
            raise SaleError("sale.line_has_return")
        by_id = {i.id: i for i in sale.items}
        new_lines = []
        for it in items:
            kind = it.get("vat_kind") or "12"
            if kind not in VAT_KINDS:
                raise ValueError(kind)
            qty = Decimal(str(it["qty"])).quantize(QTY_Q)
            price = Decimal(str(it["entered_price"]))
            if qty <= 0:
                raise SaleError("sale.qty_positive")
            if price <= 0:
                raise SaleError("sale.price_positive")
            fresh = _line({"product_id": int(it["product_id"]), "qty": qty, "entered_price": price, "mode": mode,
                           "vat_kind": kind})  # fmt: skip
            old = by_id.get(int(it["id"])) if it.get("id") else None
            if old is not None and old.id in kept:  # keep the row (returns refer to it), update in place
                if fresh.product_id != old.product_id:
                    raise SaleError("sale.line_has_return")
                for f in ("qty", "price_ex_vat", "entered_price", "entered_mode", "vat_kind", "vat_rate",
                          "sum_ex", "vat_sum", "total"):  # fmt: skip
                    setattr(old, f, getattr(fresh, f))
                new_lines.append(old)
            else:
                new_lines.append(fresh)
        sale.items[:] = new_lines
    elif "vat_scheme" in header:  # same typed prices, read in the other scheme
        for line in sale.items:
            a = calc_line(line.qty, line.entered_price, mode, line.vat_rate)
            line.entered_mode = mode
            line.price_ex_vat = price_ex_from_input(line.entered_price, mode, line.vat_rate)
            line.sum_ex, line.vat_sum, line.total = a.ex, a.vat, a.total

    await session.flush()
    fresh_sale = await get_sale(session, sale.id)
    after = history.snapshot(fresh_sale)
    if after != before:
        history.log(session, sale.id, actor, "edit", before, after, note)
    await _reallocate(session, old_client_id, sale.client_id)
    await session.commit()
    return await get_sale(session, sale.id)


def courier_can_edit(sale: Sale, courier_id: int, minutes: int, now: datetime | None = None) -> bool:
    """Courier may fix weight/price of own invoice for N minutes after saving, until the accountant checks it."""
    if sale.courier_id != courier_id or sale.checked_at is not None or sale.is_deleted:
        return False
    if sale.esf_status != "not_issued":
        return False
    now = now or now_utc()
    created = sale.created_at if sale.created_at.tzinfo else sale.created_at.replace(tzinfo=now.tzinfo)
    return now - created <= timedelta(minutes=minutes)


async def edit_line(
    session: AsyncSession,
    sale: Sale,
    item_id: int,
    *,
    actor: str,
    qty: Decimal | None = None,
    price: Decimal | None = None,
) -> Sale:
    items = []
    found = False
    for i in sale.items:
        row = {"id": i.id, "product_id": i.product_id, "qty": i.qty, "entered_price": i.entered_price,
               "vat_kind": i.vat_kind}  # fmt: skip
        if i.id == item_id:
            found = True
            if qty is not None:
                row["qty"] = qty
            if price is not None:
                row["entered_price"] = price
        items.append(row)
    if not found:
        raise SaleError("stale")
    return await update_sale(session, sale, actor=actor, items=items)


async def mark_checked(session: AsyncSession, sale: Sale, by: str) -> None:
    if sale.checked_at is None:
        sale.checked_at, sale.checked_by = now_utc(), by
        history.log(session, sale.id, by, "check")
        await session.commit()


async def set_esf(
    session: AsyncSession, sale: Sale, *, status: str, number: str | None, esf_date: date | None, by: str
) -> None:
    """ESF status is set by the accountant (later by the Didox API). Allowed in any state of the invoice."""
    if status not in ESF_STATUSES:
        raise ValueError(status)
    before = {"esf_status": sale.esf_status, "esf_number": sale.esf_number, "esf_date": history._plain(sale.esf_date)}
    sale.esf_status, sale.esf_number, sale.esf_date = status, number or None, esf_date
    after = {"esf_status": status, "esf_number": sale.esf_number, "esf_date": history._plain(esf_date)}
    if before != after:
        history.log(session, sale.id, by, "esf", before, after)
    await session.commit()


async def soft_delete_sale(session: AsyncSession, sale_id: int, by: str, reason: str | None = None) -> str:
    """Hide invoice from reports, keep it in DB with audit info.
    Returns 'ok' | 'not_found' | 'already' | an i18n key 'lock.*' when it cannot be changed."""
    sale = await get_sale(session, sale_id)
    if sale is None:
        return "not_found"
    if sale.is_deleted:
        return "already"
    lock = await lock_reason(session, sale)
    if lock:
        return lock
    sale.is_deleted = True
    sale.deleted_by = by
    sale.deleted_at = now_utc()
    sale.delete_reason = (reason or "").strip()[:300] or None
    history.log(session, sale.id, by, "delete", note=sale.delete_reason)
    await _reallocate(session, sale.client_id)
    await session.commit()
    return "ok"


async def restore_sale(session: AsyncSession, sale_id: int, by: str) -> str:
    sale = await session.get(Sale, sale_id)
    if sale is None:
        return "not_found"
    if not sale.is_deleted:
        return "already"
    if await periods.is_closed(session, sale.sale_date):
        return "lock.closed_period"
    sale.is_deleted = False
    sale.deleted_by = sale.deleted_at = sale.delete_reason = None
    history.log(session, sale.id, by, "restore")
    await _reallocate(session, sale.client_id)
    await session.commit()
    return "ok"


def scheme_note_key(sale: Sale) -> str:
    """Line under the invoice total (TZ §3.2.1)."""
    return "inv.note_incl" if sale.vat_scheme == VAT_INCL else "inv.note_plus"
