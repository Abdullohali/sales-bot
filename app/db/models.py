import datetime as dt
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# VAT rate of an invoice line: 12% / 0% / without VAT (Didox tells "0%" and "без НДС" apart)
VAT_KINDS = ("12", "0", "none")
# How the courier types prices for the whole invoice: VAT on top [+НДС] / VAT included [НДС вкл.]
VAT_PLUS, VAT_INCL = "plus", "incl"
VAT_SCHEMES = (VAT_PLUS, VAT_INCL)
ESF_STATUSES = ("not_issued", "sent", "signed", "rejected", "cancelled")
PAYMENT_METHODS = ("bank", "cash", "card")
RETURN_REASONS = ("short_weight", "spoiled", "quality", "other")
# Origin of goods in the ESF: always "purchase and sale", fixed, never editable (TZ §2.1)
ORIGIN = "purchase"
MONEY = Numeric(18, 2)


class Base(DeclarativeBase):
    pass


class Unit(Base):
    """Units of measure with their Didox codes (кг, шт, ящик...)."""

    __tablename__ = "units"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20), unique=True)
    code: Mapped[str | None] = mapped_column(String(20))  # Didox unit code
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    def __str__(self) -> str:
        return self.name


class Client(Base):
    """Legal entity (one INN). Its branches are delivery points; debt and the reconciliation act
    are counted for the whole legal entity."""

    __tablename__ = "clients"
    __table_args__ = (
        Index(
            "uq_clients_inn",
            "inn",
            unique=True,
            postgresql_where=text("inn IS NOT NULL"),
            sqlite_where=text("inn IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)  # short name shown in the bot
    legal_name: Mapped[str | None] = mapped_column(String(300))  # as in the state register
    # STIR / ИНН: 9 digits (company) or 14 digits (individual, JShShIR/ПИНФЛ). Unique.
    inn: Mapped[str | None] = mapped_column(String(14))
    address: Mapped[str | None] = mapped_column(String(300))
    bank_account: Mapped[str | None] = mapped_column(String(20))
    mfo: Mapped[str | None] = mapped_column(String(5))
    bank_name: Mapped[str | None] = mapped_column(String(200))
    vat_reg_code: Mapped[str | None] = mapped_column(String(20))
    director: Mapped[str | None] = mapped_column(String(150))
    phone: Mapped[str | None] = mapped_column(String(30))
    default_vat_scheme: Mapped[str] = mapped_column(String(4), default=VAT_PLUS, server_default=VAT_PLUS)
    active: Mapped[bool] = mapped_column(default=True, server_default=true())  # soft delete

    points: Mapped[list["DeliveryPoint"]] = relationship(back_populates="client", order_by="DeliveryPoint.name")

    def __str__(self) -> str:
        return self.name

    @property
    def esf_problems(self) -> list[str]:
        """What is missing for an ESF (i18n keys); empty = the client can be put into an invoice."""
        from app.services.catalog import client_problems

        return client_problems(self)


class DeliveryPoint(Base):
    __tablename__ = "delivery_points"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    address: Mapped[str | None] = mapped_column(String(300))
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    client: Mapped[Client] = relationship(back_populates="points")

    def __str__(self) -> str:
        return self.name


class Contract(Base):
    __tablename__ = "contracts"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    number: Mapped[str] = mapped_column(String(50))
    date: Mapped[dt.date] = mapped_column(Date)
    valid_to: Mapped[dt.date] = mapped_column(Date)
    payment_delay_days: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    debt_limit: Mapped[Decimal | None] = mapped_column(MONEY)
    file_name: Mapped[str | None] = mapped_column(String(200))
    file_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    client: Mapped[Client] = relationship()

    def __str__(self) -> str:
        return f"№{self.number} от {self.date}"


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)  # as in the ESF
    sort: Mapped[str | None] = mapped_column(String(100))  # grade / calibre
    unit_id: Mapped[int | None] = mapped_column(ForeignKey("units.id"))
    # copies of the unit's name and Didox code, kept in sync with `units` (catalog.sync_unit)
    unit: Mapped[str] = mapped_column(String(20), default="кг", server_default="кг")
    # 17 digits, never 00000000000000000 (checked by catalog.product_problems)
    ikpu: Mapped[str | None] = mapped_column(String(32))
    unit_code: Mapped[str | None] = mapped_column(String(20))
    default_vat_kind: Mapped[str] = mapped_column(String(4), default="12", server_default="12")
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    unit_ref: Mapped[Unit | None] = relationship(lazy="joined")

    def __str__(self) -> str:
        return f"{self.name} ({self.sort})" if self.sort else self.name

    @property
    def title(self) -> str:
        return str(self)

    @property
    def esf_problems(self) -> list[str]:
        from app.services.catalog import product_problems

        return product_problems(self)


class Courier(Base):
    __tablename__ = "couriers"

    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(100))
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    def __str__(self) -> str:
        return self.name


class Sale(Base):
    """Invoice (накладная). `number` is the through invoice number without gaps
    (issued from `counters` inside the saving transaction); `id` is only a technical key."""

    __tablename__ = "sales"
    __table_args__ = (Index("ix_sales_date_deleted", "sale_date", "is_deleted"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(Integer, unique=True)
    sale_date: Mapped[dt.date]  # local (Asia/Tashkent) business date
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    delivery_point_id: Mapped[int | None] = mapped_column(ForeignKey("delivery_points.id"))
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id"))
    courier_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("couriers.tg_id"))
    vat_scheme: Mapped[str] = mapped_column(String(4), default=VAT_PLUS, server_default=VAT_PLUS)
    # power of attorney of the receiver (filled by the accountant)
    poa_number: Mapped[str | None] = mapped_column(String(50))
    poa_date: Mapped[dt.date | None] = mapped_column(Date)
    poa_person: Mapped[str | None] = mapped_column(String(150))
    poa_pinfl: Mapped[str | None] = mapped_column(String(14))
    # signers: snapshot of company settings at the moment of saving
    director: Mapped[str | None] = mapped_column(String(150))
    chief_accountant: Mapped[str | None] = mapped_column(String(150))
    released_by: Mapped[str | None] = mapped_column(String(150))
    comment: Mapped[str | None] = mapped_column(Text)
    esf_status: Mapped[str] = mapped_column(String(12), default="not_issued", server_default="not_issued")
    esf_number: Mapped[str | None] = mapped_column(String(50))
    esf_date: Mapped[dt.date | None] = mapped_column(Date)
    # audit: "tg:<id>" for bot, "web:<username>" for admin panel
    created_by: Mapped[str | None] = mapped_column(String(100))
    checked_by: Mapped[str | None] = mapped_column(String(100))  # accountant verified the invoice
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_deleted: Mapped[bool] = mapped_column(default=False, server_default=false())
    deleted_by: Mapped[str | None] = mapped_column(String(100))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delete_reason: Mapped[str | None] = mapped_column(String(300))

    items: Mapped[list["SaleItem"]] = relationship(
        back_populates="sale", order_by="SaleItem.id", cascade="all, delete-orphan"
    )
    client: Mapped[Client] = relationship()
    courier: Mapped[Courier] = relationship()
    delivery_point: Mapped[DeliveryPoint | None] = relationship()
    contract: Mapped[Contract | None] = relationship()

    def __str__(self) -> str:
        return f"№{self.number} ({self.sale_date})"

    # Read-only display helpers for the admin panel (items must be eager-loaded).
    @property
    def total_display(self) -> str:
        from app.services.formatting import fmt_money
        from app.services.sales import sale_totals

        return fmt_money(sale_totals(self).total)

    @property
    def lines_display(self) -> str:
        return "; ".join(self.lines_list)

    @property
    def lines_list(self) -> list[str]:
        from app.admin.i18n import pt
        from app.services.formatting import fmt_money, fmt_price, fmt_qty
        from app.services.sales import item_amounts

        rows = []
        for n, i in enumerate(self.items, start=1):
            a = item_amounts(i)
            extra = (
                f" ({pt('draft.entered_with_vat', price=fmt_price(i.entered_price))})"
                if i.entered_mode == "with_vat"
                else ""
            )
            vat_word = pt("vat") if i.vat_kind != "none" else pt("vat.none")
            rows.append(
                pt(
                    "p.line",
                    n=n,
                    name=i.product.name,
                    qty=fmt_qty(i.qty),
                    unit=i.product.unit,
                    price=fmt_price(i.price_ex_vat),
                    extra=extra,
                    ex=fmt_money(a.ex),
                    vat_word=vat_word,
                    vat=fmt_money(a.vat),
                    total=fmt_money(a.total),
                )
            )
        return rows


class SaleItem(Base):
    """Invoice line. The three sums are stored as calculated at saving (app/services/vat.py),
    so later changes of rules or rates never touch issued invoices."""

    __tablename__ = "sale_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    price_ex_vat: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    entered_price: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    entered_mode: Mapped[str] = mapped_column(String(10))  # "with_vat" | "no_vat"
    vat_kind: Mapped[str] = mapped_column(String(4), default="12", server_default="12")
    # Snapshot of the VAT rate (percent) at the moment of sale: 12 / 0 (also 0 for "none")
    vat_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    sum_ex: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0), server_default="0")
    vat_sum: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0), server_default="0")
    total: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0), server_default="0")

    sale: Mapped[Sale] = relationship(back_populates="items")
    product: Mapped[Product] = relationship()


class BotUser(Base):
    """Per-user bot settings. Any Telegram user who talked to the bot as admin or courier."""

    __tablename__ = "bot_users"

    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    lang: Mapped[str] = mapped_column(String(5))  # uz | ru | en


class Staff(Base):
    """Bot users added by phone in the admin panel. On the first /start the person shares
    their contact; a matching active row gets linked to their Telegram ID and grants the role.
    role: "admin" | "courier"."""

    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str] = mapped_column(String(20), unique=True)  # digits only, e.g. 998901234567
    role: Mapped[str] = mapped_column(String(20), default="courier", server_default="courier")
    tg_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)  # filled on first login
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    def __str__(self) -> str:
        return self.name


class AdminUser(Base):
    """Admin panel login. role: "admin" (everything) | "accountant" (documents, payments,
    directories, reports; not users and settings). Couriers never get a panel login."""

    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    password_hash: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(20), default="admin", server_default="admin")
    active: Mapped[bool] = mapped_column(default=True, server_default=true())

    def __str__(self) -> str:
        return self.username


class Counter(Base):
    """Gapless document numbers: the row is incremented inside the saving transaction,
    so a rolled-back save gives the number back."""

    __tablename__ = "counters"

    name: Mapped[str] = mapped_column(String(30), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=0)


class CompanySettings(Base):
    """Single row (id=1): our company and signers printed on every invoice."""

    __tablename__ = "company_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(300))
    inn: Mapped[str | None] = mapped_column(String(14))
    address: Mapped[str | None] = mapped_column(String(300))
    bank_account: Mapped[str | None] = mapped_column(String(20))
    mfo: Mapped[str | None] = mapped_column(String(5))
    bank_name: Mapped[str | None] = mapped_column(String(200))
    vat_reg_code: Mapped[str | None] = mapped_column(String(20))
    director: Mapped[str | None] = mapped_column(String(150))
    chief_accountant: Mapped[str | None] = mapped_column(String(150))
    released_by: Mapped[str | None] = mapped_column(String(150))
    courier_edit_minutes: Mapped[int] = mapped_column(Integer, default=30, server_default="30")

    def __str__(self) -> str:
        return self.name or "—"


class SaleHistory(Base):
    """Every change of an invoice: who, when, what it was and what it became."""

    __tablename__ = "sale_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(20))  # create | edit | delete | restore | check | esf
    before: Mapped[dict | None] = mapped_column(JSON)
    after: Mapped[dict | None] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(String(300))


class ClosedPeriod(Base):
    """A closed month (first day of the month): its documents can no longer be changed."""

    __tablename__ = "closed_periods"

    month: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    closed_by: Mapped[str] = mapped_column(String(100))
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __str__(self) -> str:
        return self.month.strftime("%Y-%m")


class DailyPrice(Base):
    """Price of the day set by the accountant: a hint in the bot, valid until the next change.
    `price` is without VAT; the bot shows it in the scheme of the invoice."""

    __tablename__ = "daily_prices"
    __table_args__ = (UniqueConstraint("product_id", "day", name="uq_daily_prices_product_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    day: Mapped[dt.date] = mapped_column(Date)
    price: Mapped[Decimal] = mapped_column(MONEY)
    set_by: Mapped[str | None] = mapped_column(String(100))

    product: Mapped[Product] = relationship()

    def __str__(self) -> str:
        return f"{self.product_id} {self.day}"


class OpeningBalance(Base):
    """Client debt before the system was started (positive: the client owes us)."""

    __tablename__ = "opening_balances"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), unique=True)
    date: Mapped[dt.date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    comment: Mapped[str | None] = mapped_column(String(300))

    client: Mapped[Client] = relationship()

    def __str__(self) -> str:
        return f"{self.client_id}: {self.amount}"


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    method: Mapped[str] = mapped_column(String(10), default="bank", server_default="bank")
    doc_number: Mapped[str | None] = mapped_column(String(50))  # payment order number
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id"))
    comment: Mapped[str | None] = mapped_column(String(300))
    payer_inn: Mapped[str | None] = mapped_column(String(14))  # from a bank statement
    # True when the accountant distributed it by hand: automatic FIFO keeps its allocations
    manual: Mapped[bool] = mapped_column(default=False, server_default=false())
    created_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    client: Mapped[Client] = relationship()
    contract: Mapped[Contract | None] = relationship()
    allocations: Mapped[list["PaymentAllocation"]] = relationship(
        back_populates="payment", cascade="all, delete-orphan"
    )

    def __str__(self) -> str:
        return f"#{self.id} {self.date}"


class PaymentAllocation(Base):
    """Part of a payment that closes an invoice; sale_id NULL = the opening balance."""

    __tablename__ = "payment_allocations"

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="CASCADE"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)

    payment: Mapped[Payment] = relationship(back_populates="allocations")
    sale: Mapped[Sale | None] = relationship()


class Return(Base):
    """Return / correction: always refers to the original invoice, reduces sales and debt."""

    __tablename__ = "returns"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(Integer, unique=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    reason: Mapped[str] = mapped_column(String(20))
    comment: Mapped[str | None] = mapped_column(String(300))
    needs_corrective_esf: Mapped[bool] = mapped_column(default=False, server_default=false())
    corrective_esf_status: Mapped[str | None] = mapped_column(String(12))
    corrective_esf_number: Mapped[str | None] = mapped_column(String(50))
    created_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    sale: Mapped[Sale] = relationship()
    client: Mapped[Client] = relationship()
    items: Mapped[list["ReturnItem"]] = relationship(back_populates="ret", cascade="all, delete-orphan")

    def __str__(self) -> str:
        return f"№{self.number} ({self.date})"


class ReturnItem(Base):
    __tablename__ = "return_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    return_id: Mapped[int] = mapped_column(ForeignKey("returns.id", ondelete="CASCADE"), index=True)
    sale_item_id: Mapped[int] = mapped_column(ForeignKey("sale_items.id"), index=True)
    qty: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    sum_ex: Mapped[Decimal] = mapped_column(MONEY)
    vat_sum: Mapped[Decimal] = mapped_column(MONEY)
    total: Mapped[Decimal] = mapped_column(MONEY)

    ret: Mapped[Return] = relationship(back_populates="items")
    sale_item: Mapped[SaleItem] = relationship()


class ContainerMovement(Base):
    """Returnable boxes: issued to / returned by the client."""

    __tablename__ = "container_movements"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id"))
    issued: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    returned: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    comment: Mapped[str | None] = mapped_column(String(300))

    client: Mapped[Client] = relationship()

    def __str__(self) -> str:
        return f"{self.date}: +{self.issued} / -{self.returned}"
