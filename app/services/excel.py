"""Excel files: invoice (§5.4), sales export (§5.5), product template and import (§5.7)."""

from datetime import date
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter

from app.db.models import Sale
from app.i18n import t
from app.services import documents, importer
from app.services.formatting import fmt_date
from app.services.sales import item_amounts

MONEY_FMT = "#,##0.00"
QTY_FMT = "#,##0.###"
TEXT_FMT = "@"
THIN = Side(style="thin")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
BOLD = Font(bold=True)


def _to_bytes(wb: Workbook) -> bytes:
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _num(x: Decimal) -> float | int:
    """openpyxl writes Decimal fine, but normalise to keep cells numeric and clean."""
    return int(x) if x == x.to_integral_value() else float(x)


def _widths(ws, widths: list[int]) -> None:
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


# ---------- invoice ----------


def invoice_filename(sale: Sale, lang: str | None = None) -> str:
    return t(lang, "xl.invoice_file", id=sale.number)


HEADER_ROW = 12  # documents.header_lines() always gives 10 lines


def build_invoice_xlsx(sale: Sale, company, lang: str | None = None) -> bytes:
    """`company`: CompanySettings (or anything with name / inn / address / bank fields)."""
    wb = Workbook()
    ws = wb.active
    ws.title = t(lang, "xl.invoice_sheet", id=sale.number)[:31]  # Excel sheet title limit

    for r, line in enumerate(documents.header_lines(sale, company, lang), start=1):
        if line:
            ws.cell(row=r, column=1, value=line)
    ws["A1"].font = Font(bold=True, size=14)
    ws.cell(row=1, column=9, value=documents.badge(sale, lang)).font = BOLD
    if sale.is_deleted:
        ws["A10"].font = Font(bold=True, color="C00000")

    header = documents.table_header(lang)
    for col, title in enumerate(header, start=1):
        c = ws.cell(row=HEADER_ROW, column=col, value=title)
        c.font = BOLD
        c.border = BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    r = HEADER_ROW
    for values in documents.table_rows(sale, lang):
        r += 1
        for col, v in enumerate(values, start=1):
            c = ws.cell(row=r, column=col, value=_num(v) if isinstance(v, Decimal) else v)
            c.border = BORDER
        for col in documents.TEXT_COLS:
            ws.cell(row=r, column=col).number_format = TEXT_FMT
        ws.cell(row=r, column=documents.QTY_COL).number_format = QTY_FMT
        for col in documents.MONEY_COLS:
            ws.cell(row=r, column=col).number_format = MONEY_FMT

    tot = documents.totals(sale)
    r += 1
    ws.cell(row=r, column=2, value=t(lang, "xl.total")).font = BOLD
    for col, v in ((9, tot.ex), (11, tot.vat), (12, tot.total)):
        c = ws.cell(row=r, column=col, value=_num(v))
        c.font = BOLD
        c.number_format = MONEY_FMT
    for col in range(1, len(header) + 1):
        ws.cell(row=r, column=col).border = BORDER

    r += 1
    ws.cell(row=r, column=2, value=documents.scheme_note(sale, lang)).font = Font(italic=True)
    if sale.comment:
        r += 1
        ws.cell(row=r, column=2, value=t(lang, "inv.comment", v=sale.comment))
    r += 2
    for title, name in documents.signers(sale, lang):
        ws.cell(row=r, column=2, value=f"{title}: ________________ {name}".rstrip())
        r += 1

    _widths(ws, [5, 32, 20, 7, 9, 10, 13, 13, 16, 10, 14, 16, 16])
    return _to_bytes(wb)


# ---------- sales export ----------

EXPORT_COLUMNS = [
    "col.date", "col.invoice_no", "col.client", "col.client_inn", "col.courier", "col.product", "col.ikpu", "col.unit",
    "col.qty", "col.price_ex", "col.sum_ex", "vat", "col.sum_total", "col.unit_code", "col.vat_rate", "col.scheme",
    "col.esf",
]  # fmt: skip


def export_header(lang: str | None = None) -> list[str]:
    return [t(lang, key) for key in EXPORT_COLUMNS]


def export_filename(date_from: date, date_to: date | None = None, lang: str | None = None) -> str:
    period = fmt_date(date_from)
    if date_to and date_to != date_from:
        period = f"{fmt_date(date_from)}_{fmt_date(date_to)}"
    return t(lang, "xl.export_file", period=period)


def build_sales_export(sales: list[Sale], lang: str | None = None) -> bytes:
    """One row = one invoice line."""
    wb = Workbook()
    ws = wb.active
    ws.title = t(lang, "xl.sales_sheet")
    ws.append(export_header(lang))
    for c in ws[1]:
        c.font = BOLD
    for s in sales:
        for item in s.items:
            a = item_amounts(item)
            ws.append([
                fmt_date(s.sale_date),
                s.number,
                s.client.name,
                s.client.inn or "",
                s.courier.name,
                item.product.name,
                item.product.ikpu or "",
                item.product.unit,
                _num(item.qty),
                _num(item.price_ex_vat.quantize(Decimal("0.01"))),
                _num(a.ex),
                _num(a.vat),
                _num(a.total),
                item.product.unit_code or "",
                documents.vat_kind_label(item.vat_kind, lang),
                documents.badge(s, lang),
                t(lang, f"esf.{s.esf_status}"),
            ])  # fmt: skip
            row = ws.max_row
            for col in (4, 7, 14):  # INN, IKPU, unit code: digit codes stay text
                ws.cell(row=row, column=col).number_format = TEXT_FMT
            ws.cell(row=row, column=9).number_format = QTY_FMT
            for col in (10, 11, 12, 13):
                ws.cell(row=row, column=col).number_format = MONEY_FMT
    ws.freeze_panes = "A2"
    _widths(ws, [12, 12, 28, 16, 18, 28, 20, 7, 10, 14, 16, 14, 16, 10, 10, 12, 14])
    return _to_bytes(wb)


# ---------- product template / import (kept for existing callers; see app/services/importer.py) ----------


def template_filename(lang: str | None = None) -> str:
    return importer.template_filename("products", lang)


def build_products_template(lang: str | None = None) -> bytes:
    return importer.build_template("products", lang)


def parse_products_xlsx(data: bytes, lang: str | None = None) -> tuple[list[dict], list[str]]:
    res = importer.parse("products", data, "products.xlsx", lang)
    return res.rows, res.errors
