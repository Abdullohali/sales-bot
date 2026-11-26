"""PDF files: the invoice (sent to the client from the bot) and the reconciliation act.

A TTF font with Cyrillic and Uzbek letters is required (DejaVu in the Docker image, see Dockerfile);
PDF_FONT in .env may point to another .ttf file."""

import os
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.db.models import Sale
from app.i18n import t
from app.services import documents
from app.services.formatting import fmt_date, fmt_price, fmt_qty

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "C:/Windows/Fonts/arial.ttf",
)
BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


class FontMissing(RuntimeError):
    pass


def _first(paths) -> str | None:
    return next((p for p in paths if p and Path(p).is_file()), None)


@lru_cache
def fonts() -> tuple[str, str]:
    """Registered (regular, bold) font names."""
    regular = _first((os.environ.get("PDF_FONT"), *FONT_CANDIDATES))
    if regular is None:
        raise FontMissing("no TTF font with Cyrillic found: install fonts-dejavu-core or set PDF_FONT")
    pdfmetrics.registerFont(TTFont("DocFont", regular))
    bold = _first((os.environ.get("PDF_FONT_BOLD"), *BOLD_CANDIDATES))
    if bold:
        pdfmetrics.registerFont(TTFont("DocFont-Bold", bold))
        return "DocFont", "DocFont-Bold"
    return "DocFont", "DocFont"


def available() -> bool:
    try:
        fonts()
    except FontMissing:
        return False
    return True


def _styles():
    regular, bold = fonts()
    return (
        ParagraphStyle("n", fontName=regular, fontSize=8, leading=10),
        ParagraphStyle("b", fontName=bold, fontSize=8, leading=10),
        ParagraphStyle("h", fontName=bold, fontSize=13, leading=16, spaceAfter=4),
        ParagraphStyle("c", fontName=regular, fontSize=7, leading=8.5),
    )


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _money(x: Decimal) -> str:
    return fmt_price(x)


def _table_style(font: str, bold: str, total_row: bool = True) -> TableStyle:
    cmds = [
        ("FONTNAME", (0, 0), (-1, -1), font),
        ("FONTNAME", (0, 0), (-1, 0), bold),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF2F7")),
    ]
    if total_row:
        cmds.append(("FONTNAME", (0, -1), (-1, -1), bold))
    return TableStyle(cmds)


def _doc(buf: BytesIO, *, wide: bool) -> SimpleDocTemplate:
    size = landscape(A4) if wide else A4
    return SimpleDocTemplate(buf, pagesize=size, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm,
                             bottomMargin=10 * mm)  # fmt: skip


def build_invoice_pdf(sale: Sale, company, lang: str | None = None) -> bytes:
    n, b, h, c = _styles()
    regular, bold = fonts()
    lines = documents.header_lines(sale, company, lang)
    story = [Paragraph(_esc(lines[0]) + f"  {_esc(documents.badge(sale, lang))}", h)]
    story += [Paragraph(_esc(x), n) for x in lines[1:] if x]
    story.append(Spacer(1, 4 * mm))

    header = [Paragraph(_esc(x), c) for x in documents.table_header(lang)]
    data = [header]
    for row in documents.table_rows(sale, lang):
        cells = []
        for col, v in enumerate(row, start=1):
            if col == documents.QTY_COL:
                v = fmt_qty(v)
            elif col in documents.MONEY_COLS:
                v = _money(v)
            cells.append(Paragraph(_esc(v), c))
        data.append(cells)
    tot = documents.totals(sale)
    total_row = [""] * len(header)
    total_row[1] = Paragraph(_esc(t(lang, "xl.total")), b)
    total_row[8], total_row[10], total_row[11] = _money(tot.ex), _money(tot.vat), _money(tot.total)
    data.append(total_row)
    widths = [8, 52, 30, 12, 14, 16, 20, 20, 25, 14, 20, 25, 21]
    table = Table(data, colWidths=[w * mm for w in widths], repeatRows=1)
    table.setStyle(_table_style(regular, bold))
    story += [table, Spacer(1, 3 * mm)]
    story.append(Paragraph(_esc(t(lang, "inv.total_ex", v=_money(tot.ex))), n))
    story.append(Paragraph(_esc(t(lang, "inv.total_vat", v=_money(tot.vat))), n))
    story.append(Paragraph(_esc(t(lang, "inv.total", v=_money(tot.total))), b))
    story.append(Paragraph("<i>" + _esc(documents.scheme_note(sale, lang)) + "</i>", n))
    if sale.comment:
        story.append(Paragraph(_esc(t(lang, "inv.comment", v=sale.comment)), n))
    story.append(Spacer(1, 8 * mm))
    sign = [
        [Paragraph(_esc(f"{title}: ____________ {name}".rstrip()), n) for title, name in documents.signers(sale, lang)]
    ]
    story.append(Table(sign, colWidths=[68 * mm] * 4))

    buf = BytesIO()
    _doc(buf, wide=True).build(story)
    return buf.getvalue()


def invoice_pdf_filename(sale: Sale, lang: str | None = None) -> str:
    return t(lang, "inv.pdf_file", number=sale.number)


def build_act_pdf(act, company, lang: str | None = None) -> bytes:
    """Reconciliation act (ledger.Act): opening balance, documents, closing balance, signatures."""
    n, b, h, c = _styles()
    regular, bold = fonts()
    ours = documents.party_of(company)
    theirs = documents.party_of(act.client)
    story = [
        Paragraph(_esc(t(lang, "act.title")), h),
        Paragraph(_esc(t(lang, "act.parties", ours=ours.name or "—", theirs=theirs.name or "—")), n),
        Paragraph(_esc(t(lang, "act.period", start=fmt_date(act.date_from), end=fmt_date(act.date_to))), n),
        Spacer(1, 4 * mm),
    ]
    data = [
        [Paragraph(_esc(t(lang, k)), c) for k in ("act.col.date", "act.col.doc", "act.col.debit", "act.col.credit")]
    ]
    data.append([Paragraph(_esc(t(lang, "act.opening")), b), "", *_saldo(act.opening)])
    for line in act.lines:
        doc = t(lang, f"act.kind.{line.kind}", doc=line.doc)
        data.append([fmt_date(line.day), Paragraph(_esc(doc), c), _money(line.debit) if line.debit else "",
                     _money(line.credit) if line.credit else ""])  # fmt: skip
    data.append([Paragraph(_esc(t(lang, "act.turnover")), b), "", _money(act.debit), _money(act.credit)])
    data.append([Paragraph(_esc(t(lang, "act.closing")), b), "", *_saldo(act.closing)])
    table = Table(data, colWidths=[25 * mm, 85 * mm, 35 * mm, 35 * mm], repeatRows=1)
    table.setStyle(_table_style(regular, bold))
    story += [table, Spacer(1, 4 * mm)]
    story.append(Paragraph(_esc(_closing_text(act, ours.name, theirs.name, lang)), n))
    story.append(Spacer(1, 12 * mm))
    sign = [
        [Paragraph(_esc(ours.name or ""), b), Paragraph(_esc(theirs.name or ""), b)],
        [Paragraph(_esc(t(lang, "act.sign")), n), Paragraph(_esc(t(lang, "act.sign")), n)],
        [Paragraph(_esc(t(lang, "act.stamp")), n), Paragraph(_esc(t(lang, "act.stamp")), n)],
    ]
    story.append(Table(sign, colWidths=[90 * mm, 90 * mm]))
    buf = BytesIO()
    _doc(buf, wide=False).build(story)
    return buf.getvalue()


def _saldo(v: Decimal) -> list[str]:
    """Debit column when the client owes us, credit when we owe the client."""
    return [_money(v), ""] if v >= 0 else ["", _money(-v)]


def _closing_text(act, ours: str | None, theirs: str | None, lang: str | None) -> str:
    if act.closing > 0:
        return t(lang, "act.result_debt", debtor=theirs or "—", creditor=ours or "—", v=_money(act.closing))
    if act.closing < 0:
        return t(lang, "act.result_debt", debtor=ours or "—", creditor=theirs or "—", v=_money(-act.closing))
    return t(lang, "act.result_zero")
