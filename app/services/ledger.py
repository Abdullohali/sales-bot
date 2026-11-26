"""Money (TZ §4): payments and their distribution over invoices, client debts, reconciliation act.

Debt of a client = opening balance + invoices − returns − payments (for the legal entity as a whole).
A payment closes the oldest unpaid documents first (opening balance, then invoices by date and number);
the accountant may distribute a payment by hand (`Payment.manual`): automatic FIFO then keeps
its allocations and distributes the other payments around them. An overpayment stays unallocated (advance).
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    PAYMENT_METHODS,
    Client,
    Contract,
    OpeningBalance,
    Payment,
    PaymentAllocation,
    Return,
    ReturnItem,
    Sale,
    SaleItem,
)
from app.services import periods
from app.services.clock import now_utc, today_local
from app.services.sales import SaleError

ZERO = Decimal("0")
UNPAID, PARTIAL, PAID = "unpaid", "partial", "paid"


# ---------- documents a client owes for ----------


@dataclass
class Doc:
    sale_id: int | None  # None = opening balance
    number: int | None
    day: date
    amount: Decimal  # with VAT, net of returns
    contract_id: int | None = None
    paid: Decimal = ZERO

    @property
    def unpaid(self) -> Decimal:
        return self.amount - self.paid


async def _sale_amounts(session: AsyncSession, client_id: int | None = None, upto: date | None = None) -> dict:
    """sale_id -> (number, date, contract_id, client_id, total with VAT) of not deleted invoices."""
    stmt = (
        select(Sale.id, Sale.number, Sale.sale_date, Sale.contract_id, Sale.client_id, func.sum(SaleItem.total))
        .join(SaleItem)
        .where(Sale.is_deleted.is_(False))
        .group_by(Sale.id)
    )
    if client_id is not None:
        stmt = stmt.where(Sale.client_id == client_id)
    if upto is not None:
        stmt = stmt.where(Sale.sale_date <= upto)
    return {r[0]: (r[1], r[2], r[3], r[4], Decimal(r[5] or 0)) for r in (await session.execute(stmt)).all()}


async def _returned(session: AsyncSession, client_id: int | None = None, upto: date | None = None) -> dict:
    """sale_id -> returned sum with VAT."""
    stmt = select(Return.sale_id, func.sum(ReturnItem.total)).join(ReturnItem).group_by(Return.sale_id)
    if client_id is not None:
        stmt = stmt.where(Return.client_id == client_id)
    if upto is not None:
        stmt = stmt.where(Return.date <= upto)
    return {r[0]: Decimal(r[1] or 0) for r in (await session.execute(stmt)).all()}


async def client_docs(session: AsyncSession, client_id: int, upto: date | None = None) -> list[Doc]:
    """Opening balance + invoices of the client, oldest first (the FIFO order)."""
    docs: list[Doc] = []
    ob = await session.scalar(select(OpeningBalance).where(OpeningBalance.client_id == client_id))
    if ob is not None and ob.amount > 0 and (upto is None or ob.date <= upto):
        docs.append(Doc(None, None, ob.date, ob.amount))
    returned = await _returned(session, client_id, upto)
    for sid, (number, day, contract_id, _, total) in (await _sale_amounts(session, client_id, upto)).items():
        docs.append(Doc(sid, number, day, total - returned.get(sid, ZERO), contract_id))
    docs.sort(key=lambda d: (d.sale_id is not None, d.day, d.number or 0))
    return docs


# ---------- distribution ----------


async def reallocate_client(session: AsyncSession, client_id: int) -> None:
    """Redo the automatic FIFO distribution of the client's payments (manual ones are kept).
    Called after anything that changes what the client owes or paid. Does not commit."""
    await session.flush()
    payments = list(
        (
            await session.scalars(
                select(Payment)
                .where(Payment.client_id == client_id)
                .options(selectinload(Payment.allocations))
                .order_by(Payment.date, Payment.id)
            )
        ).all()
    )
    docs = await client_docs(session, client_id)
    by_sale = {d.sale_id: d for d in docs}
    auto_ids = [p.id for p in payments if not p.manual]
    if auto_ids:
        await session.execute(delete(PaymentAllocation).where(PaymentAllocation.payment_id.in_(auto_ids)))
    for p in payments:
        if p.manual:
            for a in list(p.allocations):
                doc = by_sale.get(a.sale_id)
                if doc is None:  # the invoice was deleted: its money becomes an advance
                    await session.delete(a)
                else:
                    doc.paid += a.amount
    await session.flush()
    for p in payments:
        if p.manual:
            continue
        session.expire(p, ["allocations"])
        left = p.amount
        for doc in docs:
            if left <= 0:
                break
            share = min(left, doc.unpaid)
            if share <= 0:
                continue
            session.add(PaymentAllocation(payment_id=p.id, sale_id=doc.sale_id, amount=share))
            doc.paid += share
            left -= share
    await session.flush()


async def _check_open(session: AsyncSession, d: date) -> None:
    if await periods.is_closed(session, d):
        raise SaleError("lock.closed_period")


async def add_payment(
    session: AsyncSession,
    *,
    client_id: int,
    amount: Decimal,
    day: date | None = None,
    method: str = "bank",
    doc_number: str | None = None,
    contract_id: int | None = None,
    comment: str | None = None,
    payer_inn: str | None = None,
    by: str | None = None,
) -> Payment:
    if amount <= 0:
        raise SaleError("pay.amount_positive")
    if method not in PAYMENT_METHODS:
        raise ValueError(method)
    day = day or today_local()
    await _check_open(session, day)
    p = Payment(
        client_id=client_id, amount=amount, date=day, method=method, doc_number=doc_number, contract_id=contract_id,
        comment=comment, payer_inn=payer_inn, created_by=by, created_at=now_utc(),
    )  # fmt: skip
    session.add(p)
    await session.flush()
    await reallocate_client(session, client_id)
    await session.commit()
    return p


async def after_payment_change(session: AsyncSession, client_ids) -> None:
    """Admin panel saved/deleted a payment: redistribute."""
    for cid in dict.fromkeys(c for c in client_ids if c):
        await reallocate_client(session, cid)
    await session.commit()


async def set_manual_allocation(session: AsyncSession, payment: Payment, shares: dict[int | None, Decimal]) -> None:
    """Accountant distributes a payment by hand: {sale_id or None (opening balance): amount}.
    The sum may be less than the payment (the rest is an advance), never more; no document gets
    more than it still owes."""
    shares = {k: Decimal(v) for k, v in shares.items() if Decimal(v) != 0}
    if any(v < 0 for v in shares.values()):
        raise SaleError("pay.amount_positive")
    if sum(shares.values(), ZERO) > payment.amount:
        raise SaleError("pay.over_allocated")
    await _check_open(session, payment.date)
    payment.manual = True
    await session.execute(delete(PaymentAllocation).where(PaymentAllocation.payment_id == payment.id))
    await session.flush()
    docs = {d.sale_id: d for d in await client_docs(session, payment.client_id)}
    others = await session.execute(
        select(PaymentAllocation.sale_id, func.sum(PaymentAllocation.amount))
        .join(Payment)
        .where(Payment.client_id == payment.client_id, Payment.manual.is_(True), Payment.id != payment.id)
        .group_by(PaymentAllocation.sale_id)
    )
    for sid, amt in others.all():
        if sid in docs:
            docs[sid].paid += amt
    for sid, amt in shares.items():
        doc = docs.get(sid)
        if doc is None:
            raise SaleError("stale")
        if amt > doc.unpaid:
            raise SaleError("pay.doc_over", number=doc.number or "—")
        session.add(PaymentAllocation(payment_id=payment.id, sale_id=sid, amount=amt))
    await reallocate_client(session, payment.client_id)
    await session.commit()


async def reset_to_auto(session: AsyncSession, payment: Payment) -> None:
    payment.manual = False
    await reallocate_client(session, payment.client_id)
    await session.commit()


# ---------- invoice payment status ----------


async def paid_by_sale(session: AsyncSession, sale_ids, upto: date | None = None) -> dict[int, Decimal]:
    ids = list(sale_ids)
    if not ids:
        return {}
    stmt = (
        select(PaymentAllocation.sale_id, func.sum(PaymentAllocation.amount))
        .join(Payment)
        .where(PaymentAllocation.sale_id.in_(ids))
        .group_by(PaymentAllocation.sale_id)
    )
    if upto is not None:
        stmt = stmt.where(Payment.date <= upto)
    return {r[0]: Decimal(r[1] or 0) for r in (await session.execute(stmt)).all()}


def status_of(amount: Decimal, paid: Decimal) -> str:
    if amount <= 0 or paid >= amount:
        return PAID
    return PARTIAL if paid > 0 else UNPAID


async def sale_status(session: AsyncSession, sale: Sale) -> tuple[str, Decimal, Decimal]:
    """(status, amount to pay net of returns, paid)."""
    returned = (await _returned(session, sale.client_id)).get(sale.id, ZERO)
    amount = sum((i.total for i in sale.items), ZERO) - returned
    paid = (await paid_by_sale(session, [sale.id])).get(sale.id, ZERO)
    return status_of(amount, paid), amount, paid


# ---------- debts (TZ §4.2) ----------


@dataclass
class DebtRow:
    client_id: int
    client: str
    opening: Decimal = ZERO
    shipped: Decimal = ZERO  # invoices with VAT
    returned: Decimal = ZERO
    paid: Decimal = ZERO
    overdue: Decimal = ZERO
    overdue_days: int = 0
    unpaid: list[Doc] = field(default_factory=list)

    @property
    def debt(self) -> Decimal:
        return self.opening + self.shipped - self.returned - self.paid


async def _delays(session: AsyncSession) -> dict[int, int]:
    rows = await session.execute(select(Contract.id, Contract.payment_delay_days))
    return {r[0]: int(r[1] or 0) for r in rows.all()}


async def _default_delay(session: AsyncSession, client_id: int) -> int:
    c = await session.scalar(
        select(Contract)
        .where(Contract.client_id == client_id, Contract.active.is_(True))
        .order_by(Contract.date.desc(), Contract.id.desc())
        .limit(1)
    )
    return c.payment_delay_days if c else 0


def due_date(doc: Doc, delays: dict[int, int], default_delay: int) -> date:
    days = delays.get(doc.contract_id, default_delay) if doc.contract_id else default_delay
    return doc.day + timedelta(days=days)


async def debts(session: AsyncSession, on: date | None = None, *, client_id: int | None = None) -> list[DebtRow]:
    """Debt of every client on a date. Overdue: invoice date + payment delay of its contract < `on`
    and the invoice is not fully paid (by payments dated up to `on`)."""
    on = on or today_local()
    clients = {c.id: c for c in (await session.scalars(select(Client))).all()}
    rows: dict[int, DebtRow] = {}

    def row(cid: int) -> DebtRow:
        if cid not in rows:
            rows[cid] = DebtRow(cid, clients[cid].name)
        return rows[cid]

    for ob in (await session.scalars(select(OpeningBalance).where(OpeningBalance.date <= on))).all():
        if client_id in (None, ob.client_id):
            row(ob.client_id).opening += ob.amount
    sales = await _sale_amounts(session, client_id, on)
    for _, (_, _, _, cid, total) in sales.items():
        row(cid).shipped += total
    ret_stmt = select(Return.client_id, func.sum(ReturnItem.total)).join(ReturnItem).where(Return.date <= on)
    if client_id is not None:
        ret_stmt = ret_stmt.where(Return.client_id == client_id)
    for cid, amt in (await session.execute(ret_stmt.group_by(Return.client_id))).all():
        row(cid).returned += Decimal(amt or 0)
    pay_stmt = select(Payment.client_id, func.sum(Payment.amount)).where(Payment.date <= on)
    if client_id is not None:
        pay_stmt = pay_stmt.where(Payment.client_id == client_id)
    for cid, amt in (await session.execute(pay_stmt.group_by(Payment.client_id))).all():
        row(cid).paid += Decimal(amt or 0)

    delays = await _delays(session)
    for cid, r in rows.items():
        docs = await client_docs(session, cid, on)
        paid = await paid_by_sale(session, [d.sale_id for d in docs if d.sale_id], on)
        ob_paid = await session.scalar(
            select(func.coalesce(func.sum(PaymentAllocation.amount), 0))
            .join(Payment)
            .where(Payment.client_id == cid, PaymentAllocation.sale_id.is_(None), Payment.date <= on)
        )
        default_delay = await _default_delay(session, cid)
        for d in docs:
            d.paid = paid.get(d.sale_id, ZERO) if d.sale_id else Decimal(ob_paid or 0)
            if d.unpaid <= 0:
                continue
            r.unpaid.append(d)
            due = due_date(d, delays, default_delay) if d.sale_id else d.day
            if due < on:
                r.overdue += d.unpaid
                r.overdue_days = max(r.overdue_days, (on - due).days)
    return sorted(
        (r for r in rows.values() if r.debt != 0 or r.shipped or r.paid), key=lambda r: (-r.debt, r.client.lower())
    )


async def has_overdue_or_over_limit(session: AsyncSession, client_id: int, on: date | None = None) -> bool:
    """Bot warning before a shipment (TZ §2.3, §3.5): overdue debt or the contract's debt limit exceeded."""
    on = on or today_local()
    rows = await debts(session, on, client_id=client_id)
    if not rows:
        return False
    r = rows[0]
    if r.overdue > 0:
        return True
    contract = await session.scalar(
        select(Contract)
        .where(Contract.client_id == client_id, Contract.active.is_(True), Contract.debt_limit.is_not(None))
        .order_by(Contract.date.desc())
        .limit(1)
    )
    return contract is not None and r.debt > contract.debt_limit


# ---------- reconciliation act (TZ §4.3) ----------


@dataclass
class ActLine:
    day: date
    kind: str  # opening | sale | return | payment
    doc: str
    debit: Decimal = ZERO  # client owes more
    credit: Decimal = ZERO  # client owes less


@dataclass
class Act:
    client: Client
    date_from: date
    date_to: date
    opening: Decimal
    lines: list[ActLine]

    @property
    def debit(self) -> Decimal:
        return sum((x.debit for x in self.lines), ZERO)

    @property
    def credit(self) -> Decimal:
        return sum((x.credit for x in self.lines), ZERO)

    @property
    def closing(self) -> Decimal:
        return self.opening + self.debit - self.credit


async def reconciliation(session: AsyncSession, client_id: int, date_from: date, date_to: date) -> Act:
    client = await session.get(Client, client_id)
    lines: list[ActLine] = []
    opening = ZERO
    ob = await session.scalar(select(OpeningBalance).where(OpeningBalance.client_id == client_id))
    if ob is not None:
        if ob.date < date_from:
            opening += ob.amount
        elif ob.date <= date_to:
            lines.append(ActLine(ob.date, "opening", ob.comment or "", debit=max(ob.amount, ZERO),
                                 credit=max(-ob.amount, ZERO)))  # fmt: skip
    for number, day, _, _, total in (await _sale_amounts(session, client_id, date_to)).values():
        if day < date_from:
            opening += total
        else:
            lines.append(ActLine(day, "sale", str(number), debit=total))
    rets = await session.execute(
        select(Return.number, Return.date, func.sum(ReturnItem.total))
        .join(ReturnItem)
        .where(Return.client_id == client_id, Return.date <= date_to)
        .group_by(Return.id)
    )
    for number, day, total in rets.all():
        if day < date_from:
            opening -= Decimal(total)
        else:
            lines.append(ActLine(day, "return", str(number), credit=Decimal(total)))
    pays = await session.scalars(select(Payment).where(Payment.client_id == client_id, Payment.date <= date_to))
    for p in pays.all():
        if p.date < date_from:
            opening -= p.amount
        else:
            lines.append(ActLine(p.date, "payment", p.doc_number or "", credit=p.amount))
    order = {"opening": 0, "sale": 1, "return": 2, "payment": 3}
    lines.sort(key=lambda x: (x.day, order[x.kind], x.doc))
    return Act(client, date_from, date_to, opening, lines)


# ---------- payments register ----------


async def payments_between(
    session: AsyncSession, date_from: date, date_to: date, client_id: int | None = None
) -> list[Payment]:
    stmt = (
        select(Payment)
        .where(Payment.date >= date_from, Payment.date <= date_to)
        .options(selectinload(Payment.client))
        .order_by(Payment.date, Payment.id)
    )
    if client_id:
        stmt = stmt.where(Payment.client_id == client_id)
    return list((await session.scalars(stmt)).all())


async def received(session: AsyncSession, date_from: date, date_to: date) -> Decimal:
    v = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.date >= date_from, Payment.date <= date_to)
    )
    return Decimal(v or 0)


def by_method(payments: list[Payment]) -> dict[str, Decimal]:
    acc: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for p in payments:
        acc[p.method] += p.amount
    return dict(acc)
