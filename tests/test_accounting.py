"""TZ MIR acceptance criteria: ESF data rules, VAT schemes, numbering, history, payments, debts,
reconciliation act, returns, closed periods, and every new admin page."""

from datetime import date, timedelta
from decimal import Decimal as D
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.config import get_settings
from app.db.models import Contract, DeliveryPoint, OpeningBalance, Payment, Sale, SaleHistory
from app.services import catalog, didox, ledger, periods, returns
from app.services.sales import (
    SaleError,
    build_item,
    create_sale,
    edit_line,
    get_sale,
    sale_totals,
    soft_delete_sale,
    update_sale,
)
from app.services.vat import NO_VAT, WITH_VAT, calc_line
from tests.test_import import login, panel  # noqa: F401  (fixture)

DAY = date(2026, 11, 12)
IKPU = "07099001001000000"


@pytest.fixture
def strict_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "REQUIRE_COMPLETE_DIRECTORY", True)


async def _ready(session, name="Korzinka", inn="123456789"):
    client, _ = await catalog.add_client(session, name, inn)
    client.legal_name, client.address = f"OOO {name}", "Toshkent"
    client.bank_account, client.mfo, client.bank_name = "2020" + "0" * 16, "00014", "Kapitalbank"
    product = (await catalog.upsert_product(session, "Bulg'or qalampiri", "кг", IKPU, "166")).product
    await catalog.set_courier(session, 555, "Begzod")
    await session.commit()
    return client, product


async def _sale(session, client, product, qty="50", price="45000", mode=NO_VAT, day=DAY, **kw):
    item = build_item(product, D(qty), D(price), mode, D("12"))
    return await create_sale(session, client_id=client.id, courier_id=555, items=[item], sale_date=day, **kw)


# ---------- VAT (TZ §3.2.1 acceptance) ----------


def test_vat_included_2_250_000():
    a = calc_line(D("50"), D("45000"), WITH_VAT, D("12"))
    assert (a.ex, a.vat, a.total) == (D("2008928.57"), D("241071.43"), D("2250000.00"))


def test_vat_on_top_2_520_000():
    a = calc_line(D("50"), D("45000"), NO_VAT, D("12"))
    assert (a.ex, a.vat, a.total) == (D("2250000.00"), D("270000.00"), D("2520000.00"))


async def test_stored_sums_and_vat_kinds(session):
    client, product = await _ready(session)
    sale = await _sale(session, client, product, mode=WITH_VAT, vat_scheme="incl")
    i = sale.items[0]
    assert (i.sum_ex, i.vat_sum, i.total) == (D("2008928.57"), D("241071.43"), D("2250000.00"))
    product.default_vat_kind = "none"
    item = build_item(product, D("2"), D("1000"), NO_VAT, D("0"), vat_kind="none")
    s2 = await create_sale(session, client_id=client.id, courier_id=555, items=[item], sale_date=DAY)
    assert s2.items[0].vat_kind == "none" and sale_totals(s2).vat == 0


# ---------- directory rules (TZ §2, acceptance: no invoice without IKPU / INN) ----------


async def test_no_invoice_without_ikpu_or_inn(session, strict_on):
    client, product = await _ready(session)
    bare = (await catalog.upsert_product(session, "Лук")).product
    with pytest.raises(SaleError) as e:
        await _sale(session, client, bare)
    assert e.value.key == "sale.product_incomplete"
    nobody, _ = await catalog.add_client(session, "Без ИНН")
    with pytest.raises(SaleError) as e:
        await _sale(session, nobody, product)
    assert e.value.key == "sale.client_incomplete"
    with pytest.raises(catalog.InvalidIkpu):
        await catalog.upsert_product(session, "Морковь", "кг", "0" * 17)
    rows, _ = await catalog.list_page(session, catalog.Product, ready_only=True)
    assert [p.name for p in rows] == ["Bulg'or qalampiri"]


async def test_units_kg_is_one_unit_with_code(session):
    a = (await catalog.upsert_product(session, "A", "kg", IKPU, "166")).product
    b = (await catalog.upsert_product(session, "B", "КГ")).product
    assert a.unit == b.unit == "кг" and a.unit_id == b.unit_id and b.unit_code == "166"


async def test_merge_duplicate_clients(session):
    main, product = await _ready(session, "Aeroport")
    branch, _ = await catalog.add_client(session, "Aeroport 2")
    s = await _sale(session, branch, product)
    await catalog.merge_clients(session, branch, main)
    sale = await get_sale(session, s.id)
    assert sale.client_id == main.id and sale.delivery_point.name == "Aeroport 2" and branch.active is False


# ---------- numbering, history, locks (TZ §3.1, §3.4) ----------


async def test_numbers_have_no_gaps_after_a_failed_save(session):
    client, product = await _ready(session)
    first = await _sale(session, client, product)
    cid, pid, first_number = client.id, product.id, first.number
    await periods.close_month(session, date(2026, 10, 1), "web:buh")
    with pytest.raises(SaleError):
        await _sale(session, client, product, day=date(2026, 10, 5))
    await session.rollback()  # expires loaded objects
    client, product = await session.get(catalog.Client, cid), await session.get(catalog.Product, pid)
    second = await _sale(session, client, product)
    assert (first_number, second.number) == (1, 2)


async def test_edit_history_and_locks(session):
    client, product = await _ready(session)
    sale = await _sale(session, client, product)
    sale = await edit_line(session, sale, sale.items[0].id, actor="tg:555", qty=D("40"))
    assert sale_totals(sale).total == D("2016000.00")
    rows = (await session.scalars(select(SaleHistory).where(SaleHistory.sale_id == sale.id))).all()
    assert [h.action for h in rows] == ["create", "edit"]
    assert rows[1].before["items"][0]["qty"] == "50" and rows[1].after["items"][0]["qty"] == "40"

    sale.esf_status = "signed"
    await session.commit()
    with pytest.raises(SaleError) as e:
        await update_sale(session, sale, actor="web:buh", header={"comment": "x"})
    assert e.value.key == "lock.signed"
    assert await soft_delete_sale(session, sale.id, "web:buh", "дубль") == "lock.signed"


async def test_soft_delete_needs_reason_and_restores(session):
    client, product = await _ready(session)
    sale = await _sale(session, client, product)
    assert await soft_delete_sale(session, sale.id, "web:buh", "дубль") == "ok"
    from app.services.sales import restore_sale

    assert await restore_sale(session, sale.id, "web:buh") == "ok"
    actions = [h.action for h in (await session.scalars(select(SaleHistory).order_by(SaleHistory.id))).all()]
    assert actions == ["create", "delete", "restore"]


async def test_scheme_change_keeps_typed_prices(session):
    client, product = await _ready(session)
    sale = await _sale(session, client, product)
    sale = await update_sale(session, sale, actor="web:buh", header={"vat_scheme": "incl"})
    assert sale_totals(sale).total == D("2250000.00")


# ---------- payments, debts, act, returns (TZ §4) ----------


async def test_payment_fifo_and_debt(session):
    client, product = await _ready(session)
    session.add(Contract(client_id=client.id, number="1", date=DAY - timedelta(days=30),
                         valid_to=DAY + timedelta(days=300), payment_delay_days=5))  # fmt: skip
    await session.commit()
    s1 = await _sale(session, client, product, qty="10", price="10000")  # 112 000
    s2 = await _sale(session, client, product, qty="10", price="10000", day=DAY + timedelta(days=1))
    rows = await ledger.debts(session, DAY + timedelta(days=10))
    assert rows[0].debt == D("224000.00") and rows[0].overdue == D("224000.00") and rows[0].overdue_days == 5

    await ledger.add_payment(session, client_id=client.id, amount=D("150000"), day=DAY + timedelta(days=2))
    paid = await ledger.paid_by_sale(session, [s1.id, s2.id])
    assert paid == {s1.id: D("112000.00"), s2.id: D("38000.00")}  # the oldest invoice first
    s1 = await get_sale(session, s1.id)
    assert (await ledger.sale_status(session, s1))[0] == "paid"
    rows = await ledger.debts(session, DAY + timedelta(days=10))
    assert rows[0].debt == D("74000.00")  # reduced exactly by the payment
    assert await ledger.has_overdue_or_over_limit(session, client.id, DAY + timedelta(days=10))


async def test_manual_allocation_and_deleted_invoice(session):
    client, product = await _ready(session)
    s1 = await _sale(session, client, product, qty="1", price="1000")
    s2 = await _sale(session, client, product, qty="1", price="1000")
    pay = await ledger.add_payment(session, client_id=client.id, amount=D("1120"), day=DAY)
    pay = await session.get(Payment, pay.id)
    await ledger.set_manual_allocation(session, pay, {s2.id: D("1120")})
    assert await ledger.paid_by_sale(session, [s1.id, s2.id]) == {s2.id: D("1120.00")}
    await soft_delete_sale(session, s2.id, "web:buh", "ошибка")
    assert await ledger.paid_by_sale(session, [s2.id]) == {}  # its money became an advance


async def test_return_reduces_debt_and_act(session):
    client, product = await _ready(session)
    session.add(OpeningBalance(client_id=client.id, date=DAY - timedelta(days=60), amount=D("50000")))
    await session.commit()
    sale = await _sale(session, client, product, qty="10", price="10000")  # 112 000
    cid = client.id
    ret = await returns.create_return(session, sale, lines={sale.items[0].id: D("2.5")}, reason="spoiled",
                                      by="web:buh", day=DAY)  # fmt: skip
    assert returns.return_totals(ret).total == D("28000.00")
    with pytest.raises(SaleError):
        await returns.create_return(session, await get_sale(session, sale.id),
                                    lines={sale.items[0].id: D("8")}, reason="other", by="buh", day=DAY)  # fmt: skip
    await session.rollback()
    client = await session.get(catalog.Client, cid)
    await ledger.add_payment(session, client_id=client.id, amount=D("30000"), day=DAY + timedelta(days=1))

    act = await ledger.reconciliation(session, client.id, DAY - timedelta(days=1), DAY + timedelta(days=5))
    assert act.opening == D("50000")
    assert [x.kind for x in act.lines] == ["sale", "return", "payment"]
    assert act.closing == D("50000") + D("112000") - D("28000") - D("30000")
    rows = await ledger.debts(session, DAY + timedelta(days=5))
    assert rows[0].debt == act.closing


async def test_closed_period_blocks_payments(session):
    client, _ = await _ready(session)
    await periods.close_month(session, DAY, "web:buh")
    with pytest.raises(SaleError):
        await ledger.add_payment(session, client_id=client.id, amount=D("1"), day=DAY)


# ---------- exports ----------


async def test_didox_export(session):
    client, product = await _ready(session)
    sale = await _sale(session, client, product, mode=WITH_VAT, vat_scheme="incl")
    company = await catalog.get_company(session)
    doc = didox.factura(sale, company)
    p = doc["ProductList"]["Products"][0]
    assert p["CatalogCode"] == IKPU and p["VatSum"] == "241071.43" and p["DeliverySumWithVat"] == "2250000.00"
    ws = load_workbook(BytesIO(didox.build_xlsx([sale], company))).active
    assert ws.cell(row=2, column=17).value == IKPU and ws.cell(row=2, column=27).value == "Купля-продажа"


# ---------- admin panel pages ----------


async def test_panel_pages_render(panel, session):  # noqa: F811
    client, product = await _ready(session)
    session.add(DeliveryPoint(client_id=client.id, name="Chilonzor"))
    await session.commit()
    sale = await _sale(session, client, product)
    pay = await ledger.add_payment(session, client_id=client.id, amount=D("1000"), day=DAY)
    login(panel, "buh")
    for url in (
        "/admin/", "/admin/?p=month", "/admin/?p=quarter", f"/admin/invoice/{sale.id}/edit",
        f"/admin/invoice/{sale.id}/history", f"/admin/invoice/{sale.id}/return",
        f"/admin/invoices/delete?pks={sale.id}",
        f"/admin/invoices/esf?pks={sale.id}", f"/admin/didox-export?pks={sale.id}", f"/admin/payment/{pay.id}/allocate",
        f"/admin/clients/merge?pks={client.id}", "/admin/periods", "/admin/debts", f"/admin/debts?client={client.id}",
        f"/admin/act?client={client.id}&from=2026-01-01&to=2026-12-31", "/admin/bank-import",
        "/admin/sale/list", f"/admin/sale/details/{sale.id}", "/admin/payment/list", "/admin/contract/list",
        "/admin/unit/list", "/admin/daily-price/list", "/admin/delivery-point/list", "/admin/return/list",
        "/admin/opening-balance/list", "/admin/container-movement/list", "/admin/client/list?esf_ready=false",
        "/admin/product/list?esf_ready=true",
        *[f"/admin/reports?r={k}&from=2026-11-01&to=2026-11-30" for k in
          ("daily", "clients", "products", "periods", "couriers", "no_esf", "payments", "prices", "containers")],
    ):  # fmt: skip
        r = panel.get(url + ("&" if "?" in url else "?") + "lang=ru")
        assert r.status_code == 200, url
    r = panel.get("/admin/reports?r=clients&from=2026-11-01&to=2026-11-30&xlsx=1")
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert panel.get(f"/admin/didox-export?pks={sale.id}&format=json").json()[0]["FacturaDoc"]["FacturaNo"] == "1"
    assert panel.get("/admin/reports/1c?from=2026-11-01&to=2026-11-30").status_code == 200
    assert panel.get(f"/admin/invoice/{sale.id}/xlsx").status_code == 200


async def test_panel_edit_invoice_and_esf(panel, session):  # noqa: F811
    client, product = await _ready(session)
    sale = await _sale(session, client, product)
    login(panel, "buh")
    form = {"what": "invoice", "sale_date": DAY.isoformat(), "client_id": client.id, "courier_id": 555,
            "vat_scheme": "plus", "line_id": sale.items[0].id, "product_id": product.id, "qty": "40",
            "price": "45000", "vat_kind": "12", "poa_number": "7", "poa_person": "Aliyev"}  # fmt: skip
    r = panel.post(f"/admin/invoice/{sale.id}/edit", data=form, follow_redirects=False)
    assert r.status_code == 302
    r = panel.post(f"/admin/invoice/{sale.id}/edit", data={"what": "esf", "esf_status": "signed", "esf_number": "E1"},
                   follow_redirects=False)  # fmt: skip
    assert r.status_code == 302
    fresh = await get_sale(session, sale.id)
    assert fresh.poa_person == "Aliyev" and fresh.esf_status == "signed" and sale_totals(fresh).ex == D("1800000.00")
    r = panel.post(f"/admin/invoice/{sale.id}/edit", data=form)
    assert "ЭСФ подписан" in r.text  # closed after signing
    r = panel.get(f"/admin/invoice/{sale.id}/history?lang=ru")
    assert "Изменена" in r.text and "Aliyev" in r.text


async def test_delete_requires_reason(panel, session):  # noqa: F811
    client, product = await _ready(session)
    sale = await _sale(session, client, product)
    login(panel, "buh")
    r = panel.post(f"/admin/invoices/delete?pks={sale.id}&lang=ru", data={"reason": " "})
    assert "Укажите причину" in r.text
    panel.post(f"/admin/invoices/delete?pks={sale.id}", data={"reason": "дубль"}, follow_redirects=False)
    assert (await session.scalar(select(Sale.delete_reason).where(Sale.id == sale.id))) == "дубль"


async def test_bank_statement_import(panel, session):  # noqa: F811
    client, product = await _ready(session)
    await _sale(session, client, product, qty="1", price="1000")
    csv = (
        "Дата;Кредит;ИНН плательщика;№ документа;Назначение\n"
        "2026-11-13;1120;123456789;55;оплата\n2026-11-13;5;999999999;56;x\n"
    )
    login(panel, "buh")
    r = panel.post("/admin/bank-import?lang=ru", files={"file": ("s.csv", csv.encode())})
    assert "ИНН не найден" in r.text and "Korzinka" in r.text
    import html
    import re

    payload = html.unescape(re.search(r'name="payload" value="([^"]*)"', r.text).group(1))
    r = panel.post("/admin/bank-import?lang=ru", data={"payload": payload, "line": ["2", "3"]})
    assert "Загружено оплат: 1" in r.text
    r = panel.post("/admin/bank-import?lang=ru", data={"payload": payload, "line": ["2"]})
    assert "Загружено оплат: 0" in r.text  # the same statement twice is not loaded again
    rows = await ledger.debts(session, DAY + timedelta(days=5))
    assert rows[0].debt == 0


async def test_courier_cannot_log_in_to_panel(panel):  # noqa: F811
    r = panel.post("/admin/login", data={"username": "Begzod", "password": "whatever1"}, follow_redirects=False)
    assert r.status_code != 302 or "login" in r.headers.get("location", "")


async def test_accountant_cannot_manage_users(panel):  # noqa: F811
    login(panel, "buh")
    assert panel.get("/admin/admin-user/list").status_code in (403, 404)
    assert panel.get("/admin/company-settings/list").status_code in (403, 404)
