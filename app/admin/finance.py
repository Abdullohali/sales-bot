"""Admin pages for money and reports: client debts, reconciliation act, bank statement import,
reports with filters, 1C export (TZ §4.2, §4.3, §4.1, §5.1)."""

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO

from fastapi import HTTPException
from openpyxl import Workbook
from openpyxl.styles import Font
from sqladmin import BaseView, expose
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import Response

from app.admin.auth import actor, can_write
from app.admin.i18n import lazy, panel_lang, pt
from app.db.models import Client
from app.db.session import SessionLocal
from app.services import analytics, bank, ledger
from app.services.catalog import InvalidInn, get_company, normalize_inn
from app.services.clock import today_local
from app.services.excel import build_sales_export, export_filename
from app.services.formatting import fmt_date, fmt_money, fmt_qty
from app.services.reports import daily_report, vat_label
from app.services.sales import list_sales

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_RANGE_DAYS = 366
REPORTS = "p.cat.reports"


def _date(value, default):
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _int(value):
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _file(data: bytes, filename: str, media: str = XLSX) -> Response:
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _range(request: Request) -> tuple[date, date]:
    today = today_local()
    d_from = _date(request.query_params.get("from"), today.replace(day=1))
    d_to = _date(request.query_params.get("to"), today)
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    if (d_to - d_from).days > MAX_RANGE_DAYS:
        raise HTTPException(status_code=400, detail=pt("p.err.range"))
    return d_from, d_to


def _cell(value, kind: str) -> str:
    if value is None or value == "":
        return ""
    if kind == analytics.MONEY:
        return fmt_money(value)
    if kind == analytics.QTY:
        return fmt_qty(value)
    return str(value)


class ReportsView(BaseView):
    """All reports on one page: choose a report, period and filters; every report exports to Excel."""

    name = lazy("p.reports")
    icon = "fa-solid fa-chart-line"
    category = lazy(REPORTS)
    main_identity = "reports"

    @expose("/reports/export", methods=["GET"])
    async def export(self, request: Request):
        """Sales lines for a period (one row = one invoice line)."""
        today = today_local()
        d_from = _date(request.query_params.get("from"), today)
        d_to = _date(request.query_params.get("to"), d_from)
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        if (d_to - d_from).days > MAX_RANGE_DAYS:
            raise HTTPException(status_code=400, detail=pt("p.err.range"))
        async with SessionLocal() as session:
            sales = await list_sales(session, d_from, d_to)
        lang = panel_lang()
        return _file(build_sales_export(sales, lang), export_filename(d_from, d_to, lang))

    @expose("/reports/1c", methods=["GET"])
    async def export_1c(self, request: Request):
        d_from, d_to = _range(request)
        async with SessionLocal() as session:
            data = await analytics.export_1c(session, d_from, d_to, panel_lang())
        return _file(data, f"1c_{d_from.isoformat()}_{d_to.isoformat()}.xlsx")

    @expose("/reports", methods=["GET"])
    async def reports(self, request: Request):
        q = request.query_params
        kind = q.get("r") or "daily"
        if kind not in analytics.REPORTS:
            kind = "daily"
        today = today_local()
        lang = panel_lang()
        ctx = {"title": pt("p.reports"), "kind": kind, "kinds": analytics.REPORTS, "today": today.isoformat(),
               "fmt": fmt_money, "cell": _cell, "q": q}  # fmt: skip
        async with SessionLocal() as session:
            ctx.update(await analytics.filter_choices(session))
            if kind == "daily":
                day = _date(q.get("day"), today)
                rep = await daily_report(session, day)
                ctx.update(day=day.isoformat(), rep=rep, vat_title=vat_label(rep.vat_rates, lang),
                           d_from=today.replace(day=1).isoformat(), d_to=today.isoformat())  # fmt: skip
                return await self.templates.TemplateResponse(request, "reports.html", ctx)
            d_from, d_to = _range(request)
            f = analytics.Filters(
                d_from, d_to, _int(q.get("client")), _int(q.get("product")), _int(q.get("courier")),
                "month" if q.get("group") == "month" else "day",
            )  # fmt: skip
            table = await analytics.build(session, kind, f, lang)
        if q.get("xlsx"):
            return _file(analytics.to_xlsx(table), f"{kind}_{d_from.isoformat()}_{d_to.isoformat()}.xlsx")
        ctx.update(table=table, d_from=d_from.isoformat(), d_to=d_to.isoformat(), f=f)
        return await self.templates.TemplateResponse(request, "reports.html", ctx)


class DebtsView(BaseView):
    name = lazy("p.debts")
    icon = "fa-solid fa-hand-holding-dollar"
    category = lazy(REPORTS)

    @expose("/debts", methods=["GET"])
    async def debts(self, request: Request):
        q = request.query_params
        on = _date(q.get("on"), today_local())
        client_id = _int(q.get("client"))
        lang = panel_lang()
        async with SessionLocal() as session:
            rows = await ledger.debts(session, on, client_id=client_id)
            client = await session.get(Client, client_id) if client_id else None
        if q.get("xlsx"):
            table = analytics.debts_table(rows, on, lang)
            if client is not None and rows:
                table.rows += [["", "", "", "", "", ""], [pt("debt.unpaid_title"), "", "", "", "", ""]]
                for d in rows[0].unpaid:
                    label = f"№{d.number}" if d.sale_id else pt("p.f.opening")
                    table.rows.append([f"{label} {fmt_date(d.day)}", d.amount, d.paid, d.unpaid, "", ""])
            return _file(analytics.to_xlsx(table), f"debts_{on.isoformat()}.xlsx")
        return await self.templates.TemplateResponse(
            request,
            "debts.html",
            {"title": pt("p.debts"), "rows": rows, "on": on.isoformat(), "client": client, "fmt": fmt_money,
             "total": sum((r.debt for r in rows), Decimal(0)), "overdue": sum((r.overdue for r in rows), Decimal(0))},
        )  # fmt: skip


class ActView(BaseView):
    name = lazy("p.act")
    icon = "fa-solid fa-scale-unbalanced"
    category = lazy(REPORTS)

    @expose("/act", methods=["GET"])
    async def act(self, request: Request):
        q = request.query_params
        today = today_local()
        d_from = _date(q.get("from"), today.replace(month=1, day=1))
        d_to = _date(q.get("to"), today)
        client_id = _int(q.get("client"))
        lang = panel_lang()
        async with SessionLocal() as session:
            clients = (await session.scalars(select(Client).order_by(Client.name))).all()
            act = await ledger.reconciliation(session, client_id, d_from, d_to) if client_id else None
            company = await get_company(session)
            await session.commit()
        if act is not None and q.get("pdf"):
            from app.services import pdf

            try:
                data = pdf.build_act_pdf(act, company, lang)
            except pdf.FontMissing:
                raise HTTPException(status_code=500, detail=pt("p.err.no_font")) from None
            return _file(data, f"akt_{client_id}_{d_to.isoformat()}.pdf", "application/pdf")
        if act is not None and q.get("xlsx"):
            return _file(_act_xlsx(act, company, lang), f"akt_{client_id}_{d_to.isoformat()}.xlsx")
        return await self.templates.TemplateResponse(
            request,
            "act.html",
            {"title": pt("p.act"), "clients": clients, "client_id": client_id, "act": act, "fmt": fmt_money,
             "d_from": d_from.isoformat(), "d_to": d_to.isoformat(), "company": company},
        )  # fmt: skip


def _act_xlsx(act, company, lang) -> bytes:
    from app.i18n import t
    from app.services.documents import party_of

    ours, theirs = party_of(company), party_of(act.client)
    wb = Workbook()
    ws = wb.active
    ws.title = "Act"
    ws.append([t(lang, "act.title")])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([t(lang, "act.parties", ours=ours.name or "—", theirs=theirs.name or "—")])
    ws.append([t(lang, "act.period", start=fmt_date(act.date_from), end=fmt_date(act.date_to))])
    ws.append([])
    ws.append([t(lang, k) for k in ("act.col.date", "act.col.doc", "act.col.debit", "act.col.credit")])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    ws.append([t(lang, "act.opening"), "", *_saldo(act.opening)])
    for line in act.lines:
        ws.append([
            fmt_date(line.day), t(lang, f"act.kind.{line.kind}", doc=line.doc),
            float(line.debit) if line.debit else None, float(line.credit) if line.credit else None,
        ])  # fmt: skip
    ws.append([t(lang, "act.turnover"), "", float(act.debit), float(act.credit)])
    ws.append([t(lang, "act.closing"), "", *_saldo(act.closing)])
    for row in ws.iter_rows(min_row=6):
        for c in row[2:4]:
            c.number_format = "#,##0.00"
    ws.append([])
    ws.append([ours.name, "", theirs.name])
    ws.append([t(lang, "act.sign"), "", t(lang, "act.sign")])
    ws.append([t(lang, "act.stamp"), "", t(lang, "act.stamp")])
    for col, w in zip("ABCD", (22, 50, 18, 18), strict=True):
        ws.column_dimensions[col].width = w
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _saldo(v) -> list:
    return [float(v), None] if v >= 0 else [None, float(-v)]


class BankImportView(BaseView):
    """Upload a bank statement, check the matched rows, confirm.
    The confirm form carries the rows as plain JSON; every row is checked again on the server
    (client found by INN, positive amount, not a duplicate) before anything is saved."""

    name = lazy("p.bank")
    icon = "fa-solid fa-building-columns"
    category = lazy("p.cat.money")

    def is_accessible(self, request: Request) -> bool:
        return can_write(request)

    @expose("/bank-import", methods=["GET", "POST"])
    async def bank_import(self, request: Request):
        ctx = {"title": pt("p.bank"), "rows": None, "error": None, "saved": None, "fmt": fmt_money, "payload": ""}
        if request.method == "POST":
            form = await request.form()
            async with SessionLocal() as session:
                if form.get("payload"):
                    chosen = {int(x) for x in form.getlist("line") if x.isdigit()}
                    rows = await _rows_from_payload(session, form["payload"], chosen)
                    ctx["saved"] = await bank.import_statement(session, rows, actor(request))
                else:
                    upload = form.get("file")
                    data = await upload.read() if upload and hasattr(upload, "read") else b""
                    if not data:
                        ctx["error"] = pt("p.i.choose")
                    else:
                        rows, err = await bank.parse_statement(session, data, getattr(upload, "filename", "") or "")
                        if err:
                            ctx["error"] = pt(err)
                        else:
                            ctx["rows"] = rows
                            ctx["payload"] = json.dumps([
                                {"line": r.line, "day": r.day.isoformat(), "amount": str(r.amount), "inn": r.inn,
                                 "doc": r.doc, "purpose": r.purpose}
                                for r in rows if r.ok
                            ])  # fmt: skip
        return await self.templates.TemplateResponse(request, "bank_import.html", ctx)


async def _rows_from_payload(session, payload: str, chosen: set[int]) -> list[bank.StatementRow]:
    try:
        items = json.loads(payload)
    except ValueError:
        raise HTTPException(status_code=400) from None
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            line = int(it["line"])
            day = date.fromisoformat(str(it["day"]))
            amount = Decimal(str(it["amount"]))
            inn = normalize_inn(it.get("inn"))
        except (KeyError, TypeError, ValueError, InvalidOperation, InvalidInn):
            continue
        if line not in chosen or amount <= 0 or not inn:
            continue
        client = await session.scalar(select(Client).where(Client.inn == inn))
        if client is None:
            continue
        doc = (str(it.get("doc") or "")[:50]) or None
        purpose = (str(it.get("purpose") or "")[:300]) or None
        row = bank.StatementRow(line, day, amount, inn, doc, purpose, None, client=client)
        out.append(row)
    return out
