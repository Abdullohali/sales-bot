"""Contents of the printed invoice, shared by the Excel and PDF files: the fields of a Didox ESF."""

from dataclasses import dataclass
from decimal import Decimal

from app.db.models import ORIGIN, VAT_INCL, Sale
from app.i18n import t
from app.services.formatting import fmt_date
from app.services.sales import item_amounts, sale_totals, scheme_note_key
from app.services.vat import Amounts


@dataclass
class Party:
    name: str | None = None
    inn: str | None = None
    address: str | None = None
    bank_account: str | None = None
    mfo: str | None = None
    bank_name: str | None = None
    vat_reg_code: str | None = None


def party_of(obj) -> Party:
    """Company settings / client / anything with the same attribute names."""
    name = getattr(obj, "legal_name", None) or getattr(obj, "name", None)
    return Party(name, *(getattr(obj, f, None) for f in ("inn", "address", "bank_account", "mfo", "bank_name",
                                                           "vat_reg_code")))  # fmt: skip


def party_lines(label_key: str, p: Party, lang: str | None) -> list[str]:
    first = t(lang, label_key, name=p.name or "—") + (t(lang, "xl.inn", inn=p.inn) if p.inn else "")
    details = []
    if p.address:
        details.append(t(lang, "inv.address", v=p.address))
    if p.bank_account:
        details.append(t(lang, "inv.bank", account=p.bank_account, mfo=p.mfo or "—", bank=p.bank_name or "—"))
    if p.vat_reg_code:
        details.append(t(lang, "inv.vat_code", v=p.vat_reg_code))
    return [first, "; ".join(details)]


def header_lines(sale: Sale, company, lang: str | None) -> list[str]:
    """Fixed number of lines (empty when there is nothing to show) so the table always starts at the same row."""
    lines = [t(lang, "inv.title", number=sale.number, date=fmt_date(sale.sale_date))]
    c = sale.contract
    lines.append(t(lang, "inv.contract", number=c.number, date=fmt_date(c.date)) if c else "")
    lines += party_lines("xl.supplier", party_of(company), lang)
    lines += party_lines("xl.buyer", party_of(sale.client), lang)
    p = sale.delivery_point
    lines.append(
        t(lang, "inv.point", name=p.name, address=f", {p.address}" if p.address else "") if p is not None else ""
    )
    if sale.poa_number:
        pinfl = t(lang, "inv.pinfl", v=sale.poa_pinfl) if sale.poa_pinfl else ""
        lines.append(t(lang, "inv.poa", number=sale.poa_number, date=fmt_date(sale.poa_date) if sale.poa_date else "—",
                       person=sale.poa_person or "—", pinfl=pinfl))  # fmt: skip
    else:
        lines.append("")
    lines.append(t(lang, "xl.courier", name=sale.courier.name))
    lines.append(t(lang, "xl.deleted") if sale.is_deleted else "")
    return lines


TABLE_KEYS = (
    "col.n", "col.product", "col.ikpu", "col.unit", "col.unit_code", "col.qty", "col.price", "col.price_ex",
    "col.sum_ex", "col.vat_rate", "col.vat_sum", "col.sum_total", "col.origin",
)  # fmt: skip
MONEY_COLS = (7, 8, 9, 11, 12)  # 1-based
QTY_COL = 6
TEXT_COLS = (3, 5)


def table_header(lang: str | None) -> list[str]:
    return [t(lang, k) for k in TABLE_KEYS]


def vat_kind_label(kind: str, lang: str | None) -> str:
    key = f"vat_kind.{kind}"
    label = t(lang, key)
    return label if label != key else f"{kind}%"


def table_rows(sale: Sale, lang: str | None) -> list[list]:
    rows = []
    for n, i in enumerate(sale.items, start=1):
        a = item_amounts(i)
        rows.append([
            n, i.product.title, i.product.ikpu or "", i.product.unit, i.product.unit_code or "", i.qty,
            i.entered_price.quantize(Decimal("0.01")), i.price_ex_vat.quantize(Decimal("0.01")), a.ex,
            vat_kind_label(i.vat_kind, lang), a.vat, a.total, t(lang, f"origin.{ORIGIN}"),
        ])  # fmt: skip
    return rows


def totals(sale: Sale) -> Amounts:
    return sale_totals(sale)


def scheme_note(sale: Sale, lang: str | None) -> str:
    return t(lang, scheme_note_key(sale))


def badge(sale: Sale, lang: str | None) -> str:
    return t(lang, "scheme.incl" if sale.vat_scheme == VAT_INCL else "scheme.plus")


def signers(sale: Sale, lang: str | None) -> list[tuple[str, str]]:
    return [
        (t(lang, "inv.director"), sale.director or ""),
        (t(lang, "inv.accountant"), sale.chief_accountant or ""),
        (t(lang, "inv.released"), sale.released_by or ""),
        (t(lang, "inv.received"), sale.poa_person or ""),
    ]
