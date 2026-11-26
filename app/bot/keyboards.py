from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.i18n import LANG_NAMES, LANGS, t
from app.services.vat import WITH_VAT

PAGE_SIZE = 8

# Reply-keyboard buttons are matched by their text in any language (see app.i18n.variants).
BTN_NEW_SALE = "btn.new_sale"
BTN_REPORT = "btn.report"
BTN_LANG = "btn.lang"
BTN_MY = "btn.my_invoices"
BTN_SHARE_PHONE = "btn.share_phone"


class PickCB(CallbackData, prefix="pick"):
    kind: str  # "k" courier | "c" client | "d" delivery point (0 = none) | "p" product
    id: int


class SchemeCB(CallbackData, prefix="sch"):
    pass


class HintCB(CallbackData, prefix="hint"):
    kind: str  # "l" last price for this client | "d" price of the day


class EditCB(CallbackData, prefix="ed"):
    action: str  # sale | line | qty | price | back
    sale: int
    item: int = 0


class PageCB(CallbackData, prefix="pg"):
    kind: str
    page: int
    reset: bool = False  # drop search query


class ModeCB(CallbackData, prefix="mode"):
    pass


class DraftCB(CallbackData, prefix="dr"):
    action: str  # add | finish | undo | cancel


class LangCB(CallbackData, prefix="lang"):
    code: str


def main_menu(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t(lang, BTN_NEW_SALE)), KeyboardButton(text=t(lang, BTN_REPORT))],
            [KeyboardButton(text=t(lang, BTN_MY)), KeyboardButton(text=t(lang, BTN_LANG))],
        ],
        resize_keyboard=True,
    )


def phone_kb(lang: str) -> ReplyKeyboardMarkup:
    """Single button that sends the user's own contact (Telegram asks for confirmation)."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t(lang, BTN_SHARE_PHONE), request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def lang_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for code in LANGS:
        b.button(text=LANG_NAMES[code], callback_data=LangCB(code=code))
    b.adjust(3)
    return b.as_markup()


def _cancel_button(lang: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=t(lang, "btn.cancel"), callback_data=DraftCB(action="cancel").pack())


def _pick_text(kind: str, r) -> str:
    if kind == "p":
        return f"{r.title} ({r.unit})"
    return r.name


def _pick_id(kind: str, r) -> int:
    return r.tg_id if kind == "k" else r.id


def picker_kb(
    kind: str,
    rows: list,
    page: int,
    total: int,
    searching: bool,
    lang: str,
    scheme: str | None = None,
) -> InlineKeyboardMarkup:
    """`scheme`: show the [+НДС] / [НДС вкл.] switch (product picker before the first line)."""
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=_pick_text(kind, r), callback_data=PickCB(kind=kind, id=_pick_id(kind, r)))
    b.adjust(2)

    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=PageCB(kind=kind, page=page - 1).pack()))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=PageCB(kind=kind, page=page + 1).pack()))
    if nav:
        b.row(*nav)
    if searching:
        b.row(
            InlineKeyboardButton(
                text=t(lang, "btn.reset_search"), callback_data=PageCB(kind=kind, page=0, reset=True).pack()
            )
        )
    if scheme:
        key = "btn.scheme_to_plus" if scheme == "incl" else "btn.scheme_to_incl"
        b.row(InlineKeyboardButton(text=t(lang, key), callback_data=SchemeCB().pack()))
    b.row(_cancel_button(lang))
    return b.as_markup()


def points_kb(points: list, lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for p in points:
        b.button(text=p.name, callback_data=PickCB(kind="d", id=p.id))
    b.button(text=t(lang, "btn.no_point"), callback_data=PickCB(kind="d", id=0))
    b.adjust(1)
    b.row(_cancel_button(lang))
    return b.as_markup()


def price_hint_kb(hints: dict[str, str], lang: str) -> InlineKeyboardMarkup:
    """One-tap price suggestions: {"l": "45 000", "d": "46 000"} (already formatted)."""
    rows = []
    if "l" in hints:
        rows.append([InlineKeyboardButton(text=t(lang, "btn.hint_last", price=hints["l"]),
                                          callback_data=HintCB(kind="l").pack())])  # fmt: skip
    if "d" in hints:
        rows.append([InlineKeyboardButton(text=t(lang, "btn.hint_day", price=hints["d"]),
                                          callback_data=HintCB(kind="d").pack())])  # fmt: skip
    rows.append([_cancel_button(lang)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def price_mode_kb(mode: str, lang: str) -> InlineKeyboardMarkup:
    text = t(lang, "btn.mode_to_no_vat") if mode == WITH_VAT else t(lang, "btn.mode_to_with_vat")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=ModeCB().pack())],
            [_cancel_button(lang)],
        ]
    )


def my_sales_kb(editable: list, lang: str) -> InlineKeyboardMarkup | None:
    if not editable:
        return None
    b = InlineKeyboardBuilder()
    for s in editable:
        b.button(text=t(lang, "btn.edit_n", number=s.number), callback_data=EditCB(action="sale", sale=s.id))
    b.adjust(2)
    return b.as_markup()


def edit_lines_kb(sale, lang: str, fmt_line) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for n, i in enumerate(sale.items, start=1):
        b.button(text=fmt_line(n, i), callback_data=EditCB(action="line", sale=sale.id, item=i.id))
    b.adjust(1)
    b.row(InlineKeyboardButton(text=t(lang, "btn.cancel"), callback_data=EditCB(action="back", sale=0).pack()))
    return b.as_markup()


def edit_field_kb(sale_id: int, item_id: int, lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn.edit_qty"), callback_data=EditCB(action="qty", sale=sale_id, item=item_id))
    b.button(text=t(lang, "btn.edit_price"), callback_data=EditCB(action="price", sale=sale_id, item=item_id))
    b.button(text=t(lang, "btn.cancel"), callback_data=EditCB(action="back", sale=0))
    b.adjust(2)
    return b.as_markup()


def cancel_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_cancel_button(lang)]])


def draft_kb(has_items: bool, lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn.add_more"), callback_data=DraftCB(action="add"))
    if has_items:
        b.button(text=t(lang, "btn.finish"), callback_data=DraftCB(action="finish"))
        b.button(text=t(lang, "btn.undo"), callback_data=DraftCB(action="undo"))
    b.button(text=t(lang, "btn.cancel"), callback_data=DraftCB(action="cancel"))
    b.adjust(2)
    return b.as_markup()
