"""Our own admin pages for documents: invoice edit / history / return / delete with reason /
ESF status, Didox export, contract files, merging clients, distributing a payment, closing months.

They are linked from the actions of the sqladmin list and detail pages (app/admin/views.py)."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqladmin import BaseView, expose
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from app.admin.auth import actor, can_write
from app.admin.i18n import lazy, panel_lang, pt
from app.db.models import (
    ESF_STATUSES,
    RETURN_REASONS,
    VAT_KINDS,
    Client,
    Contract,
    Courier,
    DeliveryPoint,
    Payment,
    Product,
    Sale,
)
from app.db.session import SessionLocal
from app.services import didox, history, ledger, periods, returns
from app.services.catalog import get_company, merge_clients
from app.services.clock import today_local
from app.services.excel import build_invoice_xlsx, invoice_filename
from app.services.formatting import fmt_money, fmt_price, fmt_qty
from app.services.sales import (
    SaleError,
    get_sale,
    lock_reason,
    mark_checked,
    sale_totals,
    set_esf,
    soft_delete_sale,
    update_sale,
)

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _file(data: bytes, filename: str, media: str) -> Response:
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _guard(request: Request) -> None:
    if not can_write(request):
        raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))


def _date(value, default=None) -> date | None:
    try:
        return date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _dec(value) -> Decimal | None:
    try:
        return Decimal(str(value).replace(" ", "").replace(",", ".")) if value not in (None, "") else None
    except InvalidOperation:
        return None


def _pks(request: Request) -> list[int]:
    return [int(p) for p in request.query_params.get("pks", "").split(",") if p.strip().isdigit()]


def _details(request: Request, identity: str, pk) -> RedirectResponse:
    return RedirectResponse(request.url_for("admin:details", identity=identity, pk=pk), status_code=302)


def _err(e: SaleError) -> str:
    return pt(e.key, **e.params)


class DocumentPages(BaseView):
    name = lazy("p.invoices")
    icon = "fa-solid fa-file-invoice"

    def is_visible(self, request: Request) -> bool:
        return False

    # ---------- invoice: edit ----------

    async def _edit_context(self, session, sale: Sale, error: str | None = None) -> dict:
        clients = (await session.scalars(select(Client).where(Client.active.is_(True)).order_by(Client.name))).all()
        if sale.client not in clients:
            clients = [sale.client, *clients]
        products = (await session.scalars(select(Product).where(Product.active.is_(True)).order_by(Product.name))).all()
        current = {i.product for i in sale.items}
        products = [*[p for p in current if p not in products], *products]
        couriers = (await session.scalars(select(Courier).where(Courier.active.is_(True)).order_by(Courier.name))).all()
        if sale.courier not in couriers:
            couriers = [sale.courier, *couriers]
        points = (await session.scalars(select(DeliveryPoint).order_by(DeliveryPoint.name))).all()
        contracts = (await session.scalars(select(Contract).order_by(Contract.date.desc()))).all()
        lock = await lock_reason(session, sale)
        status, amount, paid = await ledger.sale_status(session, sale)
        return {
            "title": pt("p.inv.edit_title", number=sale.number),
            "sale": sale,
            "clients": clients,
            "products": products,
            "couriers": couriers,
            "points": points,
            "contracts": contracts,
            "vat_kinds": VAT_KINDS,
            "esf_statuses": ESF_STATUSES,
            "lock": pt(lock) if lock else None,
            "error": error,
            "totals": sale_totals(sale),
            "pay_status": status,
            "pay_amount": amount,
            "paid": paid,
            "fmt": fmt_money,
            "fmt_price": fmt_price,
            "fmt_qty": fmt_qty,
        }

    @expose("/invoice/{pk}/edit", methods=["GET", "POST"])
    async def invoice_edit(self, request: Request):
        pk = int(request.path_params["pk"])
        async with SessionLocal() as session:
            sale = await get_sale(session, pk)
            if sale is None:
                raise HTTPException(status_code=404)
            error = None
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                what = form.get("what")
                try:
                    if what == "esf":
                        await set_esf(session, sale, status=form.get("esf_status") or "not_issued",
                                      number=(form.get("esf_number") or "").strip(),
                                      esf_date=_date(form.get("esf_date")), by=actor(request))  # fmt: skip
                    elif what == "check":
                        await mark_checked(session, sale, actor(request))
                    else:
                        header = {
                            "sale_date": _date(form.get("sale_date"), sale.sale_date),
                            "client_id": _int(form.get("client_id")) or sale.client_id,
                            "delivery_point_id": _int(form.get("delivery_point_id")),
                            "contract_id": _int(form.get("contract_id")),
                            "courier_id": _int(form.get("courier_id")) or sale.courier_id,
                            "vat_scheme": form.get("vat_scheme") or sale.vat_scheme,
                            "poa_number": (form.get("poa_number") or "").strip() or None,
                            "poa_date": _date(form.get("poa_date")),
                            "poa_person": (form.get("poa_person") or "").strip() or None,
                            "poa_pinfl": (form.get("poa_pinfl") or "").strip() or None,
                            "director": (form.get("director") or "").strip() or None,
                            "chief_accountant": (form.get("chief_accountant") or "").strip() or None,
                            "released_by": (form.get("released_by") or "").strip() or None,
                            "comment": (form.get("comment") or "").strip() or None,
                        }
                        items = []
                        for lid, prod, qty, price, kind in zip(
                            form.getlist("line_id"), form.getlist("product_id"), form.getlist("qty"),
                            form.getlist("price"), form.getlist("vat_kind"), strict=False,
                        ):  # fmt: skip
                            if not prod and not qty and not price:
                                continue
                            q, p = _dec(qty), _dec(price)
                            if _int(prod) is None or q is None or p is None:
                                raise SaleError("p.err.bad_line")
                            items.append({"id": _int(lid), "product_id": int(prod), "qty": q, "entered_price": p,
                                          "vat_kind": kind or "12"})  # fmt: skip
                        await update_sale(session, sale, actor=actor(request), header=header, items=items)
                    return RedirectResponse(request.url_for("admin:view-invoice_edit", pk=pk), status_code=302)
                except SaleError as e:
                    await session.rollback()
                    error = _err(e)
                    sale = await get_sale(session, pk)
            ctx = await self._edit_context(session, sale, error)
        return await self.templates.TemplateResponse(request, "invoice_edit.html", ctx)

    # ---------- invoice: history, files ----------

    @expose("/invoice/{pk}/history", methods=["GET"])
    async def invoice_history(self, request: Request):
        pk = int(request.path_params["pk"])
        async with SessionLocal() as session:
            sale = await get_sale(session, pk)
            if sale is None:
                raise HTTPException(status_code=404)
            rows = await history.history(session, pk)
        entries = [(h, history.diff(h.before, h.after)) for h in rows]
        return await self.templates.TemplateResponse(
            request,
            "invoice_history.html",
            {"title": pt("p.inv.history_title", number=sale.number), "sale": sale, "entries": entries},
        )

    @expose("/invoice/{pk}/pdf", methods=["GET"])
    async def invoice_pdf(self, request: Request):
        from app.services import pdf

        async with SessionLocal() as session:
            sale = await get_sale(session, int(request.path_params["pk"]))
            if sale is None:
                raise HTTPException(status_code=404)
            company = await get_company(session)
            await session.commit()
        lang = panel_lang()
        try:
            data = pdf.build_invoice_pdf(sale, company, lang)
        except pdf.FontMissing:
            raise HTTPException(status_code=500, detail=pt("p.err.no_font")) from None
        return _file(data, pdf.invoice_pdf_filename(sale, lang), "application/pdf")

    @expose("/invoice/{pk}/xlsx", methods=["GET"])
    async def invoice_xlsx(self, request: Request):
        async with SessionLocal() as session:
            sale = await get_sale(session, int(request.path_params["pk"]))
            if sale is None:
                raise HTTPException(status_code=404)
            company = await get_company(session)
            await session.commit()
        lang = panel_lang()
        return _file(build_invoice_xlsx(sale, company, lang), invoice_filename(sale, lang), XLSX)

    # ---------- invoice: return ----------

    @expose("/invoice/{pk}/return", methods=["GET", "POST"])
    async def invoice_return(self, request: Request):
        pk = int(request.path_params["pk"])
        async with SessionLocal() as session:
            sale = await get_sale(session, pk)
            if sale is None:
                raise HTTPException(status_code=404)
            error = None
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                lines = {}
                for item in sale.items:
                    q = _dec(form.get(f"qty_{item.id}"))
                    if q:
                        lines[item.id] = q
                try:
                    ret = await returns.create_return(
                        session, sale, lines=lines, reason=form.get("reason") or "other", by=actor(request),
                        day=_date(form.get("date"), today_local()), comment=form.get("comment"),
                    )  # fmt: skip
                    return _details(request, "return", ret.id)
                except SaleError as e:
                    await session.rollback()
                    error = _err(e)
                    sale = await get_sale(session, pk)
            done = await returns.returned_qty(session, pk)
        rows = [(i, i.qty - done.get(i.id, Decimal(0))) for i in sale.items]
        return await self.templates.TemplateResponse(
            request,
            "invoice_return.html",
            {"title": pt("p.ret.title", number=sale.number), "sale": sale, "rows": rows, "reasons": RETURN_REASONS,
             "today": today_local().isoformat(), "error": error, "fmt_qty": fmt_qty, "fmt": fmt_money},
        )  # fmt: skip

    # ---------- invoices: delete with a reason, ESF status ----------

    @expose("/invoices/delete", methods=["GET", "POST"])
    async def invoices_delete(self, request: Request):
        pks = _pks(request)
        if request.method == "POST":
            _guard(request)
            form = await request.form()
            reason = (form.get("reason") or "").strip()
            if not reason:
                return await self._delete_page(request, pks, pt("p.err.reason_required"))
            errors = []
            async with SessionLocal() as session:
                for pk in pks:
                    status = await soft_delete_sale(session, pk, by=actor(request), reason=reason)
                    if status.startswith("lock."):
                        sale = await session.get(Sale, pk)
                        errors.append(f"№{sale.number}: {pt(status)}")
            if errors:
                return await self._delete_page(request, pks, " ".join(errors))
            return RedirectResponse(request.url_for("admin:list", identity="sale"), status_code=302)
        return await self._delete_page(request, pks)

    async def _delete_page(self, request: Request, pks: list[int], error: str | None = None):
        async with SessionLocal() as session:
            sales = (await session.scalars(select(Sale).where(Sale.id.in_(pks)).order_by(Sale.number))).all()
        return await self.templates.TemplateResponse(
            request,
            "invoices_delete.html",
            {"title": pt("p.action.soft_delete"), "sales": sales, "pks": ",".join(map(str, pks)), "error": error},
        )

    @expose("/invoices/esf", methods=["GET", "POST"])
    async def invoices_esf(self, request: Request):
        pks = _pks(request)
        async with SessionLocal() as session:
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                status = form.get("esf_status")
                if status not in ESF_STATUSES:
                    raise HTTPException(status_code=400)
                for pk in pks:
                    sale = await session.get(Sale, pk)
                    if sale is not None:
                        # one invoice: the typed ESF number; several: each keeps its own number
                        typed = (form.get("esf_number") or "").strip() if len(pks) == 1 else ""
                        await set_esf(
                            session,
                            sale,
                            status=status,
                            number=typed or sale.esf_number,
                            esf_date=_date(form.get("esf_date"), sale.esf_date),
                            by=actor(request),
                        )
                return RedirectResponse(request.url_for("admin:list", identity="sale"), status_code=302)
            sales = (await session.scalars(select(Sale).where(Sale.id.in_(pks)).order_by(Sale.number))).all()
        return await self.templates.TemplateResponse(
            request,
            "invoices_esf.html",
            {"title": pt("p.action.esf"), "sales": sales, "pks": ",".join(map(str, pks)), "statuses": ESF_STATUSES},
        )

    # ---------- Didox export ----------

    @expose("/didox-export", methods=["GET"])
    async def didox_export(self, request: Request):
        pks = _pks(request)
        fmt = request.query_params.get("format", "")
        async with SessionLocal() as session:
            if pks:
                sales = [s for s in [await get_sale(session, pk) for pk in pks] if s and not s.is_deleted]
            else:
                d_from = _date(request.query_params.get("from"), today_local())
                d_to = _date(request.query_params.get("to"), d_from)
                from app.services.sales import list_sales

                sales = await list_sales(session, d_from, d_to)
                if request.query_params.get("unsigned"):
                    sales = [s for s in sales if s.esf_status != "signed"]
            company = await get_company(session)
            await session.commit()
        if fmt not in ("xlsx", "json"):
            return await self.templates.TemplateResponse(
                request,
                "didox_export.html",
                {"title": pt("p.action.didox"), "sales": sales, "pks": ",".join(map(str, pks)),
                 "today": today_local().isoformat(), "fmt": fmt_money, "totals": sale_totals},
            )  # fmt: skip
        stamp = today_local().isoformat()
        if fmt == "json":
            return _file(didox.build_json(sales, company), f"didox_{stamp}.json", "application/json")
        return _file(didox.build_xlsx(sales, company), f"didox_{stamp}.xlsx", XLSX)

    # ---------- contract file ----------

    @expose("/contract-file/{pk}", methods=["GET"])
    async def contract_file(self, request: Request):
        async with SessionLocal() as session:
            c = await session.scalar(
                select(Contract)
                .where(Contract.id == int(request.path_params["pk"]))
                .options(selectinload(Contract.client))
                .execution_options(populate_existing=True)
            )
            data = c.file_data if c else None
            if c is not None and data is None:
                await session.refresh(c, ["file_data"])
                data = c.file_data
        if not data:
            raise HTTPException(status_code=404)
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="contract_{c.id}.pdf"'})  # fmt: skip

    # ---------- clients: merge duplicates ----------

    @expose("/clients/merge", methods=["GET", "POST"])
    async def merge_clients(self, request: Request):
        pks = _pks(request)
        async with SessionLocal() as session:
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                target = await session.get(Client, _int(form.get("target")) or 0)
                if target is None:
                    raise HTTPException(status_code=400)
                for pk in pks:
                    if pk != target.id:
                        source = await session.get(Client, pk)
                        if source is not None:
                            await merge_clients(session, source, target)
                return _details(request, "client", target.id)
            sources = (await session.scalars(select(Client).where(Client.id.in_(pks)))).all()
            targets = (await session.scalars(select(Client).where(Client.active.is_(True)).order_by(Client.name))).all()
        return await self.templates.TemplateResponse(
            request,
            "merge_clients.html",
            {"title": pt("p.action.merge"), "sources": sources, "targets": targets, "pks": ",".join(map(str, pks))},
        )

    # ---------- payment: manual distribution ----------

    @expose("/payment/{pk}/allocate", methods=["GET", "POST"])
    async def payment_allocate(self, request: Request):
        pk = int(request.path_params["pk"])
        async with SessionLocal() as session:
            payment = await session.scalar(
                select(Payment)
                .where(Payment.id == pk)
                .options(selectinload(Payment.allocations), selectinload(Payment.client))
                .execution_options(populate_existing=True)
            )
            if payment is None:
                raise HTTPException(status_code=404)
            error = None
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                try:
                    if form.get("auto"):
                        await ledger.reset_to_auto(session, payment)
                    else:
                        shares = {}
                        for key, value in form.items():
                            if key.startswith("doc_") and _dec(value):
                                sid = key[4:]
                                shares[None if sid == "opening" else int(sid)] = _dec(value)
                        await ledger.set_manual_allocation(session, payment, shares)
                    return _details(request, "payment", pk)
                except SaleError as e:
                    await session.rollback()
                    error = _err(e)
                    payment = await session.get(Payment, pk)
            docs = await ledger.client_docs(session, payment.client_id)
            mine = {a.sale_id: a.amount for a in payment.allocations}
            paid = await ledger.paid_by_sale(session, [d.sale_id for d in docs if d.sale_id])
        rows = []
        for d in docs:
            own = mine.get(d.sale_id, Decimal(0))
            other = (paid.get(d.sale_id, Decimal(0)) if d.sale_id else Decimal(0)) - (own if d.sale_id else 0)
            rows.append((d, own, max(d.amount - other, Decimal(0))))
        return await self.templates.TemplateResponse(
            request,
            "payment_allocate.html",
            {"title": pt("p.pay.allocate_title", id=payment.id), "payment": payment, "rows": rows, "error": error,
             "fmt": fmt_money},
        )  # fmt: skip


class PeriodsView(BaseView):
    """Closing months (TZ §3.4): accountants close, only an admin may reopen."""

    name = lazy("p.periods")
    icon = "fa-solid fa-lock"
    category = lazy("p.cat.docs")

    @expose("/periods", methods=["GET", "POST"])
    async def periods(self, request: Request):
        from app.admin.auth import is_admin

        error = None
        async with SessionLocal() as session:
            if request.method == "POST":
                _guard(request)
                form = await request.form()
                month = _date((form.get("month") or "") + "-01")
                if month is None:
                    error = pt("p.err.bad_date")
                elif form.get("reopen"):
                    if not is_admin(request):
                        raise HTTPException(status_code=403, detail=pt("p.err.admin_only"))
                    await periods.reopen_month(session, month)
                else:
                    await periods.close_month(session, month, actor(request))
                if error is None:
                    return RedirectResponse(request.url_for("admin:view-periods"), status_code=302)
            rows = await periods.closed_months(session)
        last = today_local().replace(day=1)
        prev = (last - timedelta(days=1)).replace(day=1)
        return await self.templates.TemplateResponse(
            request,
            "periods.html",
            {"title": pt("p.periods"), "rows": rows, "suggest": prev.strftime("%Y-%m"), "error": error},
        )
