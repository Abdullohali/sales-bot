"""VAT (НДС) math. Money is ALWAYS Decimal, never float.

Rounding is done PER LINE to 0.01 (tiyin); invoice/report totals are sums of rounded lines,
the same way Didox builds an ESF. Two schemes, chosen for the whole invoice (TZ §3.2.1):

[+НДС] VAT on top (the courier types the price WITHOUT VAT):
    ex    = round(qty * price)
    vat   = round(ex * rate / 100)
    total = ex + vat

[НДС вкл.] VAT included (the courier types the price WITH VAT, what the client pays):
    total = round(qty * price)                  exactly what the courier typed
    vat   = round(total * rate / (100 + rate))
    ex    = total - vat                         rounding remainder goes to the sum without VAT

So ex + vat == total holds exactly in every line. 50 kg × 45 000 [НДС вкл.] gives
2 008 928.57 + 241 071.43 = 2 250 000.00 (acceptance criterion of the TZ).

Line VAT kinds: "12" (12%), "0" (0%), "none" (without VAT); "0" and "none" both mean zero VAT,
Didox tells them apart in the ESF.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

# price entry modes of a line (kept in sale_items.entered_mode)
WITH_VAT = "with_vat"  # [НДС вкл.]
NO_VAT = "no_vat"  # [+НДС]
MODES = (WITH_VAT, NO_VAT)

D2 = Decimal("0.01")
PRICE_Q = Decimal("0.000001")  # price_ex_vat precision stored in DB (Numeric(18, 6))
QTY_Q = Decimal("0.001")  # qty precision stored in DB (Numeric(18, 3))
ZERO = Decimal("0")

KIND_RATES: dict[str, Decimal] = {"12": Decimal("12"), "0": ZERO, "none": ZERO}


def q2(x: Decimal) -> Decimal:
    return x.quantize(D2, rounding=ROUND_HALF_UP)


def rate_of(kind: str) -> Decimal:
    """Percent of a VAT kind; an unknown numeric kind (an old rate such as "15") is used as is."""
    if kind in KIND_RATES:
        return KIND_RATES[kind]
    return Decimal(kind)


def kind_of(rate: Decimal) -> str:
    """VAT kind for a numeric rate (12 -> "12", 0 -> "0")."""
    return format(Decimal(rate).normalize(), "f")


def mode_of_scheme(scheme: str) -> str:
    return WITH_VAT if scheme == "incl" else NO_VAT


def scheme_of_mode(mode: str) -> str:
    return "incl" if mode == WITH_VAT else "plus"


def price_ex_from_input(entered: Decimal, mode: str, rate: Decimal) -> Decimal:
    """Convert the price typed by the courier to the price without VAT (6 decimals)."""
    if mode not in MODES:
        raise ValueError(f"unknown price mode: {mode}")
    if mode == WITH_VAT:
        return (entered / (1 + rate / 100)).quantize(PRICE_Q, rounding=ROUND_HALF_UP)
    return entered.quantize(PRICE_Q, rounding=ROUND_HALF_UP)


def price_in_mode(price_ex: Decimal, mode: str, rate: Decimal) -> Decimal:
    """Price without VAT shown the way it is typed in `mode` (a hint in the bot), to the tiyin."""
    return q2(price_ex * (1 + rate / 100)) if mode == WITH_VAT else q2(price_ex)


@dataclass(frozen=True)
class Amounts:
    ex: Decimal = ZERO
    vat: Decimal = ZERO
    total: Decimal = ZERO

    def __add__(self, other: "Amounts") -> "Amounts":
        return Amounts(self.ex + other.ex, self.vat + other.vat, self.total + other.total)

    def __sub__(self, other: "Amounts") -> "Amounts":
        return Amounts(self.ex - other.ex, self.vat - other.vat, self.total - other.total)


def calc_line(qty: Decimal, entered: Decimal, mode: str, rate: Decimal) -> Amounts:
    """Sums of one line from the price as typed (`mode` = scheme of the invoice)."""
    if mode not in MODES:
        raise ValueError(f"unknown price mode: {mode}")
    if mode == WITH_VAT:
        total = q2(qty * entered)
        vat = q2(total * rate / (100 + rate))
        return Amounts(ex=total - vat, vat=vat, total=total)
    ex = q2(qty * entered)
    vat = q2(ex * rate / 100)
    return Amounts(ex=ex, vat=vat, total=ex + vat)


def line_amounts(qty: Decimal, price_ex: Decimal, rate: Decimal, entered_with_vat: Decimal | None = None) -> Amounts:
    """Sums of a line from the price without VAT, or from the price with VAT when it was typed so."""
    if entered_with_vat is not None:
        return calc_line(qty, entered_with_vat, WITH_VAT, rate)
    return calc_line(qty, price_ex, NO_VAT, rate)


def part_amounts(line: Amounts, line_qty: Decimal, qty: Decimal) -> Amounts:
    """Sums of `qty` out of a line of `line_qty` (returns): proportional, the whole line exactly."""
    if qty >= line_qty:
        return line
    total = q2(line.total * qty / line_qty)
    vat = q2(line.vat * qty / line_qty)
    return Amounts(ex=total - vat, vat=vat, total=total)


def sum_amounts(lines) -> Amounts:
    acc = Amounts()
    for a in lines:
        acc = acc + a
    return acc
