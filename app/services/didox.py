"""Export of invoices for loading ESF into Didox (TZ §3.3).

Excel: one row per invoice line with the ESF fields. JSON: one document per invoice in the
structure of the e-invoice (factura) used by soliq.uz / Didox (FacturaDoc, ContractDoc,
Seller/Buyer, ProductList). Field names follow the public factura format; check against a sample
export from the customer's Didox account before the first real upload (TZ open question:
Didox API access). Integration through the API is the next stage.
"""

import json
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font

from app.db.models import Sale
from app.services.documents import party_of
from app.services.sales import item_amounts, sale_totals
from app.services.vat import rate_of

ORIGIN_PURCHASE = 2  # factura "Origin": 2 = purchase and sale (Купля-продажа)

XLSX_COLUMNS = [
    "№ документа", "Дата документа", "№ договора", "Дата договора", "ИНН продавца", "ИНН покупателя",
    "Наименование покупателя", "Адрес покупателя", "Р/с покупателя", "МФО покупателя", "Доверенность №",
    "Доверенность дата", "Получатель (ФИО)", "Получатель (ПИНФЛ)", "№ строки", "Наименование товара",
    "ИКПУ", "Ед. изм.", "Код ед. изм.", "Количество", "Цена", "Стоимость поставки", "Без НДС",
    "Ставка НДС", "Сумма НДС", "Стоимость с НДС", "Происхождение",
]  # fmt: skip
TEXT_COLS = {5, 6, 9, 10, 14, 17, 19}


def _n(x: Decimal):
    return int(x) if x == x.to_integral_value() else float(x)


def build_xlsx(sales: list[Sale], company) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "ESF"
    ws.append(XLSX_COLUMNS)
    for c in ws[1]:
        c.font = Font(bold=True)
    seller = party_of(company)
    for s in sales:
        buyer = party_of(s.client)
        for n, i in enumerate(s.items, start=1):
            a = item_amounts(i)
            ws.append([
                s.number, s.sale_date.isoformat(), s.contract.number if s.contract else "",
                s.contract.date.isoformat() if s.contract else "", seller.inn or "", buyer.inn or "",
                buyer.name or "", buyer.address or "", buyer.bank_account or "", buyer.mfo or "", s.poa_number or "",
                s.poa_date.isoformat() if s.poa_date else "", s.poa_person or "", s.poa_pinfl or "", n,
                i.product.title, i.product.ikpu or "", i.product.unit, i.product.unit_code or "", _n(i.qty),
                _n(i.price_ex_vat.quantize(Decimal("0.01"))), _n(a.ex), "Да" if i.vat_kind == "none" else "",
                "" if i.vat_kind == "none" else _n(rate_of(i.vat_kind)), _n(a.vat), _n(a.total), "Купля-продажа",
            ])  # fmt: skip
            for col in TEXT_COLS:
                ws.cell(row=ws.max_row, column=col).number_format = "@"
    ws.freeze_panes = "A2"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def factura(sale: Sale, company) -> dict:
    seller, buyer = party_of(company), party_of(sale.client)
    tot = sale_totals(sale)
    products = []
    for n, i in enumerate(sale.items, start=1):
        a = item_amounts(i)
        products.append({
            "OrdNo": n,
            "CatalogCode": i.product.ikpu,
            "Name": i.product.title,
            "MeasureName": i.product.unit,
            "PackageCode": i.product.unit_code,
            "Count": str(i.qty.normalize()),
            "Summa": str(i.price_ex_vat.quantize(Decimal("0.01"))),
            "DeliverySum": str(a.ex),
            "WithoutVat": i.vat_kind == "none",
            "VatRate": 0 if i.vat_kind == "none" else int(rate_of(i.vat_kind)),
            "VatSum": str(a.vat),
            "DeliverySumWithVat": str(a.total),
            "Origin": ORIGIN_PURCHASE,
        })  # fmt: skip
    return {
        "FacturaDoc": {"FacturaNo": str(sale.number), "FacturaDate": sale.sale_date.isoformat()},
        "ContractDoc": {
            "ContractNo": sale.contract.number if sale.contract else None,
            "ContractDate": sale.contract.date.isoformat() if sale.contract else None,
        },
        "FacturaEmpowermentDoc": {
            "EmpowermentNo": sale.poa_number,
            "EmpowermentDateOfIssue": sale.poa_date.isoformat() if sale.poa_date else None,
            "AgentFio": sale.poa_person,
            "AgentPinfl": sale.poa_pinfl,
        },
        "SellerTin": seller.inn,
        "Seller": {
            "Name": seller.name,
            "Address": seller.address,
            "Account": seller.bank_account,
            "BankId": seller.mfo,
            "VatRegCode": seller.vat_reg_code,
            "Director": sale.director,
            "Accountant": sale.chief_accountant,
            "ItemReleasedFio": sale.released_by,
        },  # fmt: skip
        "BuyerTin": buyer.inn,
        "Buyer": {
            "Name": buyer.name,
            "Address": buyer.address,
            "Account": buyer.bank_account,
            "BankId": buyer.mfo,
            "VatRegCode": buyer.vat_reg_code,
        },  # fmt: skip
        "ProductList": {"Tin": seller.inn, "HasVat": tot.vat > 0, "Products": products},
        "Totals": {"DeliverySum": str(tot.ex), "VatSum": str(tot.vat), "DeliverySumWithVat": str(tot.total)},
    }


def build_json(sales: list[Sale], company) -> bytes:
    return json.dumps([factura(s, company) for s in sales], ensure_ascii=False, indent=2).encode()
