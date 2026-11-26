"""Main flow: the courier records a shipment at the client (TZ §3.5).

courier (admins only) -> client -> delivery point (if the client has any) -> [debt warning]
-> products: product -> weight -> price (hints: last price for this client / price of the day)
-> draft (without VAT, VAT, with VAT) -> save -> Excel + PDF to the courier and admins.

The VAT scheme ([+НДС] / [НДС вкл.]) comes from the client card and can be switched before the
first line. After saving, the courier may correct weight or price of own invoice for N minutes
(company settings) until the accountant checks it.
"""

import logging
from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.keyboards import (
    BTN_MY,
    BTN_NEW_SALE,
    BTN_REPORT,
    PAGE_SIZE,
    DraftCB,
    EditCB,
    HintCB,
    ModeCB,
    PageCB,
    PickCB,
    SchemeCB,
    cancel_kb,
    draft_kb,
    edit_field_kb,
    edit_lines_kb,
    main_menu,
    my_sales_kb,
    picker_kb,
    points_kb,
    price_hint_kb,
)
from app.bot.middlewares import RoleFilter
from app.bot.notify import send_invoice
from app.bot.parsers import parse_positive
from app.bot.states import EditFlow, SaleFlow
from app.config import Settings
from app.db.models import VAT_INCL, VAT_PLUS, Client, Courier, DeliveryPoint, Product
from app.i18n import t, variants
from app.services import ledger, prices
from app.services.catalog import admin_recipient_ids, get_company, get_langs, list_page, product_problems, strict
from app.services.clock import today_local
from app.services.formatting import fmt_money, fmt_price, fmt_qty
from app.services.reports import daily_report, render_courier_report, render_report
from app.services.sales import (
    SaleError,
    build_item,
    courier_can_edit,
    create_sale,
    draft_item_amounts,
    draft_totals,
    edit_line,
    get_sale,
    list_sales,
)
from app.services.vat import mode_of_scheme, price_in_mode, rate_of

log = logging.getLogger(__name__)

router = Router(name="sale")
router.message.filter(RoleFilter("admin", "courier"))
router.callback_query.filter(RoleFilter("admin", "courier"))

KINDS = {"k": Courier, "c": Client, "p": Product}
PICK_STATES = (SaleFlow.choose_courier, SaleFlow.choose_client, SaleFlow.choose_product)
STATE_KIND = {SaleFlow.choose_courier.state: "k", SaleFlow.choose_client.state: "c", SaleFlow.choose_product.state: "p"}
PROMPT = {"k": "picker.choose_courier", "c": "picker.choose_client", "p": "picker.choose_product"}


def badge(scheme: str, lang: str) -> str:
    return t(lang, "scheme.incl" if scheme == VAT_INCL else "scheme.plus")


# ---------- helpers ----------


async def _send_picker(
    target: Message, state: FSMContext, session: AsyncSession, kind: str, lang: str, page: int = 0, edit: bool = False
) -> None:
    data = await state.get_data()
    q = data.get(f"q_{kind}")
    ready = strict() and kind in ("c", "p")
    rows, total = await list_page(
        session, KINDS[kind], search=q, offset=page * PAGE_SIZE, limit=PAGE_SIZE, ready_only=ready
    )
    if not rows and page > 0:  # list shrank (e.g. item deactivated) -> back to first page
        page = 0
        rows, total = await list_page(session, KINDS[kind], search=q, limit=PAGE_SIZE, ready_only=ready)

    lines = []
    if kind == "p":
        lines.append(t(lang, "picker.client", name=data.get("client_name")))
        lines.append(t(lang, "picker.scheme", badge=badge(data.get("scheme", VAT_PLUS), lang)))
    lines.append(t(lang, PROMPT[kind]))
    if q:
        lines.append(t(lang, "picker.found", q=q, n=total))
    elif total == 0:
        lines.append(t(lang, "couriers.none_active" if kind == "k" else "picker.empty"))
    text = "\n".join(lines)
    scheme = data.get("scheme", VAT_PLUS) if kind == "p" and not data.get("items") else None
    kb = picker_kb(kind, rows, page, total, searching=bool(q), lang=lang, scheme=scheme)
    if edit:
        await target.edit_text(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


def _price_prompt(data: dict, lang: str) -> str:
    cur = data["cur"]
    qty = fmt_qty(Decimal(data["qty"]))
    key = "price.prompt_incl" if data.get("scheme") == VAT_INCL else "price.prompt_plus"
    return t(lang, key, name=cur["name"], qty=qty, unit=cur["unit"])


def price_text(entered: Decimal, scheme: str, kind: str, lang: str) -> str:
    """'45 000 + НДС 12%' / '45 000 (в т.ч. НДС 12%)' / '45 000 (без НДС)'."""
    price = fmt_price(entered)
    if kind == "none":
        return t(lang, "draft.price_novat", price=price)
    rate = format(rate_of(kind).normalize(), "f")
    return t(lang, "draft.price_incl" if scheme == VAT_INCL else "draft.price_plus", price=price, rate=rate)


def render_draft(data: dict, lang: str) -> str:
    items = data.get("items") or []
    scheme = data.get("scheme", VAT_PLUS)
    lines = [t(lang, "draft.title"), t(lang, "picker.client", name=data.get("client_name"))]
    if data.get("point_name"):
        lines.append(t(lang, "draft.point", name=data["point_name"]))
    if data.get("courier_name"):
        lines.append(t(lang, "draft.courier", name=data["courier_name"]))
    lines += [t(lang, "draft.scheme", badge=badge(scheme, lang)), ""]
    if not items:
        lines.append(t(lang, "draft.empty"))
        return "\n".join(lines)
    for n, it in enumerate(items, start=1):
        a = draft_item_amounts(it)
        price = price_text(Decimal(it["entered_price"]), scheme, it.get("vat_kind", "12"), lang)
        lines.append(f"{n}. {it['name']} — {fmt_qty(Decimal(it['qty']))} {it['unit']} × {price} = {fmt_money(a.total)}")
    tot = draft_totals(items)
    lines += [
        "",
        t(lang, "draft.sum_ex", v=fmt_money(tot.ex)),
        t(lang, "draft.vat", v=fmt_money(tot.vat)),
        t(lang, "draft.total", v=fmt_money(tot.total)),
    ]
    return "\n".join(lines)


async def _drop_kb(cb: CallbackQuery) -> None:
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:  # message too old / already edited
        pass


async def _recipients(session: AsyncSession, settings: Settings, *ids: int) -> tuple[list[int], dict[int, str]]:
    recipients = list(dict.fromkeys([*ids, *await admin_recipient_ids(session, settings.ADMIN_IDS)]))
    return recipients, await get_langs(session, recipients)


# ---------- menu ----------


@router.message(F.text.in_(variants(BTN_NEW_SALE)))
@router.message(Command("sale"))
async def new_sale(msg: Message, state: FSMContext, session: AsyncSession, role: str, lang: str) -> None:
    await state.clear()
    await state.update_data(scheme=VAT_PLUS, items=[])
    if role == "admin":  # the courier field of an invoice is always a real courier (TZ §5.4)
        await state.set_state(SaleFlow.choose_courier)
        await _send_picker(msg, state, session, "k", lang)
        return
    await state.set_state(SaleFlow.choose_client)
    await _send_picker(msg, state, session, "c", lang)


@router.message(F.text.in_(variants(BTN_REPORT)))
async def today_report(msg: Message, session: AsyncSession, role: str, lang: str) -> None:
    day = today_local()
    if role == "admin":
        await msg.answer(render_report(await daily_report(session, day), lang), reply_markup=main_menu(lang))
    else:
        rep = await daily_report(session, day, courier_id=msg.from_user.id)
        await msg.answer(render_courier_report(rep, lang), reply_markup=main_menu(lang))


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext, lang: str) -> None:
    await state.clear()
    await msg.answer(t(lang, "sale.cancelled"), reply_markup=main_menu(lang))


# ---------- choose courier / client / point / product ----------


@router.message(StateFilter(*PICK_STATES), F.text, ~F.text.startswith("/"))
async def search(msg: Message, state: FSMContext, session: AsyncSession, lang: str) -> None:
    kind = STATE_KIND[await state.get_state()]
    await state.update_data(**{f"q_{kind}": msg.text.strip()[:50]})
    await _send_picker(msg, state, session, kind, lang)


@router.callback_query(StateFilter(*PICK_STATES), PageCB.filter())
async def paginate(
    cb: CallbackQuery, callback_data: PageCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    expected = STATE_KIND[await state.get_state()]
    if callback_data.kind != expected:
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    if callback_data.reset:
        await state.update_data(**{f"q_{expected}": None})
    await _send_picker(cb.message, state, session, expected, lang, callback_data.page, edit=True)
    await cb.answer()


@router.callback_query(SaleFlow.choose_courier, PickCB.filter(F.kind == "k"))
async def pick_courier(
    cb: CallbackQuery, callback_data: PickCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    courier = await session.get(Courier, callback_data.id)
    if not courier or not courier.active:
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    await state.update_data(courier_id=courier.tg_id, courier_name=courier.name, q_k=None)
    await state.set_state(SaleFlow.choose_client)
    await cb.message.edit_text(t(lang, "courier.chosen", name=courier.name))
    await _send_picker(cb.message, state, session, "c", lang)
    await cb.answer()


async def _to_products(target: Message, state: FSMContext, session: AsyncSession, client: Client, lang: str) -> None:
    if await ledger.has_overdue_or_over_limit(session, client.id):
        await target.answer(t(lang, "debt.warning"))  # only a warning; the courier never sees the amount
    await state.set_state(SaleFlow.choose_product)
    await _send_picker(target, state, session, "p", lang)


@router.callback_query(SaleFlow.choose_client, PickCB.filter(F.kind == "c"))
async def pick_client(
    cb: CallbackQuery, callback_data: PickCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    client = await session.get(Client, callback_data.id)
    if not client or not client.active:
        await cb.answer(t(lang, "client.unavailable"), show_alert=True)
        return
    await state.update_data(
        client_id=client.id, client_name=client.name, scheme=client.default_vat_scheme or VAT_PLUS, q_c=None, q_p=None
    )
    await cb.message.edit_text(t(lang, "client.chosen", name=client.name))
    points = (
        await session.scalars(
            select(DeliveryPoint)
            .where(DeliveryPoint.client_id == client.id, DeliveryPoint.active.is_(True))
            .order_by(DeliveryPoint.name)
        )
    ).all()
    if points:
        await state.set_state(SaleFlow.choose_point)
        await cb.message.answer(t(lang, "picker.choose_point", name=client.name), reply_markup=points_kb(points, lang))
    else:
        await _to_products(cb.message, state, session, client, lang)
    await cb.answer()


@router.callback_query(SaleFlow.choose_point, PickCB.filter(F.kind == "d"))
async def pick_point(
    cb: CallbackQuery, callback_data: PickCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    data = await state.get_data()
    client = await session.get(Client, data["client_id"])
    point = await session.get(DeliveryPoint, callback_data.id) if callback_data.id else None
    if client is None or (callback_data.id and (point is None or point.client_id != client.id)):
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    await state.update_data(point_id=point.id if point else None, point_name=point.name if point else None)
    await cb.message.edit_text(t(lang, "point.chosen", name=point.name if point else t(lang, "btn.no_point")))
    await _to_products(cb.message, state, session, client, lang)
    await cb.answer()


@router.callback_query(SaleFlow.choose_product, SchemeCB.filter())
async def toggle_scheme(cb: CallbackQuery, state: FSMContext, session: AsyncSession, lang: str) -> None:
    data = await state.get_data()
    if data.get("items"):
        await cb.answer(t(lang, "scheme.locked"), show_alert=True)
        return
    scheme = VAT_PLUS if data.get("scheme") == VAT_INCL else VAT_INCL
    await state.update_data(scheme=scheme)
    await _send_picker(cb.message, state, session, "p", lang, edit=True)
    await cb.answer(t(lang, "scheme.toast", badge=badge(scheme, lang)))


@router.callback_query(SaleFlow.choose_product, PickCB.filter(F.kind == "p"))
async def pick_product(
    cb: CallbackQuery, callback_data: PickCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    product = await session.get(Product, callback_data.id)
    if not product or not product.active or (strict() and product_problems(product)):
        await cb.answer(t(lang, "product.unavailable"), show_alert=True)
        return
    cur = {"id": product.id, "name": product.title, "unit": product.unit, "vat_kind": product.default_vat_kind}
    await state.update_data(cur=cur, q_p=None)
    await state.set_state(SaleFlow.enter_qty)
    await cb.message.edit_text(t(lang, "product.chosen", name=product.title))
    await cb.message.answer(t(lang, "qty.prompt", unit=product.unit), reply_markup=cancel_kb(lang))
    await cb.answer()


# ---------- qty / price ----------


async def _hints(session: AsyncSession, data: dict) -> dict[str, str]:
    """Suggested prices in the scheme of this invoice: {"l": last for this client, "d": price of the day}."""
    mode = mode_of_scheme(data.get("scheme", VAT_PLUS))
    rate = rate_of(data["cur"].get("vat_kind") or "12")
    out = {}
    last = await prices.last_price(session, data["client_id"], data["cur"]["id"])
    if last is not None:
        out["l"] = str(price_in_mode(last.price_ex, mode, rate))
    day = await prices.price_of_day(session, data["cur"]["id"])
    if day is not None:
        p = str(price_in_mode(day.price_ex, mode, rate))
        if p != out.get("l"):
            out["d"] = p
    return out


@router.message(SaleFlow.enter_qty, F.text, ~F.text.startswith("/"))
async def got_qty(msg: Message, state: FSMContext, session: AsyncSession, lang: str) -> None:
    qty = parse_positive(msg.text)
    if qty is None or qty.quantize(Decimal("0.001")) <= 0:
        await msg.answer(t(lang, "qty.invalid"))
        return
    await state.update_data(qty=str(qty))
    await state.set_state(SaleFlow.enter_price)
    data = await state.get_data()
    hints = await _hints(session, data)
    await state.update_data(hints=hints)
    shown = {k: fmt_price(Decimal(v)) for k, v in hints.items()}
    await msg.answer(_price_prompt(data, lang), reply_markup=price_hint_kb(shown, lang))


async def _add_line(target: Message, state: FSMContext, session: AsyncSession, price: Decimal, lang: str) -> None:
    data = await state.get_data()
    product = await session.get(Product, data["cur"]["id"])
    if product is None:
        await state.clear()
        await target.answer(t(lang, "stale"), reply_markup=main_menu(lang))
        return
    mode = mode_of_scheme(data.get("scheme", VAT_PLUS))
    kind = data["cur"].get("vat_kind") or product.default_vat_kind
    try:
        item = build_item(product, Decimal(data["qty"]), price, mode, rate_of(kind), vat_kind=kind)
    except SaleError as e:
        await target.answer(t(lang, e.key, **e.params))
        return
    item["name"] = data["cur"]["name"]
    items = [*data.get("items", []), item]
    await state.update_data(items=items, cur=None, qty=None, hints=None)
    await state.set_state(SaleFlow.draft)
    data["items"] = items
    await target.answer(render_draft(data, lang), reply_markup=draft_kb(True, lang))


@router.callback_query(SaleFlow.enter_price, HintCB.filter())
async def accept_hint(
    cb: CallbackQuery, callback_data: HintCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    hints = (await state.get_data()).get("hints") or {}
    if callback_data.kind not in hints:
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    await _drop_kb(cb)
    await _add_line(cb.message, state, session, Decimal(hints[callback_data.kind]), lang)
    await cb.answer()


@router.message(SaleFlow.enter_price, F.text, ~F.text.startswith("/"))
async def got_price(msg: Message, state: FSMContext, session: AsyncSession, lang: str) -> None:
    price = parse_positive(msg.text)
    if price is None:
        await msg.answer(t(lang, "price.invalid"))
        return
    await _add_line(msg, state, session, price, lang)


# ---------- draft actions ----------


@router.callback_query(StateFilter(SaleFlow), DraftCB.filter(F.action == "cancel"))
async def draft_cancel(cb: CallbackQuery, state: FSMContext, lang: str) -> None:
    if await state.get_state() == SaleFlow.saving.state:
        await cb.answer(t(lang, "sale.already_saving"))
        return
    await state.clear()
    await _drop_kb(cb)
    await cb.message.answer(t(lang, "sale.cancelled"), reply_markup=main_menu(lang))
    await cb.answer()


@router.callback_query(SaleFlow.draft, DraftCB.filter(F.action == "add"))
async def draft_add(cb: CallbackQuery, state: FSMContext, session: AsyncSession, lang: str) -> None:
    await state.set_state(SaleFlow.choose_product)
    await state.update_data(q_p=None)
    await _drop_kb(cb)
    await _send_picker(cb.message, state, session, "p", lang)
    await cb.answer()


@router.callback_query(SaleFlow.draft, DraftCB.filter(F.action == "undo"))
async def draft_undo(cb: CallbackQuery, state: FSMContext, lang: str) -> None:
    data = await state.get_data()
    items = data.get("items") or []
    if items:
        items.pop()
    await state.update_data(items=items)
    data["items"] = items
    await cb.message.edit_text(render_draft(data, lang), reply_markup=draft_kb(bool(items), lang))
    await cb.answer(t(lang, "draft.undone"))


@router.callback_query(SaleFlow.draft, DraftCB.filter(F.action == "finish"))
async def draft_finish(
    cb: CallbackQuery, state: FSMContext, session: AsyncSession, settings: Settings, bot: Bot, role: str, lang: str
) -> None:
    data = await state.get_data()
    items = data.get("items") or []
    if not items:
        await cb.answer(t(lang, "sale.no_items"), show_alert=True)
        return
    await state.set_state(SaleFlow.saving)
    user = cb.from_user
    courier_id = data.get("courier_id") if role == "admin" else user.id
    try:
        sale = await create_sale(
            session,
            client_id=data["client_id"],
            courier_id=courier_id,
            items=items,
            vat_scheme=data.get("scheme", VAT_PLUS),
            delivery_point_id=data.get("point_id"),
            created_by=f"tg:{user.id}",
        )
    except SaleError as e:
        await session.rollback()
        await state.set_state(SaleFlow.draft)
        await cb.answer(t(lang, e.key, **e.params), show_alert=True)
        return
    except Exception:
        log.exception("failed to save sale")
        await session.rollback()
        await state.set_state(SaleFlow.draft)
        await cb.answer(t(lang, "sale.save_error"), show_alert=True)
        return

    await state.clear()
    await _drop_kb(cb)
    await cb.answer(t(lang, "sale.saved_toast", id=sale.number))
    await cb.message.answer(t(lang, "sale.saved", id=sale.number), reply_markup=main_menu(lang))
    recipients, langs = await _recipients(session, settings, user.id, courier_id)
    langs[user.id] = lang
    await send_invoice(bot, sale, settings, recipients, langs, session=session)


# ---------- courier: own invoices of today, corrections within N minutes ----------


async def _edit_minutes(session: AsyncSession) -> int:
    return (await get_company(session)).courier_edit_minutes or 0


@router.message(F.text.in_(variants(BTN_MY)))
async def my_invoices(msg: Message, state: FSMContext, session: AsyncSession, lang: str) -> None:
    await state.clear()
    minutes = await _edit_minutes(session)
    sales = await list_sales(session, today_local(), courier_id=msg.from_user.id)
    if not sales:
        await msg.answer(t(lang, "my.none"), reply_markup=main_menu(lang))
        return
    lines = [t(lang, "my.title", m=minutes), ""]
    from app.services.sales import sale_totals

    for s in sales:
        lines.append(t(lang, "my.line", number=s.number, client=s.client.name, total=fmt_money(sale_totals(s).total)))
    editable = [s for s in sales if courier_can_edit(s, msg.from_user.id, minutes)]
    await msg.answer("\n".join(lines), reply_markup=my_sales_kb(editable, lang) or main_menu(lang))


async def _editable_sale(cb: CallbackQuery, session: AsyncSession, sale_id: int, lang: str):
    sale = await get_sale(session, sale_id)
    minutes = await _edit_minutes(session)
    if sale is None or not courier_can_edit(sale, cb.from_user.id, minutes):
        await cb.answer(t(lang, "edit.expired", m=minutes), show_alert=True)
        return None
    return sale


def _line_label(sale, lang: str):
    def fmt(n, i):
        return t(lang, "edit.line_btn", n=n, name=i.product.title, qty=fmt_qty(i.qty), price=fmt_price(i.entered_price))

    return fmt


@router.callback_query(EditCB.filter(F.action == "back"))
async def edit_back(cb: CallbackQuery, state: FSMContext, lang: str) -> None:
    await state.clear()
    await _drop_kb(cb)
    await cb.answer()


@router.callback_query(EditCB.filter(F.action == "sale"))
async def edit_pick_sale(cb: CallbackQuery, callback_data: EditCB, session: AsyncSession, lang: str) -> None:
    sale = await _editable_sale(cb, session, callback_data.sale, lang)
    if sale is None:
        return
    await cb.message.answer(
        t(lang, "edit.choose_line", number=sale.number), reply_markup=edit_lines_kb(sale, lang, _line_label(sale, lang))
    )
    await cb.answer()


@router.callback_query(EditCB.filter(F.action == "line"))
async def edit_pick_line(cb: CallbackQuery, callback_data: EditCB, session: AsyncSession, lang: str) -> None:
    sale = await _editable_sale(cb, session, callback_data.sale, lang)
    if sale is None:
        return
    item = next((i for i in sale.items if i.id == callback_data.item), None)
    if item is None:
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    text = t(lang, "edit.choose_field", name=item.product.title, qty=fmt_qty(item.qty), unit=item.product.unit,
             price=fmt_price(item.entered_price))  # fmt: skip
    await cb.message.edit_text(text, reply_markup=edit_field_kb(sale.id, item.id, lang))
    await cb.answer()


@router.callback_query(EditCB.filter(F.action.in_({"qty", "price"})))
async def edit_pick_field(
    cb: CallbackQuery, callback_data: EditCB, state: FSMContext, session: AsyncSession, lang: str
) -> None:
    sale = await _editable_sale(cb, session, callback_data.sale, lang)
    if sale is None:
        return
    item = next((i for i in sale.items if i.id == callback_data.item), None)
    if item is None:
        await cb.answer(t(lang, "stale"), show_alert=True)
        return
    await state.set_state(EditFlow.enter_value)
    await state.update_data(edit_sale=sale.id, edit_item=item.id, edit_field=callback_data.action)
    if callback_data.action == "qty":
        prompt = t(lang, "edit.enter_qty", unit=item.product.unit)
    else:
        mode = t(lang, "mode.incl" if sale.vat_scheme == VAT_INCL else "mode.plus")
        prompt = t(lang, "edit.enter_price", unit=item.product.unit, mode=mode)
    await _drop_kb(cb)
    await cb.message.answer(prompt, reply_markup=cancel_kb(lang))
    await cb.answer()


@router.message(EditFlow.enter_value, F.text, ~F.text.startswith("/"))
async def edit_value(
    msg: Message, state: FSMContext, session: AsyncSession, settings: Settings, bot: Bot, lang: str
) -> None:
    data = await state.get_data()
    value = parse_positive(msg.text)
    if value is None:
        await msg.answer(t(lang, "qty.invalid" if data["edit_field"] == "qty" else "price.invalid"))
        return
    sale = await get_sale(session, data["edit_sale"])
    minutes = await _edit_minutes(session)
    if sale is None or not courier_can_edit(sale, msg.from_user.id, minutes):
        await state.clear()
        await msg.answer(t(lang, "edit.expired", m=minutes), reply_markup=main_menu(lang))
        return
    kwargs = {"qty": value} if data["edit_field"] == "qty" else {"price": value}
    try:
        sale = await edit_line(session, sale, data["edit_item"], actor=f"tg:{msg.from_user.id}", **kwargs)
    except SaleError as e:
        await session.rollback()
        await msg.answer(t(lang, e.key, **e.params))
        return
    await state.clear()
    await msg.answer(t(lang, "edit.saved", number=sale.number), reply_markup=main_menu(lang))
    recipients, langs = await _recipients(session, settings, msg.from_user.id)
    langs[msg.from_user.id] = lang
    await send_invoice(bot, sale, settings, recipients, langs, session=session)


@router.callback_query(EditFlow.enter_value, DraftCB.filter(F.action == "cancel"))
async def edit_cancel(cb: CallbackQuery, state: FSMContext, lang: str) -> None:
    await state.clear()
    await _drop_kb(cb)
    await cb.message.answer(t(lang, "sale.cancelled"), reply_markup=main_menu(lang))
    await cb.answer()


# ---------- stale buttons (state lost: restart, TTL expired, old message) ----------


@router.callback_query(PickCB.filter())
@router.callback_query(PageCB.filter())
@router.callback_query(ModeCB.filter())
@router.callback_query(SchemeCB.filter())
@router.callback_query(HintCB.filter())
@router.callback_query(DraftCB.filter())
async def stale(cb: CallbackQuery, lang: str) -> None:
    await _drop_kb(cb)
    await cb.answer(t(lang, "stale"), show_alert=True)
