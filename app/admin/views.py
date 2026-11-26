"""Admin panel list/edit pages (sqladmin).

Roles (TZ §5.3): accountant and admin work with documents, payments, directories and prices;
only the admin manages panel users, bot users (staff, couriers) and company settings.
Hard delete is admin-only and only for rows nothing refers to; invoices are never hard-deleted.
"""

import re
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from markupsafe import Markup, escape
from sqladmin import ModelView, action
from sqladmin.filters import BooleanFilter, OperationColumnFilter
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload
from starlette.requests import Request
from starlette.responses import RedirectResponse
from wtforms import FileField, PasswordField, SelectField
from wtforms.validators import Optional

from app.admin.auth import ROLES, actor, can_write, current_user, hash_password, is_admin
from app.admin.i18n import lazy, pt
from app.db.models import (
    ESF_STATUSES,
    PAYMENT_METHODS,
    VAT_KINDS,
    AdminUser,
    Client,
    CompanySettings,
    ContainerMovement,
    Contract,
    Courier,
    DailyPrice,
    DeliveryPoint,
    OpeningBalance,
    Payment,
    PaymentAllocation,
    Product,
    Return,
    ReturnItem,
    Sale,
    SaleItem,
    Staff,
    Unit,
)
from app.services import periods
from app.services.catalog import (
    CLIENT_REQUIRED,
    STAFF_ROLES,
    InvalidInn,
    _ready_cond,
    apply_unit,
    delete_blocker,
    ikpu_valid,
    inn_owner,
    normalize_inn,
    normalize_phone,
    normalize_unit,
    revoke_staff_access,
    strict,
    sync_unit,
)
from app.services.formatting import fmt_money

DOCS = lazy("p.cat.docs")
DIRS = lazy("p.cat.dirs")
MONEY = lazy("p.cat.money")
SETTINGS = lazy("p.cat.settings")


class ActiveFilter(BooleanFilter):
    """sqladmin's BooleanFilter with translated All / Yes / No."""

    async def lookups(self, request, model, run_query):
        return [("all", pt("p.all")), ("true", pt("p.yes")), ("false", pt("p.no"))]


class ReadyFilter:
    """Complete for an ESF (IKPU + unit code / INN + bank details) or not (TZ §2)."""

    has_operator = False
    template = "sqladmin/filters/lookup_filter.html"

    def __init__(self, title) -> None:
        self.title = title
        self.parameter_name = "esf_ready"

    async def lookups(self, request, model, run_query):
        return [("all", pt("p.all")), ("true", pt("p.ready.yes")), ("false", pt("p.ready.no"))]

    async def get_filtered_query(self, query, value, model):
        cond = _ready_cond(model)
        if value == "true":
            return query.filter(cond)
        if value == "false":
            return query.filter(~cond)
        return query


class ChoiceFilter:
    """Filter by one of fixed string values (ESF status, VAT scheme, payment method)."""

    has_operator = False
    template = "sqladmin/filters/lookup_filter.html"

    def __init__(self, column, title, choices: list[tuple[str, str]]) -> None:
        self.column = column
        self.title = title
        self.parameter_name = column.key
        self.choices = choices

    async def lookups(self, request, model, run_query):
        return [("all", pt("p.all")), *[(v, pt(k)) for v, k in self.choices]]

    async def get_filtered_query(self, query, value, model):
        if value in (None, "", "all", "__all"):
            return query
        return query.filter(self.column == value)


class DateFilter(OperationColumnFilter):
    """sqladmin's OperationColumnFilter with translated operation names."""

    input_type = "date"  # our operation_filter.html shows a date picker

    def get_operation_options(self, column_obj):
        return [(op, pt(f"p.op.{op}")) for op, _ in super().get_operation_options(column_obj)]


class LocalizedView:
    """sqladmin builds the search placeholder with ", ".join(labels): lazy labels must become str first."""

    def search_placeholder(self) -> str:
        return ", ".join(str(self._column_labels.get(f, f)) for f in self._search_fields)


class FileImport:
    """Adds the "Import from file" button and modal to the list page."""

    list_template = "list_import.html"
    import_kind: str = ""


class SafeDelete:
    """Hard delete for admins only, and only when nothing references the row
    (`catalog.delete_blocker`). Rows used in invoices must be deactivated instead;
    the reason is shown on the list page. The database foreign keys are the last line of defence."""

    can_delete = True

    def _can_delete_any(self, request: Request) -> bool:
        return is_admin(request) and super()._can_delete_any(request)

    async def check_can_delete(self, request: Request, model) -> bool:
        return is_admin(request) and await super().check_can_delete(request, model)

    async def on_model_delete(self, model, request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(status_code=403, detail=pt("p.err.admin_only"))
        async with self.session_maker() as session:
            blocker = await delete_blocker(session, model, by_username=current_user(request))
        if blocker is not None:
            key, params = blocker
            raise ValueError(pt(key, **params))
        await super().on_model_delete(model, request)

    async def delete_model(self, request: Request, pk) -> None:
        """Bulk delete: sqladmin stops at the first error, leaving the rest of the selection untouched.
        Here blocked rows are skipped, the others are deleted, and all reasons are reported together
        after the last selected row (the list page shows them as one error)."""
        errors: list[str] = getattr(request.state, "delete_errors", [])
        request.state.delete_errors = errors
        try:
            await super().delete_model(request, pk)
        except ValueError as e:
            errors.append(str(e))
        pks = [p for p in request.query_params.get("pks", "").split(",") if p]
        if errors and (not pks or str(pk) == pks[-1]):
            raise ValueError(" ".join(dict.fromkeys(errors)))


class WriteGuard(SafeDelete):
    """Accountants and admins may change data (TZ §5.3); anyone else logged in only browses."""

    can_import = False

    def _guard(self, request: Request) -> None:
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))

    async def insert_model(self, request: Request, data: dict):
        self._guard(request)
        return await super().insert_model(request, data)

    async def update_model(self, request: Request, pk: str, data: dict):
        self._guard(request)
        return await super().update_model(request, pk, data)


class AdminOnly(SafeDelete):
    """Users and settings: administrators only."""

    def is_accessible(self, request: Request) -> bool:
        return is_admin(request)

    def is_visible(self, request: Request) -> bool:
        return is_admin(request)


def _problems(model) -> Markup:
    problems = model.esf_problems
    if not problems:
        return Markup('<span class="text-success">✓</span>')
    return Markup('<span class="text-warning" title="{}">⚠ {}</span>').format(
        ", ".join(pt(k) for k in problems), ", ".join(pt(k) for k in problems)
    )


def _vat_kind_choices():
    return [(k, lazy(f"vat_kind.{k}")) for k in VAT_KINDS]


def _scheme_choices():
    return [("plus", lazy("scheme.plus")), ("incl", lazy("scheme.incl"))]


def _digits(value, length: int, key: str) -> str | None:
    s = re.sub(r"\s", "", str(value or ""))
    if not s:
        return None
    if not s.isdigit() or len(s) != length:
        raise ValueError(pt(key))
    return s


def _money(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(" ", "").replace(",", "."))
    except InvalidOperation:
        raise ValueError(pt("p.err.bad_number")) from None


# ---------- directories ----------


class UnitAdmin(LocalizedView, WriteGuard, ModelView, model=Unit):
    name = lazy("p.unit")
    name_plural = lazy("p.units")
    icon = "fa-solid fa-ruler"
    category = DIRS
    column_list = [Unit.id, Unit.name, Unit.code, Unit.active]
    column_searchable_list = [Unit.name, Unit.code]
    column_labels = {Unit.name: lazy("p.f.name"), Unit.code: lazy("p.f.didox_code"), Unit.active: lazy("p.f.active")}
    form_columns = [Unit.name, Unit.code, Unit.active]
    form_args = {"code": {"description": lazy("p.f.didox_code_hint")}}

    async def on_model_change(self, data: dict, model: Unit, is_created: bool, request: Request) -> None:
        data["name"] = normalize_unit(data.get("name"))
        if not data["name"]:
            raise ValueError(pt("p.err.required"))
        data["code"] = (data.get("code") or "").strip() or None

    async def after_model_change(self, data: dict, model: Unit, is_created: bool, request: Request) -> None:
        async with self.session_maker() as session:
            unit = await session.get(Unit, model.id)
            await sync_unit(session, unit)
            await session.commit()


class ClientAdmin(FileImport, LocalizedView, WriteGuard, ModelView, model=Client):
    import_kind = "clients"
    name = lazy("p.client")
    name_plural = lazy("p.clients")
    icon = "fa-solid fa-store"
    category = DIRS
    column_list = [Client.id, Client.name, Client.legal_name, Client.inn, Client.default_vat_scheme, "esf_problems",
                   Client.active]  # fmt: skip
    column_searchable_list = [Client.name, Client.legal_name, Client.inn]
    column_sortable_list = [Client.name, Client.inn, Client.active]
    column_filters = [ActiveFilter(Client.active, title=lazy("p.f.active")), ReadyFilter(lazy("p.f.esf_ready"))]
    column_default_sort = [(Client.name, False)]
    column_labels = {
        Client.name: lazy("p.f.short_name"),
        Client.legal_name: lazy("p.f.legal_name"),
        Client.inn: lazy("p.f.inn"),
        Client.address: lazy("p.f.address"),
        Client.bank_account: lazy("p.f.bank_account"),
        Client.mfo: lazy("p.f.mfo"),
        Client.bank_name: lazy("p.f.bank_name"),
        Client.vat_reg_code: lazy("p.f.vat_reg_code"),
        Client.director: lazy("p.f.director"),
        Client.phone: lazy("p.f.phone"),
        Client.default_vat_scheme: lazy("p.f.default_scheme"),
        Client.points: lazy("p.points"),
        "esf_problems": lazy("p.f.esf_ready"),
        Client.active: lazy("p.f.active"),
    }
    column_formatters = {
        "esf_problems": lambda m, a: _problems(m),
        Client.default_vat_scheme: lambda m, a: pt(f"scheme.{m.default_vat_scheme}"),
    }
    column_details_list = [Client.id, Client.name, Client.legal_name, Client.inn, Client.address, Client.bank_account,
                           Client.mfo, Client.bank_name, Client.vat_reg_code, Client.director, Client.phone,
                           Client.default_vat_scheme, Client.points, "esf_problems", Client.active]  # fmt: skip
    column_formatters_detail = column_formatters
    form_columns = [Client.name, Client.legal_name, Client.inn, Client.address, Client.bank_account, Client.mfo,
                    Client.bank_name, Client.vat_reg_code, Client.director, Client.phone, Client.default_vat_scheme,
                    Client.active]  # fmt: skip
    form_overrides = {"default_vat_scheme": SelectField}
    form_args = {
        "inn": {"description": lazy("p.f.inn_hint")},
        "default_vat_scheme": {"choices": _scheme_choices()},
        "name": {"description": lazy("p.f.short_name_hint")},
    }

    def details_query(self, request: Request):
        return self.form_details_query(request).options(selectinload(Client.points))

    async def on_model_change(self, data: dict, model: Client, is_created: bool, request: Request) -> None:
        try:
            data["inn"] = normalize_inn(data.get("inn"))
        except InvalidInn:
            raise ValueError(pt("p.err.bad_inn")) from None
        data["bank_account"] = _digits(data.get("bank_account"), 20, "p.err.bad_account")
        data["mfo"] = _digits(data.get("mfo"), 5, "p.err.bad_mfo")
        async with self.session_maker() as session:
            other = await inn_owner(session, data["inn"], None if is_created else model.id)
        if other is not None:
            raise ValueError(pt("p.err.inn_taken", name=other.name))
        if strict() and data.get("active", True):
            missing = [f for f in ("inn", *CLIENT_REQUIRED) if not (data.get(f) or "").strip()]
            if missing:
                raise ValueError(pt("p.err.client_incomplete", fields=", ".join(pt(f"need.{f}") for f in missing)))

    @action(name="merge", label=lazy("p.action.merge"), add_in_detail=True, add_in_list=True)
    async def merge(self, request: Request):
        pks = request.query_params.get("pks", "")
        return RedirectResponse(str(request.url_for("admin:view-merge_clients")) + f"?pks={pks}", status_code=302)


class DeliveryPointAdmin(LocalizedView, WriteGuard, ModelView, model=DeliveryPoint):
    name = lazy("p.point")
    name_plural = lazy("p.points")
    icon = "fa-solid fa-location-dot"
    category = DIRS
    column_list = [DeliveryPoint.id, DeliveryPoint.client, DeliveryPoint.name, DeliveryPoint.address,
                   DeliveryPoint.active]  # fmt: skip
    column_searchable_list = [DeliveryPoint.name, DeliveryPoint.address]
    column_filters = [ActiveFilter(DeliveryPoint.active, title=lazy("p.f.active"))]
    column_labels = {
        DeliveryPoint.client: lazy("p.f.client"),
        DeliveryPoint.name: lazy("p.f.name"),
        DeliveryPoint.address: lazy("p.f.address"),
        DeliveryPoint.active: lazy("p.f.active"),
    }
    form_columns = [DeliveryPoint.client, DeliveryPoint.name, DeliveryPoint.address, DeliveryPoint.active]

    def list_query(self, request: Request):
        return select(DeliveryPoint).options(selectinload(DeliveryPoint.client))


class ContractAdmin(LocalizedView, WriteGuard, ModelView, model=Contract):
    name = lazy("p.contract")
    name_plural = lazy("p.contracts")
    icon = "fa-solid fa-file-signature"
    category = DIRS
    column_list = [Contract.id, Contract.client, Contract.number, Contract.date, Contract.valid_to,
                   Contract.payment_delay_days, Contract.debt_limit, Contract.file_name, Contract.active]  # fmt: skip
    column_searchable_list = [Contract.number]
    column_filters = [ActiveFilter(Contract.active, title=lazy("p.f.active"))]
    column_default_sort = [(Contract.date, True)]
    column_labels = {
        Contract.client: lazy("p.f.client"),
        Contract.number: lazy("p.f.contract_no"),
        Contract.date: lazy("p.f.date"),
        Contract.valid_to: lazy("p.f.valid_to"),
        Contract.payment_delay_days: lazy("p.f.delay_days"),
        Contract.debt_limit: lazy("p.f.debt_limit"),
        Contract.file_name: lazy("p.f.file"),
        Contract.active: lazy("p.f.active"),
        "upload": lazy("p.f.file_pdf"),
    }
    column_formatters = {
        Contract.file_name: lambda m, a: (
            Markup('<a href="/admin/contract-file/{}">{}</a>').format(m.id, m.file_name) if m.file_name else ""
        ),
        Contract.debt_limit: lambda m, a: fmt_money(m.debt_limit) if m.debt_limit is not None else "",
    }
    column_formatters_detail = column_formatters
    column_details_exclude_list = [Contract.file_data]
    form_columns = [Contract.client, Contract.number, Contract.date, Contract.valid_to, Contract.payment_delay_days,
                    Contract.debt_limit, Contract.active]  # fmt: skip
    form_args = {"payment_delay_days": {"description": lazy("p.f.delay_hint")}}

    def list_query(self, request: Request):
        return select(Contract).options(selectinload(Contract.client))

    async def scaffold_form(self, rules=None):
        form_class = await super().scaffold_form(rules)
        form_class.upload = FileField(lazy("p.f.file_pdf"), validators=[Optional()])
        return form_class

    async def on_model_change(self, data: dict, model: Contract, is_created: bool, request: Request) -> None:
        upload = data.pop("upload", None)
        if data.get("valid_to") and data.get("date") and data["valid_to"] < data["date"]:
            raise ValueError(pt("p.err.valid_to"))
        if data.get("payment_delay_days") is not None and int(data["payment_delay_days"]) < 0:
            raise ValueError(pt("p.err.bad_number"))
        if upload is not None and getattr(upload, "filename", ""):
            content = await upload.read()
            if len(content) > 10 * 1024 * 1024:
                raise ValueError(pt("p.i.too_big"))
            if not content.startswith(b"%PDF"):
                raise ValueError(pt("p.err.not_pdf"))
            model.file_data, model.file_name = content, upload.filename[:200]


class ProductAdmin(FileImport, LocalizedView, WriteGuard, ModelView, model=Product):
    import_kind = "products"
    name = lazy("p.product")
    name_plural = lazy("p.products")
    icon = "fa-solid fa-apple-whole"
    category = DIRS
    column_list = [Product.id, Product.name, Product.sort, Product.unit, Product.ikpu, Product.unit_code,
                   Product.default_vat_kind, "esf_problems", Product.active]  # fmt: skip
    column_searchable_list = [Product.name, Product.ikpu, Product.sort]
    column_sortable_list = [Product.name, Product.active]
    column_filters = [ActiveFilter(Product.active, title=lazy("p.f.active")), ReadyFilter(lazy("p.f.esf_ready"))]
    column_default_sort = [(Product.name, False)]
    column_labels = {
        Product.name: lazy("p.f.name_esf"),
        Product.sort: lazy("p.f.sort"),
        Product.unit: lazy("p.f.unit"),
        Product.unit_ref: lazy("p.f.unit"),
        Product.ikpu: lazy("p.f.ikpu"),
        Product.unit_code: lazy("p.f.unit_code"),
        Product.default_vat_kind: lazy("p.f.vat_kind"),
        "esf_problems": lazy("p.f.esf_ready"),
        "origin": lazy("col.origin"),
        Product.active: lazy("p.f.active"),
    }
    column_formatters = {
        "esf_problems": lambda m, a: _problems(m),
        Product.default_vat_kind: lambda m, a: pt(f"vat_kind.{m.default_vat_kind}"),
    }
    column_formatters_detail = column_formatters
    form_columns = [Product.name, Product.sort, Product.unit_ref, Product.ikpu, Product.default_vat_kind,
                    Product.active]  # fmt: skip
    form_overrides = {"default_vat_kind": SelectField}
    form_args = {
        "default_vat_kind": {"choices": _vat_kind_choices()},
        "ikpu": {"description": lazy("p.f.ikpu_hint")},
        "unit_ref": {"description": lazy("p.f.unit_hint")},
    }

    async def on_model_change(self, data: dict, model: Product, is_created: bool, request: Request) -> None:
        ikpu = re.sub(r"\s", "", data.get("ikpu") or "") or None
        data["ikpu"] = ikpu
        if ikpu and not ikpu_valid(ikpu):
            raise ValueError(pt("p.err.bad_ikpu"))
        if strict() and data.get("active", True) and (not ikpu or not data.get("unit_ref")):
            raise ValueError(pt("p.err.product_incomplete"))

    async def after_model_change(self, data: dict, model: Product, is_created: bool, request: Request) -> None:
        """The unit name and Didox code are copied from the units directory."""
        async with self.session_maker() as session:
            product = await session.get(Product, model.id)
            if product.unit_id is not None:
                apply_unit(product, await session.get(Unit, product.unit_id))
                await session.commit()


class DailyPriceAdmin(FileImport, LocalizedView, WriteGuard, ModelView, model=DailyPrice):
    import_kind = "prices"
    name = lazy("p.price")
    name_plural = lazy("p.prices")
    icon = "fa-solid fa-tags"
    category = DIRS
    column_list = [DailyPrice.day, DailyPrice.product, DailyPrice.price, DailyPrice.set_by]
    column_default_sort = [(DailyPrice.day, True)]
    column_filters = [DateFilter(DailyPrice.day, title=lazy("p.f.date"))]
    column_labels = {
        DailyPrice.day: lazy("p.f.date"),
        DailyPrice.product: lazy("p.f.product"),
        DailyPrice.price: lazy("p.f.price_ex"),
        DailyPrice.set_by: lazy("p.f.set_by"),
    }
    column_formatters = {DailyPrice.price: lambda m, a: fmt_money(m.price)}
    form_columns = [DailyPrice.product, DailyPrice.day, DailyPrice.price]
    form_args = {"price": {"description": lazy("p.f.price_day_hint")}}

    def list_query(self, request: Request):
        return select(DailyPrice).options(selectinload(DailyPrice.product))

    async def on_model_change(self, data: dict, model: DailyPrice, is_created: bool, request: Request) -> None:
        price = _money(data.get("price"))
        if price is None or price <= 0:
            raise ValueError(pt("p.err.bad_number"))
        data["price"] = price
        model.set_by = actor(request)


class OpeningBalanceAdmin(LocalizedView, WriteGuard, ModelView, model=OpeningBalance):
    name = lazy("p.opening")
    name_plural = lazy("p.openings")
    icon = "fa-solid fa-scale-balanced"
    category = MONEY
    column_list = [OpeningBalance.client, OpeningBalance.date, OpeningBalance.amount, OpeningBalance.comment]
    column_labels = {
        OpeningBalance.client: lazy("p.f.client"),
        OpeningBalance.date: lazy("p.f.date"),
        OpeningBalance.amount: lazy("p.f.opening_amount"),
        OpeningBalance.comment: lazy("p.f.comment"),
    }
    column_formatters = {OpeningBalance.amount: lambda m, a: fmt_money(m.amount)}
    form_columns = [OpeningBalance.client, OpeningBalance.date, OpeningBalance.amount, OpeningBalance.comment]
    form_args = {"amount": {"description": lazy("p.f.opening_hint")}}

    def list_query(self, request: Request):
        return select(OpeningBalance).options(selectinload(OpeningBalance.client))

    async def on_model_change(self, data, model, is_created, request) -> None:
        request.state.old_client = None if is_created else model.client_id

    async def after_model_change(self, data, model, is_created, request) -> None:
        from app.services.ledger import after_payment_change

        async with self.session_maker() as session:
            await after_payment_change(session, [model.client_id, getattr(request.state, "old_client", None)])

    async def after_model_delete(self, model, request) -> None:
        from app.services.ledger import after_payment_change

        async with self.session_maker() as session:
            await after_payment_change(session, [model.client_id])

    async def on_model_delete(self, model, request) -> None:  # accountants may correct opening balances
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))

    def _can_delete_any(self, request: Request) -> bool:
        return can_write(request)

    async def check_can_delete(self, request: Request, model) -> bool:
        return can_write(request)


# ---------- money ----------


class PaymentAdmin(LocalizedView, WriteGuard, ModelView, model=Payment):
    """Payments close the oldest unpaid invoices automatically (app/services/ledger.py)."""

    name = lazy("p.payment")
    name_plural = lazy("p.payments")
    icon = "fa-solid fa-money-bill-wave"
    category = MONEY
    column_list = [Payment.id, Payment.date, Payment.client, Payment.amount, Payment.method, Payment.doc_number,
                   "allocated", Payment.manual]  # fmt: skip
    column_searchable_list = [Payment.doc_number, Payment.comment]
    column_default_sort = [(Payment.date, True), (Payment.id, True)]
    column_filters = [
        DateFilter(Payment.date, title=lazy("p.f.date")),
        ChoiceFilter(Payment.method, lazy("p.f.method"), [(m, f"pay.method.{m}") for m in PAYMENT_METHODS]),
    ]
    column_labels = {
        Payment.date: lazy("p.f.date"),
        Payment.client: lazy("p.f.client"),
        Payment.amount: lazy("p.f.amount"),
        Payment.method: lazy("p.f.method"),
        Payment.doc_number: lazy("p.f.pp_number"),
        Payment.contract: lazy("p.f.contract"),
        Payment.comment: lazy("p.f.comment"),
        Payment.payer_inn: lazy("p.f.payer_inn"),
        Payment.manual: lazy("p.f.manual"),
        Payment.created_by: lazy("p.f.created_by"),
        "allocated": lazy("p.f.allocated"),
    }
    column_formatters = {
        Payment.amount: lambda m, a: fmt_money(m.amount),
        Payment.method: lambda m, a: pt(f"pay.method.{m.method}"),
        "allocated": lambda m, a: Markup("<br>").join(
            escape(
                f"№{x.sale.number}: {fmt_money(x.amount)}" if x.sale else f"{pt('p.f.opening')}: {fmt_money(x.amount)}"
            )
            for x in m.allocations
        ),
    }
    column_formatters_detail = column_formatters
    column_details_list = [Payment.id, Payment.date, Payment.client, Payment.amount, Payment.method, Payment.doc_number,
                           Payment.contract, Payment.comment, Payment.payer_inn, "allocated", Payment.manual,
                           Payment.created_by]  # fmt: skip
    form_columns = [Payment.date, Payment.client, Payment.amount, Payment.method, Payment.doc_number,
                    Payment.contract, Payment.comment]  # fmt: skip
    form_overrides = {"method": SelectField}
    form_args = {"method": {"choices": [(m, lazy(f"pay.method.{m}")) for m in PAYMENT_METHODS]}}

    def list_query(self, request: Request):
        return select(Payment).options(
            selectinload(Payment.client), selectinload(Payment.allocations).selectinload(PaymentAllocation.sale)
        )

    def details_query(self, request: Request):
        return self.form_details_query(request).options(
            selectinload(Payment.allocations).selectinload(PaymentAllocation.sale)
        )

    async def on_model_change(self, data: dict, model: Payment, is_created: bool, request: Request) -> None:
        amount = _money(data.get("amount"))
        if amount is None or amount <= 0:
            raise ValueError(pt("pay.amount_positive"))
        data["amount"] = amount
        async with self.session_maker() as session:
            for d in {data.get("date"), None if is_created else model.date} - {None}:
                if await periods.is_closed(session, d):
                    raise ValueError(pt("lock.closed_period"))
        request.state.old_client = None if is_created else model.client_id
        if is_created:
            model.created_by = actor(request)

    async def after_model_change(self, data: dict, model: Payment, is_created: bool, request: Request) -> None:
        from app.services.ledger import after_payment_change

        async with self.session_maker() as session:
            await after_payment_change(session, [model.client_id, getattr(request.state, "old_client", None)])

    async def on_model_delete(self, model: Payment, request: Request) -> None:
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))
        async with self.session_maker() as session:
            if await periods.is_closed(session, model.date):
                raise ValueError(pt("lock.closed_period"))

    async def after_model_delete(self, model: Payment, request: Request) -> None:
        from app.services.ledger import after_payment_change

        async with self.session_maker() as session:
            await after_payment_change(session, [model.client_id])

    def _can_delete_any(self, request: Request) -> bool:
        return can_write(request)

    async def check_can_delete(self, request: Request, model) -> bool:
        return can_write(request)

    @action(name="allocate", label=lazy("p.action.allocate"), add_in_detail=True, add_in_list=False)
    async def allocate(self, request: Request):
        pk = request.query_params.get("pks", "").split(",")[0]
        return RedirectResponse(request.url_for("admin:view-payment_allocate", pk=pk), status_code=302)


class ContainerAdmin(LocalizedView, WriteGuard, ModelView, model=ContainerMovement):
    name = lazy("p.container")
    name_plural = lazy("p.containers")
    icon = "fa-solid fa-box"
    category = MONEY
    column_list = [ContainerMovement.date, ContainerMovement.client, ContainerMovement.issued,
                   ContainerMovement.returned, ContainerMovement.comment]  # fmt: skip
    column_default_sort = [(ContainerMovement.date, True)]
    column_labels = {
        ContainerMovement.date: lazy("p.f.date"),
        ContainerMovement.client: lazy("p.f.client"),
        ContainerMovement.issued: lazy("p.f.issued"),
        ContainerMovement.returned: lazy("p.f.returned"),
        ContainerMovement.comment: lazy("p.f.comment"),
        ContainerMovement.sale_id: lazy("p.f.invoice_id"),
    }
    form_columns = [ContainerMovement.date, ContainerMovement.client, ContainerMovement.issued,
                    ContainerMovement.returned, ContainerMovement.comment]  # fmt: skip

    def list_query(self, request: Request):
        return select(ContainerMovement).options(selectinload(ContainerMovement.client))

    async def on_model_change(self, data, model, is_created, request) -> None:
        if int(data.get("issued") or 0) < 0 or int(data.get("returned") or 0) < 0:
            raise ValueError(pt("p.err.bad_number"))

    def _can_delete_any(self, request: Request) -> bool:
        return can_write(request)

    async def check_can_delete(self, request: Request, model) -> bool:
        return can_write(request)

    async def on_model_delete(self, model, request) -> None:
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))


# ---------- people (admin only) ----------


class CourierAdmin(FileImport, LocalizedView, AdminOnly, WriteGuard, ModelView, model=Courier):
    import_kind = "couriers"
    name = lazy("p.courier")
    name_plural = lazy("p.couriers")
    icon = "fa-solid fa-truck"
    category = SETTINGS
    column_list = [Courier.tg_id, Courier.name, Courier.active]
    column_searchable_list = [Courier.name]
    column_filters = [ActiveFilter(Courier.active, title=lazy("p.f.active"))]
    column_labels = {
        Courier.tg_id: lazy("p.f.tg_id"),
        Courier.name: lazy("p.f.person_name"),
        Courier.active: lazy("p.f.active"),
    }
    form_columns = [Courier.tg_id, Courier.name, Courier.active]
    form_include_pk = True


class StaffAdmin(LocalizedView, AdminOnly, WriteGuard, ModelView, model=Staff):
    """People who may use the bot. They sign in by sharing their phone number in the bot;
    the Telegram ID is filled automatically on the first login."""

    name = lazy("p.staff")
    name_plural = lazy("p.staff_plural")
    icon = "fa-solid fa-users"
    category = SETTINGS
    column_list = [Staff.id, Staff.name, Staff.phone, Staff.role, Staff.tg_id, Staff.active]
    column_searchable_list = [Staff.name, Staff.phone]
    column_sortable_list = [Staff.name, Staff.role, Staff.active]
    column_filters = [ActiveFilter(Staff.active, title=lazy("p.f.active"))]
    column_default_sort = [(Staff.name, False)]
    column_labels = {
        Staff.name: lazy("p.f.person_name"),
        Staff.phone: lazy("p.f.phone"),
        Staff.role: lazy("p.f.role"),
        Staff.tg_id: lazy("p.f.tg_id"),
        Staff.active: lazy("p.f.active"),
    }
    column_formatters = {Staff.role: lambda m, a: pt(f"p.role.{m.role}")}
    column_formatters_detail = column_formatters
    form_columns = [Staff.name, Staff.phone, Staff.role, Staff.active]
    form_overrides = {"role": SelectField}
    form_args = {"role": {"choices": [("courier", lazy("p.role.courier")), ("admin", lazy("p.role.admin"))]}}

    async def on_model_change(self, data: dict, model: Staff, is_created: bool, request: Request) -> None:
        if data.get("role") not in STAFF_ROLES:
            raise ValueError(pt("p.err.unknown_role"))
        phone = normalize_phone(data.get("phone"))
        if phone is None:
            raise ValueError(pt("p.err.bad_phone"))
        data["phone"] = phone
        async with self.session_maker() as session:
            taken = await session.scalar(select(Staff.id).where(Staff.phone == phone, Staff.id != model.id))
        if taken is not None:
            raise ValueError(pt("p.err.phone_taken"))
        if not is_created and model.phone != phone:
            model.tg_id = None  # new number = possibly a new person: they must log in again

    async def on_model_delete(self, model: Staff, request: Request) -> None:
        await super().on_model_delete(model, request)
        async with self.session_maker() as session:
            await revoke_staff_access(session, model)

    async def after_model_change(self, data: dict, model: Staff, is_created: bool, request: Request) -> None:
        """Keep the linked `couriers` row (used by sales and reports) in sync with the staff record."""
        if model.tg_id is None:
            return
        async with self.session_maker() as session:
            courier = await session.get(Courier, model.tg_id)
            if courier is not None:
                courier.name = model.name
                courier.active = model.active and model.role == "courier"
                await session.commit()


class CompanyAdmin(LocalizedView, AdminOnly, ModelView, model=CompanySettings):
    """Our company and the signers printed on every invoice (one row)."""

    name = lazy("p.company")
    name_plural = lazy("p.company")
    icon = "fa-solid fa-building"
    category = SETTINGS
    can_delete = False
    column_list = [CompanySettings.name, CompanySettings.inn, CompanySettings.director,
                   CompanySettings.chief_accountant, CompanySettings.released_by,
                   CompanySettings.courier_edit_minutes]  # fmt: skip
    column_labels = {
        CompanySettings.name: lazy("p.f.legal_name"),
        CompanySettings.inn: lazy("p.f.inn"),
        CompanySettings.address: lazy("p.f.address"),
        CompanySettings.bank_account: lazy("p.f.bank_account"),
        CompanySettings.mfo: lazy("p.f.mfo"),
        CompanySettings.bank_name: lazy("p.f.bank_name"),
        CompanySettings.vat_reg_code: lazy("p.f.vat_reg_code"),
        CompanySettings.director: lazy("inv.director"),
        CompanySettings.chief_accountant: lazy("inv.accountant"),
        CompanySettings.released_by: lazy("inv.released"),
        CompanySettings.courier_edit_minutes: lazy("p.f.edit_minutes"),
    }
    form_columns = [CompanySettings.name, CompanySettings.inn, CompanySettings.address, CompanySettings.bank_account,
                    CompanySettings.mfo, CompanySettings.bank_name, CompanySettings.vat_reg_code,
                    CompanySettings.director, CompanySettings.chief_accountant, CompanySettings.released_by,
                    CompanySettings.courier_edit_minutes]  # fmt: skip

    async def check_can_create(self, request: Request) -> bool:
        async with self.session_maker() as session:
            return is_admin(request) and await session.get(CompanySettings, 1) is None

    async def on_model_change(self, data: dict, model: CompanySettings, is_created: bool, request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(status_code=403, detail=pt("p.err.admin_only"))
        if is_created:
            model.id = 1
        try:
            data["inn"] = normalize_inn(data.get("inn"))
        except InvalidInn:
            raise ValueError(pt("p.err.bad_inn")) from None
        data["bank_account"] = _digits(data.get("bank_account"), 20, "p.err.bad_account")
        data["mfo"] = _digits(data.get("mfo"), 5, "p.err.bad_mfo")
        if data.get("courier_edit_minutes") is not None and int(data["courier_edit_minutes"]) < 0:
            raise ValueError(pt("p.err.bad_number"))


def _local_time(value) -> str:
    """Timestamps are stored in UTC with microseconds: show local time to the minute."""
    if value is None:
        return ""
    from app.services.clock import local_tz

    return value.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M") if value.tzinfo else value.strftime("%Y-%m-%d %H:%M")


# ---------- documents ----------


def _esf_badge(m: Sale) -> Markup:
    tone = {"signed": "success", "sent": "info", "rejected": "danger", "cancelled": "secondary"}.get(
        m.esf_status, "warning"
    )
    label = pt(f"esf.{m.esf_status}") + (f" №{m.esf_number}" if m.esf_number else "")
    return Markup('<span class="badge bg-{}-lt">{}</span>').format(tone, label)


def _scheme_badge(m: Sale) -> Markup:
    tone = "green" if m.vat_scheme == "incl" else "blue"
    return Markup('<span class="badge bg-{}-lt">{}</span>').format(tone, pt(f"scheme.{m.vat_scheme}"))


def _pks(request: Request) -> list[int]:
    return [int(p) for p in request.query_params.get("pks", "").split(",") if p.strip().isdigit()]


class SaleAdmin(LocalizedView, ModelView, model=Sale):
    """Invoices: created in the bot, edited on our own page (app/admin/invoices.py) with history.
    Never hard-deleted: invoice numbers are a continuous sequence the accountants rely on."""

    name = lazy("p.invoice")
    name_plural = lazy("p.invoices")
    icon = "fa-solid fa-file-invoice"
    category = DOCS
    can_create = False
    can_edit = False
    can_delete = False
    can_import = False
    column_list = [Sale.number, Sale.sale_date, Sale.client, Sale.courier, Sale.vat_scheme, "total_display",
                   Sale.esf_status, Sale.checked_at, Sale.is_deleted]  # fmt: skip
    column_details_list = [
        Sale.number, Sale.sale_date, Sale.created_at, Sale.created_by, Sale.client, Sale.delivery_point,
        Sale.contract, Sale.courier, Sale.vat_scheme, "lines_display", "total_display", Sale.poa_number,
        Sale.poa_date, Sale.poa_person, Sale.poa_pinfl, Sale.director, Sale.chief_accountant, Sale.released_by,
        Sale.comment, Sale.esf_status, Sale.esf_number, Sale.esf_date, Sale.checked_by, Sale.checked_at,
        Sale.is_deleted, Sale.deleted_by, Sale.deleted_at, Sale.delete_reason,
    ]  # fmt: skip
    column_searchable_list = [Sale.esf_number, Sale.comment]
    column_sortable_list = [Sale.number, Sale.sale_date]
    column_default_sort = [(Sale.number, True)]
    column_formatters = {
        Sale.vat_scheme: lambda m, a: _scheme_badge(m),
        Sale.esf_status: lambda m, a: _esf_badge(m),
        Sale.checked_at: lambda m, a: "✓" if m.checked_at else "",
    }
    column_formatters_detail = {
        Sale.created_at: lambda m, a: _local_time(m.created_at),
        Sale.deleted_at: lambda m, a: _local_time(m.deleted_at),
        Sale.checked_at: lambda m, a: _local_time(m.checked_at),
        Sale.vat_scheme: lambda m, a: _scheme_badge(m),
        Sale.esf_status: lambda m, a: _esf_badge(m),
        # one invoice line per row instead of a single run-on string (Markup.join escapes each line)
        "lines_display": lambda m, a: Markup("<br>").join(m.lines_list),
    }
    column_filters = [
        ActiveFilter(Sale.is_deleted, title=lazy("p.f.deleted")),
        DateFilter(Sale.sale_date, title=lazy("p.f.date")),
        ChoiceFilter(Sale.vat_scheme, lazy("col.scheme"), [("plus", "scheme.plus"), ("incl", "scheme.incl")]),
        ChoiceFilter(Sale.esf_status, lazy("col.esf"), [(s, f"esf.{s}") for s in ESF_STATUSES]),
    ]
    column_labels = {
        Sale.number: lazy("p.f.no"),
        Sale.sale_date: lazy("p.f.date"),
        Sale.created_at: lazy("p.f.created"),
        Sale.created_by: lazy("p.f.created_by"),
        Sale.client: lazy("p.f.client"),
        Sale.delivery_point: lazy("p.point"),
        Sale.contract: lazy("p.f.contract"),
        Sale.courier: lazy("p.f.courier"),
        Sale.vat_scheme: lazy("col.scheme"),
        "total_display": lazy("p.f.total"),
        "lines_display": lazy("p.f.lines"),
        Sale.poa_number: lazy("p.f.poa_number"),
        Sale.poa_date: lazy("p.f.poa_date"),
        Sale.poa_person: lazy("p.f.poa_person"),
        Sale.poa_pinfl: lazy("p.f.poa_pinfl"),
        Sale.director: lazy("inv.director"),
        Sale.chief_accountant: lazy("inv.accountant"),
        Sale.released_by: lazy("inv.released"),
        Sale.comment: lazy("p.f.comment"),
        Sale.esf_status: lazy("col.esf"),
        Sale.esf_number: lazy("p.f.esf_number"),
        Sale.esf_date: lazy("p.f.esf_date"),
        Sale.checked_by: lazy("p.f.checked_by"),
        Sale.checked_at: lazy("p.f.checked"),
        Sale.is_deleted: lazy("p.f.deleted"),
        Sale.deleted_by: lazy("p.f.deleted_by"),
        Sale.deleted_at: lazy("p.f.deleted_at"),
        Sale.delete_reason: lazy("p.f.delete_reason"),
    }

    def search_query(self, stmt, term):
        term = term.strip().lstrip("№")
        conds = [Sale.esf_number.ilike(f"%{term}%"), Sale.comment.ilike(f"%{term}%")]
        if term.isdigit():
            conds.append(Sale.number == int(term))
        conds.append(Sale.client.has(or_(Client.name.ilike(f"%{term}%"), Client.inn.like(f"%{term}%"))))
        return stmt.filter(or_(*conds))

    def list_query(self, request: Request):
        return select(Sale).options(
            selectinload(Sale.items).selectinload(SaleItem.product),
            selectinload(Sale.client),
            selectinload(Sale.courier),
        )

    def details_query(self, request: Request):
        return self.form_details_query(request).options(
            selectinload(Sale.items).selectinload(SaleItem.product),
            selectinload(Sale.delivery_point),
            selectinload(Sale.contract),
        )

    def _go(self, request: Request, route: str, **params):
        pk = (_pks(request) or [0])[0]
        return RedirectResponse(request.url_for(route, pk=pk), status_code=302)

    @action(name="edit_invoice", label=lazy("p.action.edit"), add_in_detail=True, add_in_list=False)
    async def edit_invoice(self, request: Request):
        return self._go(request, "admin:view-invoice_edit")

    @action(name="history", label=lazy("p.action.history"), add_in_detail=True, add_in_list=False)
    async def history(self, request: Request):
        return self._go(request, "admin:view-invoice_history")

    @action(name="pdf", label=lazy("p.action.pdf"), add_in_detail=True, add_in_list=False)
    async def pdf(self, request: Request):
        return self._go(request, "admin:view-invoice_pdf")

    @action(name="xlsx", label=lazy("p.action.xlsx"), add_in_detail=True, add_in_list=False)
    async def xlsx(self, request: Request):
        return self._go(request, "admin:view-invoice_xlsx")

    @action(name="make_return", label=lazy("p.action.return"), add_in_detail=True, add_in_list=False)
    async def make_return(self, request: Request):
        return self._go(request, "admin:view-invoice_return")

    @action(name="soft_delete", label=lazy("p.action.soft_delete"), add_in_detail=True, add_in_list=True)
    async def soft_delete(self, request: Request):
        url = request.url_for("admin:view-invoices_delete")
        return RedirectResponse(f"{url}?pks={','.join(map(str, _pks(request)))}", status_code=302)

    @action(name="restore", label=lazy("p.action.restore"), add_in_detail=True, add_in_list=False,
            confirmation_message=lazy("p.action.restore_confirm"))  # fmt: skip
    async def restore(self, request: Request):
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))
        from app.services.sales import restore_sale

        async with self.session_maker() as session:
            for pk in _pks(request):
                await restore_sale(session, pk, by=actor(request))
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)

    @action(name="esf_status", label=lazy("p.action.esf"), add_in_detail=True, add_in_list=True)
    async def esf_status(self, request: Request):
        url = request.url_for("admin:view-invoices_esf")
        return RedirectResponse(f"{url}?pks={','.join(map(str, _pks(request)))}", status_code=302)

    @action(name="check", label=lazy("p.action.check"), add_in_detail=True, add_in_list=True)
    async def check(self, request: Request):
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))
        from app.services.sales import get_sale, mark_checked

        async with self.session_maker() as session:
            for pk in _pks(request):
                sale = await get_sale(session, pk)
                if sale is not None:
                    await mark_checked(session, sale, actor(request))
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=302)

    @action(name="didox", label=lazy("p.action.didox"), add_in_detail=True, add_in_list=True)
    async def didox(self, request: Request):
        url = request.url_for("admin:view-didox_export")
        return RedirectResponse(f"{url}?pks={','.join(map(str, _pks(request)))}", status_code=302)


def _return_total(m: Return) -> str:
    return fmt_money(sum((i.total for i in m.items), Decimal(0)))


class ReturnAdmin(LocalizedView, ModelView, model=Return):
    """Returns are made from the invoice page; here: list, corrective ESF status."""

    name = lazy("p.return")
    name_plural = lazy("p.returns")
    icon = "fa-solid fa-rotate-left"
    category = DOCS
    can_create = False
    can_delete = True
    column_list = [Return.number, Return.date, Return.client, Return.sale, Return.reason, "total",
                   Return.needs_corrective_esf, Return.corrective_esf_status]  # fmt: skip
    column_default_sort = [(Return.number, True)]
    column_filters = [DateFilter(Return.date, title=lazy("p.f.date"))]
    column_labels = {
        Return.number: lazy("p.f.no"),
        Return.date: lazy("p.f.date"),
        Return.client: lazy("p.f.client"),
        Return.sale: lazy("p.invoice"),
        Return.reason: lazy("p.f.reason"),
        Return.comment: lazy("p.f.comment"),
        Return.items: lazy("p.f.lines"),
        Return.needs_corrective_esf: lazy("p.f.needs_corrective"),
        Return.corrective_esf_status: lazy("p.f.corrective_status"),
        Return.corrective_esf_number: lazy("p.f.corrective_number"),
        Return.created_by: lazy("p.f.created_by"),
        "total": lazy("p.f.total"),
    }
    column_formatters = {
        Return.reason: lambda m, a: pt(f"ret.reason.{m.reason}"),
        Return.corrective_esf_status: lambda m, a: (
            pt(f"esf.{m.corrective_esf_status}") if m.corrective_esf_status else ""
        ),
        "total": lambda m, a: _return_total(m),
        Return.items: lambda m, a: Markup("<br>").join(
            escape(f"{i.sale_item.product.title}: {i.qty} = {fmt_money(i.total)}") for i in m.items
        ),
    }
    column_formatters_detail = column_formatters
    column_details_list = [Return.number, Return.date, Return.client, Return.sale, Return.reason, Return.comment,
                           Return.items, "total", Return.needs_corrective_esf, Return.corrective_esf_status,
                           Return.corrective_esf_number, Return.created_by]  # fmt: skip
    form_columns = [Return.needs_corrective_esf, Return.corrective_esf_status, Return.corrective_esf_number,
                    Return.comment]  # fmt: skip
    form_overrides = {"corrective_esf_status": SelectField}
    form_args = {"corrective_esf_status": {"choices": [("", "—"), *[(s, lazy(f"esf.{s}")) for s in ESF_STATUSES]]}}

    def _items(self, stmt):
        return stmt.options(
            selectinload(Return.items).selectinload(ReturnItem.sale_item).selectinload(SaleItem.product),
            selectinload(Return.client),
            selectinload(Return.sale),
        )

    def list_query(self, request: Request):
        return self._items(select(Return))

    def details_query(self, request: Request):
        return self._items(self.form_details_query(request))

    async def update_model(self, request: Request, pk: str, data: dict):
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))
        data["corrective_esf_status"] = data.get("corrective_esf_status") or None
        return await super().update_model(request, pk, data)

    def _can_delete_any(self, request: Request) -> bool:
        return can_write(request)

    async def check_can_delete(self, request: Request, model) -> bool:
        return can_write(request)

    async def delete_model(self, request: Request, pk) -> None:
        if not can_write(request):
            raise HTTPException(status_code=403, detail=pt("p.err.no_rights"))
        from app.services.returns import delete_return, get_return
        from app.services.sales import SaleError

        async with self.session_maker() as session:
            ret = await get_return(session, int(pk))
            if ret is not None:
                try:
                    await delete_return(session, ret, actor(request))
                except SaleError as e:
                    raise ValueError(pt(e.key, **e.params)) from None


class AdminUserAdmin(SafeDelete, LocalizedView, ModelView, model=AdminUser):
    """You cannot delete yourself or the last active administrator."""

    name = lazy("p.panel_user")
    name_plural = lazy("p.panel_users")
    icon = "fa-solid fa-user-shield"
    category = SETTINGS
    can_import = False
    column_list = [AdminUser.id, AdminUser.username, AdminUser.role, AdminUser.active]
    column_details_exclude_list = [AdminUser.password_hash]
    column_labels = {
        AdminUser.username: lazy("p.f.username"),
        AdminUser.role: lazy("p.f.role"),
        AdminUser.active: lazy("p.f.active"),
    }
    form_columns = [AdminUser.username, AdminUser.role, AdminUser.active]
    form_overrides = {"role": SelectField}
    form_args = {"role": {"choices": [("admin", lazy("p.role.admin")), ("accountant", lazy("p.role.accountant"))]}}

    def is_accessible(self, request: Request) -> bool:
        return is_admin(request)

    def is_visible(self, request: Request) -> bool:
        return is_admin(request)

    async def scaffold_form(self, rules=None):
        form_class = await super().scaffold_form(rules)
        form_class.new_password = PasswordField(lazy("p.f.new_password"), validators=[Optional()])
        return form_class

    async def on_model_change(self, data: dict, model: AdminUser, is_created: bool, request: Request) -> None:
        password = data.pop("new_password", None)
        if data.get("role") not in ROLES:
            raise ValueError(pt("p.err.unknown_role"))
        if password:
            if len(password) < 8:
                raise ValueError(pt("p.err.pw_short"))
            model.password_hash = hash_password(password)
        elif is_created:
            raise ValueError(pt("p.err.pw_required"))


ALL_VIEWS = [
    SaleAdmin, ReturnAdmin, PaymentAdmin, OpeningBalanceAdmin, ContainerAdmin,
    ClientAdmin, DeliveryPointAdmin, ContractAdmin, ProductAdmin, UnitAdmin, DailyPriceAdmin,
    StaffAdmin, CourierAdmin, AdminUserAdmin, CompanyAdmin,
]  # fmt: skip
