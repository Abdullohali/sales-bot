"""Bank statement import (TZ §4.1, stage 2): incoming payments are matched to clients by the payer's INN.

Banks name the columns differently: the header is matched by the usual spellings (date, amount /
credit, payer INN, document number, purpose). Rows with a debit (our outgoing payments), without
an amount or with an unknown INN are listed and skipped; nothing is saved until the accountant confirms."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Client, Payment
from app.services.catalog import InvalidInn, normalize_inn
from app.services.importer import ReadError, parse_day, parse_money, read_table

HEADERS = {
    "date": ("дата", "дата документа", "дата операции", "sana", "date", "сана"),
    "amount": ("кредит", "сумма", "сумма по кредиту", "поступление", "приход", "kredit", "summa", "amount", "credit"),
    "debit": ("дебет", "сумма по дебету", "расход", "debet", "debit"),
    "inn": ("инн", "инн плательщика", "инн отправителя", "stir", "inn", "tin", "payer inn", "инн корреспондента"),
    "doc": ("№", "номер", "№ документа", "номер документа", "№ п/п", "hujjat raqami", "doc", "document"),
    "purpose": ("назначение", "назначение платежа", "to'lov maqsadi", "maqsad", "purpose", "details"),
    "payer": ("плательщик", "наименование плательщика", "корреспондент", "to'lovchi", "payer"),
}


@dataclass
class StatementRow:
    line: int
    day: date | None
    amount: Decimal | None
    inn: str | None
    doc: str | None
    purpose: str | None
    payer: str | None
    client: Client | None = None
    duplicate: bool = False
    problem: str | None = None  # i18n key

    @property
    def ok(self) -> bool:
        return self.problem is None and not self.duplicate


def _map(header: tuple) -> dict[str, int]:
    out: dict[str, int] = {}
    for idx, title in enumerate(header):
        name = " ".join(str(title or "").split()).lower()
        for field, names in HEADERS.items():
            if field not in out and name in names:
                out[field] = idx
    return out


async def parse_statement(session: AsyncSession, data: bytes, filename: str) -> tuple[list[StatementRow], str | None]:
    """(rows, error key). The header row is the first row that has a date and an amount column."""
    try:
        table = read_table(data, filename)
    except ReadError as e:
        return [], e.key
    start, mapping = None, {}
    for n, row in enumerate(table[:30]):
        m = _map(row)
        if "date" in m and "amount" in m and "inn" in m:
            start, mapping = n, m
            break
    if start is None:
        return [], "bank.no_header"
    clients = {c.inn: c for c in (await session.scalars(select(Client).where(Client.inn.is_not(None)))).all()}
    out = []
    for n, row in enumerate(table[start + 1 :], start=start + 2):

        def cell(field, row=row):
            idx = mapping.get(field)
            return row[idx] if idx is not None and idx < len(row) else None

        if not any(v not in (None, "") for v in row):
            continue
        try:
            day = parse_day(cell("date"))
        except ValueError:
            day = None
        try:
            inn = normalize_inn(cell("inn"))
        except InvalidInn:
            inn = None
        r = StatementRow(
            n, day, parse_money(cell("amount")), inn, _s(cell("doc")), _s(cell("purpose")), _s(cell("payer"))
        )
        if r.amount is None:
            r.problem = "bank.no_amount" if not parse_money(cell("debit")) else "bank.outgoing"
        elif r.day is None:
            r.problem = "bank.bad_date"
        elif r.inn is None or r.inn not in clients:
            r.problem = "bank.unknown_inn"
        else:
            r.client = clients[r.inn]
            exists = await session.scalar(
                select(Payment.id).where(
                    Payment.client_id == r.client.id,
                    Payment.date == r.day,
                    Payment.amount == r.amount,
                    Payment.doc_number == r.doc,
                )
            )
            r.duplicate = exists is not None
        out.append(r)
    return out, None


def _s(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = " ".join(str(v).split())
    return s[:300] or None


async def import_statement(session: AsyncSession, rows: list[StatementRow], by: str) -> int:
    """Save the matched rows as bank payments (distributed by FIFO). Returns how many were saved."""
    from app.services.ledger import add_payment

    saved = 0
    for r in rows:
        if not r.ok:
            continue
        exists = await session.scalar(
            select(Payment.id).where(
                Payment.client_id == r.client.id, Payment.date == r.day, Payment.amount == r.amount,
                Payment.doc_number == r.doc,
            )
        )  # fmt: skip
        if exists is not None:  # the same statement loaded twice
            continue
        await add_payment(
            session, client_id=r.client.id, amount=r.amount, day=r.day, method="bank", doc_number=r.doc,
            comment=r.purpose, payer_inn=r.inn, by=by,
        )  # fmt: skip
        saved += 1
    return saved
