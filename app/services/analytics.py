"""Reports (TZ §5.1). Every report is a `Table` (title, columns, rows, totals) shown on one page
and exported to Excel the same way. Returns always reduce sales (by the date of the return)."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import Client, ContainerMovement, Courier, Product, Return, ReturnItem, Sale, SaleItem
from app.i18n import t
from app.services import ledger, prices
from app.services.formatting import fmt_date
from app.services.vat import Amounts, q2

ZERO = Decimal(0)
MONEY, QTY, TEXT, INT, PCT = "money", "qty", "text", "int", "pct"
REPORTS = ("daily", "clients", "products", "periods", "couriers", "no_esf", "payments", "prices", "containers")


@dataclass
class Filters:
    date_from: date
    date_to: date
    client_id: int | None = None
    product_id: int | None = None
    courier_id: int | None = None
    group: str = "day"  # periods report: day | month


@dataclass
class Table:
    title: str
    columns: list[tuple[str, str]]  # (header, kind)
    rows: list[list] = field(default_factory=list)
    totals: list | None = None
    note: str | None = None


# ---------- data ----------


async def _lines(session: AsyncSession, f: Filters) -> list[tuple[Sale, SaleItem]]:
    stmt = (
        select(Sale)
        .where(Sale.is_deleted.is_(False), Sale.sale_date >= f.date_from, Sale.sale_date <= f.date_to)
        .options(
            selectinload(Sale.items).selectinload(SaleItem.product),
            selectinload(Sale.client),
            selectinload(Sale.courier),
        )  # fmt: skip
        .order_by(Sale.sale_date, Sale.number)
    )
    if f.client_id:
        stmt = stmt.where(Sale.client_id == f.client_id)
    if f.courier_id:
        stmt = stmt.where(Sale.courier_id == f.courier_id)
    out = []
    for s in (await session.scalars(stmt)).all():
        for i in s.items:
            if f.product_id and i.product_id != f.product_id:
                continue
            out.append((s, i))
    return out


async def _return_lines(session: AsyncSession, f: Filters) -> list[tuple[Return, ReturnItem]]:
    stmt = (
        select(Return)
        .where(Return.date >= f.date_from, Return.date <= f.date_to)
        .options(
            selectinload(Return.items).selectinload(ReturnItem.sale_item).selectinload(SaleItem.product),
            selectinload(Return.sale).selectinload(Sale.courier),
            selectinload(Return.client),
        )
    )
    if f.client_id:
        stmt = stmt.where(Return.client_id == f.client_id)
    out = []
    for r in (await session.scalars(stmt)).all():
        if r.sale.is_deleted or (f.courier_id and r.sale.courier_id != f.courier_id):
            continue
        for i in r.items:
            if f.product_id and i.sale_item.product_id != f.product_id:
                continue
            out.append((r, i))
    return out


def _a(x) -> Amounts:
    return Amounts(x.sum_ex, x.vat_sum, x.total)


# ---------- reports ----------


async def by_client(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    acc: dict[str, list] = defaultdict(lambda: [set(), Amounts()])
    for s, i in await _lines(session, f):
        acc[s.client.name][0].add(s.id)
        acc[s.client.name][1] += _a(i)
    for r, i in await _return_lines(session, f):
        acc[r.client.name][1] -= _a(i)
    rows = [
        [name, len(v[0]), v[1].ex, v[1].vat, v[1].total] for name, v in sorted(acc.items(), key=lambda x: x[0].lower())
    ]
    return Table(
        t(lang, "rep.clients"),
        [
            (t(lang, "col.client"), TEXT),
            (t(lang, "rep.col.invoices"), INT),
            (t(lang, "p.r.ex"), MONEY),
            (t(lang, "p.r.vat"), MONEY),
            (t(lang, "p.r.total"), MONEY),
        ],  # fmt: skip
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {1, 2, 3, 4}),
        t(lang, "rep.note_returns"),
    )


async def by_product(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    acc: dict[str, list] = defaultdict(lambda: [ZERO, Amounts(), ""])
    for _, i in await _lines(session, f):
        v = acc[i.product.title]
        v[0] += i.qty
        v[1] += _a(i)
        v[2] = i.product.unit
    for _, i in await _return_lines(session, f):
        v = acc[i.sale_item.product.title]
        v[0] -= i.qty
        v[1] -= _a(i)
    rows = [
        [name, v[2], v[0], q2(v[1].ex / v[0]) if v[0] else ZERO, v[1].ex, v[1].total]
        for name, v in sorted(acc.items(), key=lambda x: x[0].lower())
    ]
    return Table(
        t(lang, "rep.products"),
        [
            (t(lang, "col.product"), TEXT),
            (t(lang, "col.unit"), TEXT),
            (t(lang, "col.qty"), QTY),
            (t(lang, "rep.col.avg_price"), MONEY),
            (t(lang, "p.r.ex"), MONEY),
            (t(lang, "p.r.total"), MONEY),
        ],  # fmt: skip
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {4, 5}),
        t(lang, "rep.note_returns"),
    )


def _period_key(d: date, group: str) -> str:
    return d.strftime("%Y-%m") if group == "month" else d.isoformat()


async def period_totals(session: AsyncSession, f: Filters) -> dict[str, Amounts]:
    acc: dict[str, Amounts] = defaultdict(Amounts)
    for s, i in await _lines(session, f):
        acc[_period_key(s.sale_date, f.group)] += _a(i)
    for r, i in await _return_lines(session, f):
        acc[_period_key(r.date, f.group)] -= _a(i)
    return acc


async def by_period(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    acc = await period_totals(session, f)
    rows = [[k, v.ex, v.vat, v.total] for k, v in sorted(acc.items())]
    total = sum((v for v in acc.values()), Amounts())
    span = (f.date_to - f.date_from).days + 1
    prev = Filters(f.date_from - timedelta(days=span), f.date_from - timedelta(days=1), f.client_id, f.product_id,
                   f.courier_id, f.group)  # fmt: skip
    prev_total = sum((await period_totals(session, prev)).values(), Amounts())
    delta = q2((total.total - prev_total.total) * 100 / prev_total.total) if prev_total.total else None
    note = t(lang, "rep.compare", start=fmt_date(prev.date_from), end=fmt_date(prev.date_to),
             total=_fmt(prev_total.total), delta="—" if delta is None else f"{delta:+}%")  # fmt: skip
    return Table(
        t(lang, "rep.periods"),
        [
            (t(lang, "rep.col.period"), TEXT),
            (t(lang, "p.r.ex"), MONEY),
            (t(lang, "p.r.vat"), MONEY),
            (t(lang, "p.r.total"), MONEY),
        ],  # fmt: skip
        rows,
        [t(lang, "p.r.sum"), total.ex, total.vat, total.total],
        note,
    )


async def by_courier(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    acc: dict[str, list] = defaultdict(lambda: [set(), Amounts()])
    for s, i in await _lines(session, f):
        acc[s.courier.name][0].add(s.id)
        acc[s.courier.name][1] += _a(i)
    for r, i in await _return_lines(session, f):
        acc[r.sale.courier.name][1] -= _a(i)
    rows = [[name, len(v[0]), v[1].total] for name, v in sorted(acc.items(), key=lambda x: x[0].lower())]
    return Table(
        t(lang, "rep.couriers"),
        [(t(lang, "col.courier"), TEXT), (t(lang, "rep.col.invoices"), INT), (t(lang, "p.r.total"), MONEY)],
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {1, 2}),
    )


async def no_esf(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    seen: dict[int, list] = {}
    for s, i in await _lines(session, f):
        if s.esf_status == "signed":
            continue
        if s.id not in seen:
            seen[s.id] = [s.number, fmt_date(s.sale_date), s.client.name, t(lang, f"esf.{s.esf_status}"), ZERO]
        seen[s.id][4] += i.total
    rows = list(seen.values())
    return Table(
        t(lang, "rep.no_esf"),
        [
            (t(lang, "p.f.no"), INT),
            (t(lang, "col.date"), TEXT),
            (t(lang, "col.client"), TEXT),
            (t(lang, "col.esf"), TEXT),
            (t(lang, "p.r.total"), MONEY),
        ],  # fmt: skip
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {4}),
    )


async def payments_register(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    rows = [
        [fmt_date(p.date), p.client.name, t(lang, f"pay.method.{p.method}"), p.doc_number or "", p.amount]
        for p in await ledger.payments_between(session, f.date_from, f.date_to, f.client_id)
    ]
    return Table(
        t(lang, "rep.payments"),
        [
            (t(lang, "col.date"), TEXT),
            (t(lang, "col.client"), TEXT),
            (t(lang, "p.f.method"), TEXT),
            (t(lang, "p.f.pp_number"), TEXT),
            (t(lang, "p.f.amount"), MONEY),
        ],  # fmt: skip
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {4}),
    )


async def price_report(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    rows = [
        [fmt_date(r.day), r.number, r.client, r.product, r.qty, r.entered,
         t(lang, "scheme.incl" if r.mode == "with_vat" else "scheme.plus"), r.price_ex, r.by]
        for r in await prices.price_history(session, f.date_from, f.date_to, product_id=f.product_id,
                                            client_id=f.client_id, courier_id=f.courier_id)
    ]  # fmt: skip
    note = None
    if f.product_id:
        avg = [
            (label, await prices.average_price(session, f.product_id, start, f.date_to))
            for label, start in (
                (t(lang, "rep.avg_day"), f.date_to),
                (t(lang, "rep.avg_week"), f.date_to - timedelta(days=6)),
                (t(lang, "rep.avg_month"), f.date_to - timedelta(days=29)),
            )
        ]
        note = " · ".join(f"{label}: {_fmt(v) if v is not None else '—'}" for label, v in avg)
    return Table(
        t(lang, "rep.prices"),
        [
            (t(lang, "col.date"), TEXT),
            (t(lang, "p.f.no"), INT),
            (t(lang, "col.client"), TEXT),
            (t(lang, "col.product"), TEXT),
            (t(lang, "col.qty"), QTY),
            (t(lang, "col.price"), MONEY),
            (t(lang, "col.scheme"), TEXT),
            (t(lang, "col.price_ex"), MONEY),
            (t(lang, "rep.col.by"), TEXT),
        ],  # fmt: skip
        rows,
        None,
        note,
    )


async def containers(session: AsyncSession, f: Filters, lang: str | None) -> Table:
    stmt = (
        select(Client.name, func.sum(ContainerMovement.issued), func.sum(ContainerMovement.returned))
        .join(Client, ContainerMovement.client_id == Client.id)
        .where(ContainerMovement.date <= f.date_to)
        .group_by(Client.name)
        .order_by(Client.name)
    )
    if f.client_id:
        stmt = stmt.where(ContainerMovement.client_id == f.client_id)
    rows = [[n, int(i or 0), int(r or 0), int(i or 0) - int(r or 0)] for n, i, r in (await session.execute(stmt)).all()]
    return Table(
        t(lang, "rep.containers", date=fmt_date(f.date_to)),
        [
            (t(lang, "col.client"), TEXT),
            (t(lang, "p.f.issued"), INT),
            (t(lang, "p.f.returned"), INT),
            (t(lang, "rep.col.balance"), INT),
        ],  # fmt: skip
        rows,
        _sum_row(t(lang, "p.r.sum"), rows, {1, 2, 3}),
    )


BUILDERS = {
    "clients": by_client,
    "products": by_product,
    "periods": by_period,
    "couriers": by_courier,
    "no_esf": no_esf,
    "payments": payments_register,
    "prices": price_report,
    "containers": containers,
}


async def build(session: AsyncSession, kind: str, f: Filters, lang: str | None) -> Table:
    return await BUILDERS[kind](session, f, lang)


def debts_table(rows: list[ledger.DebtRow], on: date, lang: str | None) -> Table:
    data = [[r.client, r.opening + r.shipped - r.returned, r.paid, r.debt, r.overdue, r.overdue_days] for r in rows]
    return Table(
        t(lang, "rep.debts", date=fmt_date(on)),
        [
            (t(lang, "col.client"), TEXT),
            (t(lang, "debt.col.shipped"), MONEY),
            (t(lang, "debt.col.paid"), MONEY),
            (t(lang, "debt.col.debt"), MONEY),
            (t(lang, "debt.col.overdue"), MONEY),
            (t(lang, "debt.col.days"), INT),
        ],  # fmt: skip
        data,
        _sum_row(t(lang, "p.r.sum"), data, {1, 2, 3, 4}),
    )


# ---------- 1C ----------

COLUMNS_1C = [
    "DocType", "DocNo", "Date", "ClientINN", "Client", "ContractNo", "ProductIKPU", "Product", "Unit", "UnitCode",
    "Qty", "PriceExVat", "SumExVat", "VatRate", "VatSum", "SumWithVat", "BaseDocNo",
]  # fmt: skip


async def export_1c(session: AsyncSession, date_from: date, date_to: date, lang: str | None) -> bytes:
    """Monthly sales for loading into 1C: one row per line of invoices and returns (returns negative)."""
    f = Filters(date_from, date_to)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(COLUMNS_1C)
    for c in ws[1]:
        c.font = Font(bold=True)
    for s, i in await _lines(session, f):
        ws.append([
            "SALE", s.number, s.sale_date.isoformat(), s.client.inn or "", s.client.legal_name or s.client.name,
            s.contract.number if s.contract else "", i.product.ikpu or "", i.product.title, i.product.unit,
            i.product.unit_code or "", float(i.qty), float(i.price_ex_vat.quantize(Decimal("0.01"))),
            float(i.sum_ex), i.vat_kind, float(i.vat_sum), float(i.total), "",
        ])  # fmt: skip
    for r, i in await _return_lines(session, f):
        p = i.sale_item.product
        ws.append([
            "RETURN", r.number, r.date.isoformat(), r.client.inn or "", r.client.legal_name or r.client.name, "",
            p.ikpu or "", p.title, p.unit, p.unit_code or "", -float(i.qty),
            float(i.sale_item.price_ex_vat.quantize(Decimal("0.01"))), -float(i.sum_ex), i.sale_item.vat_kind,
            -float(i.vat_sum), -float(i.total), r.sale.number,
        ])  # fmt: skip
    for row in ws.iter_rows(min_row=2):
        for idx in (3, 6):
            row[idx].number_format = "@"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------- helpers ----------


def _fmt(x: Decimal) -> str:
    from app.services.formatting import fmt_money

    return fmt_money(x)


def _sum_row(label: str, rows: list[list], cols: set[int]) -> list | None:
    if not rows:
        return None
    width = len(rows[0])
    out: list = [label] + [""] * (width - 1)
    for c in cols:
        out[c] = sum((r[c] for r in rows), ZERO if not isinstance(rows[0][c], int) else 0)
    return out


def to_xlsx(table: Table) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = table.title[:31].replace("/", "-").replace(":", " ")
    ws.append([h for h, _ in table.columns])
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in [*table.rows, *([table.totals] if table.totals else [])]:
        ws.append([float(v) if isinstance(v, Decimal) else v for v in row])
        for idx, (_, kind) in enumerate(table.columns):
            cell = ws.cell(row=ws.max_row, column=idx + 1)
            if kind == MONEY:
                cell.number_format = "#,##0.00"
            elif kind == QTY:
                cell.number_format = "#,##0.###"
    if table.totals:
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
    if table.note:
        ws.append([])
        ws.append([table.note])
    ws.freeze_panes = "A2"
    for i, _ in enumerate(table.columns, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = 18 if i > 1 else 32
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def filter_choices(session: AsyncSession) -> dict:
    clients = (await session.scalars(select(Client).order_by(Client.name))).all()
    products = (await session.scalars(select(Product).order_by(Product.name))).all()
    couriers = (await session.scalars(select(Courier).order_by(Courier.name))).all()
    return {"clients": clients, "products": products, "couriers": couriers}
