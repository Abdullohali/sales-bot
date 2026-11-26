"""Directory CRUD: clients, products, couriers.
The bot only deactivates (active=False); the admin panel may also hard-delete a row,
but only when nothing references it (see `delete_blocker`)."""

import re
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    VAT_KINDS,
    AdminUser,
    BotUser,
    Client,
    CompanySettings,
    ContainerMovement,
    Contract,
    Courier,
    DeliveryPoint,
    OpeningBalance,
    Payment,
    Product,
    Return,
    Sale,
    SaleItem,
    Staff,
    Unit,
)
from app.i18n import t

IKPU_RE = re.compile(r"^\d{17}$")
ZERO_IKPU = "0" * 17
INN_LENGTHS = (9, 14)  # STIR of a company / JShShIR (PINFL) of an individual
# Typed spellings of the same unit (TZ §2.1: "kg" and "кг" are one unit)
UNIT_ALIASES = {"kg": "кг", "кг.": "кг", "килограмм": "кг", "kilogram": "кг", "sht": "шт", "шт.": "шт", "dona": "шт"}


def strict() -> bool:
    return get_settings().REQUIRE_COMPLETE_DIRECTORY


def normalize_unit(raw) -> str | None:
    s = " ".join(str(raw or "").split()).lower()
    return UNIT_ALIASES.get(s, s) or None


def ikpu_valid(ikpu: str | None) -> bool:
    return bool(ikpu) and bool(IKPU_RE.match(ikpu)) and ikpu != ZERO_IKPU


# ---------- completeness rules (TZ §2: what an ESF needs) ----------


def product_problems(p: Product) -> list[str]:
    """i18n keys of what is missing for an ESF; empty = can be put into an invoice."""
    problems = []
    if not ikpu_valid(p.ikpu):
        problems.append("need.ikpu")
    if p.unit_id is None or not (p.unit_code or "").strip():
        problems.append("need.unit_code")
    if p.default_vat_kind not in VAT_KINDS:
        problems.append("need.vat_kind")
    return problems


CLIENT_REQUIRED = ("legal_name", "address", "bank_account", "mfo", "bank_name")


def client_problems(c: Client) -> list[str]:
    problems = []
    if not c.inn or len(c.inn) not in INN_LENGTHS:
        problems.append("need.inn")
    problems += [f"need.{f}" for f in CLIENT_REQUIRED if not (getattr(c, f) or "").strip()]
    return problems


def _ready_cond(model):
    """SQL version of product_problems / client_problems == [] (format checks are done on save)."""
    if model is Product:
        return and_(
            func.length(Product.ikpu) == 17,
            Product.ikpu != ZERO_IKPU,
            Product.unit_id.is_not(None),
            func.coalesce(Product.unit_code, "") != "",
        )
    if model is Client:
        conds = [Client.inn.is_not(None)]
        conds += [func.coalesce(getattr(Client, f), "") != "" for f in CLIENT_REQUIRED]
        return and_(*conds)
    return None


def _norm_name(name: str) -> str:
    return " ".join(name.split())


def _clean(value) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


# ---------- generic list with search + pagination ----------


async def list_page(
    session: AsyncSession,
    model,
    *,
    search: str | None = None,
    offset: int = 0,
    limit: int | None = None,
    ready_only: bool = False,
) -> tuple[list, int]:
    """Active rows ordered by name. Returns (rows, total_count).
    ready_only: only rows complete for an ESF (bot pickers, when REQUIRE_COMPLETE_DIRECTORY is on)."""
    cond = [model.active.is_(True)]
    ready = _ready_cond(model) if ready_only else None
    if ready is not None:
        cond.append(ready)
    if search:
        search = search.strip()
        match = model.name.ilike(f"%{search}%")
        digits = re.sub(r"\s", "", search)
        if model is Client and digits.isdigit():  # clients can also be found by (part of) the INN
            match = or_(match, Client.inn.like(f"%{digits}%"))
        cond.append(match)
    total = await session.scalar(select(func.count()).select_from(model).where(*cond))
    stmt = select(model).where(*cond).order_by(model.name).offset(offset)
    if limit:
        stmt = stmt.limit(limit)
    rows = (await session.scalars(stmt)).all()
    return list(rows), int(total or 0)


async def _by_name(session: AsyncSession, model, name: str):
    return await session.scalar(select(model).where(func.lower(model.name) == name.lower()))


# ---------- clients ----------


class InvalidInn(ValueError):
    pass


class InnTaken(ValueError):
    """Another client already has this INN (one INN = one client)."""

    def __init__(self, inn: str, other: str) -> None:
        super().__init__(inn)
        self.inn = inn
        self.other = other


async def inn_owner(session: AsyncSession, inn: str | None, exclude_id: int | None = None) -> Client | None:
    if not inn:
        return None
    stmt = select(Client).where(Client.inn == inn)
    if exclude_id is not None:
        stmt = stmt.where(Client.id != exclude_id)
    return await session.scalar(stmt)


def normalize_inn(raw) -> str | None:
    """'123 456 789' / '123-456-789' -> '123456789'; None if empty.
    Raises InvalidInn unless it is 9 digits (company STIR) or 14 digits (individual JShShIR)."""
    if raw is None:
        return None
    if isinstance(raw, float) and raw.is_integer():  # Excel cell stored as a number
        raw = int(raw)
    s = re.sub(r"[\s\-]", "", str(raw))
    if not s:
        return None
    if not s.isdigit() or len(s) not in INN_LENGTHS:
        raise InvalidInn(str(raw).strip())
    return s


async def add_client(session: AsyncSession, name: str, inn=None) -> tuple[Client, bool]:
    """Create client, or re-activate a soft-deleted one. Returns (client, created).
    A given INN is set (also on an existing client); an empty one never erases the stored INN.
    Raises InvalidInn before anything is saved."""
    name = _norm_name(name)
    if not name:
        raise ValueError("Пустое название клиента")
    inn = normalize_inn(inn)
    client = await _by_name(session, Client, name)
    other = await inn_owner(session, inn, client.id if client else None)
    if other is not None:
        raise InnTaken(inn, other.name)
    if client:
        created = not client.active
        client.active = True
        if inn:
            client.inn = inn
    else:
        client = Client(name=name, inn=inn, active=True)
        session.add(client)
        created = True
    await session.commit()
    return client, created


async def deactivate_client(session: AsyncSession, name: str) -> bool:
    client = await _by_name(session, Client, _norm_name(name))
    if not client or not client.active:
        return False
    client.active = False
    await session.commit()
    return True


# ---------- products ----------


@dataclass
class UpsertResult:
    product: Product
    created: bool
    warnings: list[str] = field(default_factory=list)


async def upsert_product(
    session: AsyncSession,
    name: str,
    unit: str | None = None,
    ikpu=None,
    unit_code=None,
    *,
    commit: bool = True,
    lang: str | None = None,
    sort=None,
    vat_kind=None,
) -> UpsertResult:
    """Create or update product by name (TZ §2.1).

    Empty unit/IKPU/code on update do NOT erase stored values. The unit is taken from the
    units directory (created if new; "kg" = "кг"); a given unit code becomes the code of that unit.
    IKPU must be 17 digits and not 00000000000000000: with REQUIRE_COMPLETE_DIRECTORY a wrong one
    raises InvalidIkpu, otherwise it is saved with a warning.
    """
    name = _norm_name(name or "")
    if not name:
        raise ValueError("Пустое название товара")
    unit, ikpu, unit_code = normalize_unit(unit), _clean(ikpu), _clean(unit_code)
    sort, vat_kind = _clean(sort), _clean(vat_kind)
    if vat_kind is not None and vat_kind not in VAT_KINDS:
        raise ValueError(vat_kind)

    warnings: list[str] = []
    if ikpu and not ikpu_valid(ikpu):
        if strict():
            raise InvalidIkpu(ikpu)
        warnings.append(t(lang, "warn.ikpu", name=name, ikpu=ikpu))

    product = await _by_name(session, Product, name)
    created = product is None or not product.active
    if product is None:
        product = Product(name=name, ikpu=ikpu, active=True, sort=sort, default_vat_kind=vat_kind or "12")
        session.add(product)
        unit = unit or "кг"
    else:
        product.active = True
        if ikpu:
            product.ikpu = ikpu
        if sort:
            product.sort = sort
        if vat_kind:
            product.default_vat_kind = vat_kind
    if unit or unit_code:
        u = await get_unit(session, unit or product.unit, code=unit_code)
        apply_unit(product, u)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return UpsertResult(product, created, warnings)


class InvalidIkpu(ValueError):
    pass


async def get_unit(session: AsyncSession, name: str, code: str | None = None) -> Unit:
    """Unit by name (created if new). A given code is stored on the unit and copied to its products."""
    name = normalize_unit(name) or "кг"
    unit = await session.scalar(select(Unit).where(Unit.name == name))
    if unit is None:
        unit = Unit(name=name, code=code, active=True)
        session.add(unit)
        await session.flush()
    elif code and unit.code != code:
        unit.code = code
        await sync_unit(session, unit)
    return unit


def apply_unit(product: Product, unit: Unit) -> None:
    product.unit_id = unit.id
    product.unit_ref = unit
    product.unit = unit.name
    product.unit_code = unit.code


async def sync_unit(session: AsyncSession, unit: Unit) -> None:
    """Copy the unit's name and code to its products (they are shown and exported from there)."""
    await session.execute(update(Product).where(Product.unit_id == unit.id).values(unit=unit.name, unit_code=unit.code))


async def deactivate_product(session: AsyncSession, name: str) -> bool:
    product = await _by_name(session, Product, _norm_name(name))
    if not product or not product.active:
        return False
    product.active = False
    await session.commit()
    return True


@dataclass
class ImportResult:
    created: int = 0  # new, or hidden/disabled and now active again
    updated: int = 0  # existed, data changed
    unchanged: int = 0  # existed with the same data
    warnings: list[str] = field(default_factory=list)


async def import_products(session: AsyncSession, rows: list[dict], lang: str | None = None) -> ImportResult:
    """Bulk upsert from parsed file rows (all-or-nothing transaction)."""
    res = ImportResult()
    for row in rows:
        r = await upsert_product(
            session,
            row["name"],
            row.get("unit"),
            row.get("ikpu"),
            row.get("unit_code"),
            commit=False,
            lang=lang,
            sort=row.get("sort"),
            vat_kind=row.get("vat_kind"),
        )
        if r.created:
            res.created += 1
        else:
            res.updated += 1
        res.warnings.extend(r.warnings)
    await session.commit()
    return res


async def import_clients(session: AsyncSession, rows: list[dict], lang: str | None = None) -> ImportResult:
    """Bulk add clients by name (all-or-nothing). Existing ones are not duplicated,
    hidden ones become active again. A filled INN is set; an empty one keeps the stored INN.
    Rows come from importer.parse(), where the INN is already validated."""
    res = ImportResult()
    for row in rows:
        name = _norm_name(row["name"])
        inn = normalize_inn(row.get("inn"))
        client = await _by_name(session, Client, name)
        other = await inn_owner(session, inn, client.id if client else None)
        if other is not None:
            res.warnings.append(t(lang, "xl.inn_taken", name=name, inn=inn, other=other.name))
            continue
        details = {f: _clean(row.get(f)) for f in CLIENT_IMPORT_FIELDS if _clean(row.get(f))}
        if client is None:
            session.add(Client(name=name, inn=inn, active=True, **details))
            res.created += 1
        else:
            changed = (inn and client.inn != inn) or any(getattr(client, f) != v for f, v in details.items())
            if inn:
                client.inn = inn
            for f, v in details.items():
                setattr(client, f, v)
            if not client.active:
                client.active = True
                res.created += 1
            elif changed:
                res.updated += 1
            else:
                res.unchanged += 1
        await session.flush()
    await session.commit()
    return res


CLIENT_IMPORT_FIELDS = (
    "legal_name",
    "address",
    "bank_account",
    "mfo",
    "bank_name",
    "vat_reg_code",
    "director",
    "phone",
)


async def import_couriers(session: AsyncSession, rows: list[dict]) -> ImportResult:
    """Bulk add couriers by Telegram ID (all-or-nothing). Existing: name updated, disabled: enabled again."""
    res = ImportResult()
    for row in rows:
        tg_id, name = int(row["tg_id"]), _norm_name(row["name"])
        courier = await session.get(Courier, tg_id)
        if courier is None:
            session.add(Courier(tg_id=tg_id, name=name, active=True))
            res.created += 1
        elif not courier.active:
            courier.name, courier.active = name, True
            res.created += 1
        elif courier.name != name:
            courier.name = name
            res.updated += 1
        else:
            res.unchanged += 1
        await session.flush()
    await session.commit()
    return res


async def import_rows(
    session: AsyncSession, kind: str, rows: list[dict], lang: str | None = None, by: str = "web"
) -> ImportResult:
    if kind == "prices":
        from app.services.prices import import_prices

        return await import_prices(session, rows, by, lang)
    if kind == "products":
        return await import_products(session, rows, lang)
    if kind == "clients":
        return await import_clients(session, rows, lang)
    if kind == "couriers":
        return await import_couriers(session, rows)
    raise ValueError(kind)


# ---------- couriers ----------


async def set_courier(session: AsyncSession, tg_id: int, name: str) -> tuple[Courier, bool]:
    name = _norm_name(name)
    if not name:
        raise ValueError("Пустое имя доставщика")
    courier = await session.get(Courier, tg_id)
    created = courier is None or not courier.active
    if courier is None:
        courier = Courier(tg_id=tg_id, name=name, active=True)
        session.add(courier)
    else:
        courier.name = name
        courier.active = True
    await session.commit()
    return courier, created


async def deactivate_courier(session: AsyncSession, tg_id: int) -> bool:
    courier = await session.get(Courier, tg_id)
    if not courier or not courier.active:
        return False
    courier.active = False
    await session.commit()
    return True


async def ensure_courier(session: AsyncSession, tg_id: int, name: str) -> Courier:
    """Admins may record sales too: make sure they exist in `couriers` (FK of sales)."""
    courier = await session.get(Courier, tg_id)
    if courier is None:
        courier = Courier(tg_id=tg_id, name=_norm_name(name) or str(tg_id), active=False)
        session.add(courier)
        await session.commit()
    return courier


async def get_role(session: AsyncSession, tg_id: int, admin_ids: list[int]) -> str | None:
    """'admin' | 'courier' | None (stranger).
    Order: ADMIN_IDS from .env -> staff linked by phone (authoritative once linked) -> couriers by Telegram ID."""
    if tg_id in admin_ids:
        return "admin"
    staff = await session.scalar(select(Staff).where(Staff.tg_id == tg_id))
    if staff is not None:
        return staff.role if staff.active and staff.role in STAFF_ROLES else None
    courier = await session.get(Courier, tg_id)
    if courier and courier.active:
        return "courier"
    return None


# ---------- staff (login by phone number) ----------

STAFF_ROLES = ("admin", "courier")


def normalize_phone(raw: str | None) -> str | None:
    """'+998 (90) 123-45-67' / '90 123 45 67' -> '998901234567'; None if it does not look like a phone."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 9:  # local Uzbek number without the country code
        digits = "998" + digits
    return digits if 10 <= len(digits) <= 15 else None


async def link_staff_by_phone(session: AsyncSession, tg_id: int, phone: str | None) -> Staff | None:
    """Attach the Telegram account to the active staff row with this phone.
    Couriers also get a `couriers` row (FK of sales) under the staff name."""
    norm = normalize_phone(phone)
    if norm is None:
        return None
    staff = await session.scalar(select(Staff).where(Staff.phone == norm, Staff.active.is_(True)))
    if staff is None or staff.role not in STAFF_ROLES:
        return None
    if staff.tg_id is not None and staff.tg_id != tg_id:
        return None  # the number is already bound to another Telegram account
    # Another staff row may hold this Telegram ID (e.g. phone changed): release it.
    other = await session.scalar(select(Staff).where(Staff.tg_id == tg_id, Staff.id != staff.id))
    if other is not None:
        other.tg_id = None
        await session.flush()
    staff.tg_id = tg_id
    courier = await session.get(Courier, tg_id)
    if courier is None:
        courier = Courier(tg_id=tg_id, name=staff.name, active=staff.role == "courier")
        session.add(courier)
    else:
        courier.name = staff.name
        courier.active = staff.role == "courier"
    await session.commit()
    return staff


async def admin_recipient_ids(session: AsyncSession, admin_ids: list[int]) -> list[int]:
    """Telegram IDs that receive copies of invoices: ADMIN_IDS + linked active staff admins."""
    rows = await session.scalars(
        select(Staff.tg_id).where(Staff.role == "admin", Staff.active.is_(True), Staff.tg_id.is_not(None))
    )
    return list(dict.fromkeys([*admin_ids, *rows]))


# ---------- bot user language ----------


async def get_lang(session: AsyncSession, tg_id: int) -> str | None:
    """Saved language of a Telegram user, None if never saved."""
    return await session.scalar(select(BotUser.lang).where(BotUser.tg_id == tg_id))


async def get_langs(session: AsyncSession, tg_ids) -> dict[int, str]:
    ids = list(set(tg_ids))
    if not ids:
        return {}
    rows = await session.execute(select(BotUser.tg_id, BotUser.lang).where(BotUser.tg_id.in_(ids)))
    return {tg_id: lang for tg_id, lang in rows.all()}


async def set_lang(session: AsyncSession, tg_id: int, lang: str) -> None:
    user = await session.get(BotUser, tg_id)
    if user is None:
        session.add(BotUser(tg_id=tg_id, lang=lang))
    else:
        user.lang = lang
    await session.commit()


# ---------- safe hard delete (admin panel) ----------


async def delete_blocker(session: AsyncSession, obj, *, by_username: str | None = None) -> tuple[str, dict] | None:
    """Why `obj` must not be hard-deleted, as (i18n key, params), or None if it is safe.
    Anything used in an invoice (including soft-deleted ones) stays: invoices and reports must never lose data.
    Such rows can only be deactivated (active=False)."""
    if isinstance(obj, Product):
        n = await session.scalar(
            select(func.count(func.distinct(SaleItem.sale_id))).where(SaleItem.product_id == obj.id)
        )
        return ("p.del.in_use", {"name": obj.name, "n": n}) if n else None
    if isinstance(obj, Client):
        n = await session.scalar(select(func.count(Sale.id)).where(Sale.client_id == obj.id))
        n += await session.scalar(select(func.count(Payment.id)).where(Payment.client_id == obj.id))
        return ("p.del.in_use", {"name": obj.name, "n": n}) if n else None
    if isinstance(obj, Unit):
        n = await session.scalar(select(func.count(Product.id)).where(Product.unit_id == obj.id))
        return ("p.del.unit_in_use", {"name": obj.name, "n": n}) if n else None
    if isinstance(obj, Contract):
        n = await session.scalar(select(func.count(Sale.id)).where(Sale.contract_id == obj.id))
        return ("p.del.in_use", {"name": str(obj), "n": n}) if n else None
    if isinstance(obj, DeliveryPoint):
        n = await session.scalar(select(func.count(Sale.id)).where(Sale.delivery_point_id == obj.id))
        return ("p.del.in_use", {"name": obj.name, "n": n}) if n else None
    if isinstance(obj, Courier):
        n = await session.scalar(select(func.count(Sale.id)).where(Sale.courier_id == obj.tg_id))
        return ("p.del.in_use", {"name": obj.name, "n": n}) if n else None
    if isinstance(obj, AdminUser):
        if by_username is not None and obj.username == by_username:
            return ("p.del.self", {})
        if obj.role == "admin" and obj.active:
            others = await session.scalar(
                select(func.count(AdminUser.id)).where(
                    AdminUser.role == "admin", AdminUser.active.is_(True), AdminUser.id != obj.id
                )
            )
            if not others:
                return ("p.del.last_admin", {})
    return None


async def revoke_staff_access(session: AsyncSession, staff: Staff) -> None:
    """Before a staff row is deleted: their linked `couriers` row must stop granting the courier role
    (get_role falls back to `couriers` when there is no staff row). The row itself stays for old invoices."""
    if staff.tg_id is None:
        return
    courier = await session.get(Courier, staff.tg_id)
    if courier is not None and courier.active:
        courier.active = False
        await session.commit()


# ---------- merging duplicate clients (TZ §2.2) ----------


async def merge_clients(session: AsyncSession, source: Client, target: Client) -> None:
    """`source` was a branch of `target` (same legal entity): all its documents move to `target`,
    the source becomes a delivery point of the target and is deactivated. The INN stays with the target."""
    if source.id == target.id:
        raise ValueError("same client")
    point = DeliveryPoint(client_id=target.id, name=source.name, address=source.address, active=True)
    session.add(point)
    await session.flush()
    await session.execute(
        update(Sale)
        .where(Sale.client_id == source.id, Sale.delivery_point_id.is_(None))
        .values(delivery_point_id=point.id)
    )
    for model in (Sale, Payment, Return, ContainerMovement, Contract, DeliveryPoint):
        await session.execute(update(model).where(model.client_id == source.id).values(client_id=target.id))
    src_ob = await session.scalar(select(OpeningBalance).where(OpeningBalance.client_id == source.id))
    if src_ob is not None:
        dst_ob = await session.scalar(select(OpeningBalance).where(OpeningBalance.client_id == target.id))
        if dst_ob is None:
            src_ob.client_id = target.id
        else:
            dst_ob.amount += src_ob.amount
            dst_ob.date = min(dst_ob.date, src_ob.date)
            await session.delete(src_ob)
    if not target.inn and source.inn:
        inn, source.inn = source.inn, None
        await session.flush()
        target.inn = inn
    else:
        source.inn = None
    source.active = False
    await session.commit()


# ---------- company settings ----------


async def get_company(session: AsyncSession) -> CompanySettings:
    """The single settings row; created from .env (COMPANY_NAME / COMPANY_INN) on first use."""
    row = await session.get(CompanySettings, 1)
    if row is None:
        settings = get_settings()
        row = CompanySettings(
            id=1, name=settings.COMPANY_NAME, inn=settings.COMPANY_INN or None, courier_edit_minutes=30
        )
        session.add(row)
        await session.flush()
    return row


async def active_couriers(session: AsyncSession) -> list[Courier]:
    """People who may be the courier of an invoice: active couriers (staff with role "courier"
    who logged in to the bot, or couriers added by Telegram ID). Admins are stored inactive."""
    return list((await session.scalars(select(Courier).where(Courier.active.is_(True)).order_by(Courier.name))).all())


async def latest_contract(session: AsyncSession, client_id: int, on=None) -> Contract | None:
    """The newest active contract of the client (valid on `on`, if given)."""
    stmt = select(Contract).where(Contract.client_id == client_id, Contract.active.is_(True))
    if on is not None:
        stmt = stmt.where(Contract.date <= on, Contract.valid_to >= on)
    return await session.scalar(stmt.order_by(Contract.date.desc(), Contract.id.desc()).limit(1))
