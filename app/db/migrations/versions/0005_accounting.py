"""sales accounting (TZ MIR): units, client details, delivery points, contracts, ESF fields,
per-line VAT and stored sums, gapless numbers, company settings, history, closed periods,
prices of the day, payments, opening balances, returns, returnable boxes

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-26 12:00:00

Data:
- units are built from the units already typed in products; "kg"/"KG"/"кг." become "кг";
  a product's unit code becomes the code of its unit;
- invoice numbers keep their values (number = id), the counter continues from the largest;
- the stored sums of old invoice lines are calculated with the rule those invoices were issued with,
  so no printed invoice changes.
"""
from decimal import ROUND_HALF_UP, Decimal
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MONEY = sa.Numeric(precision=18, scale=2)
UNIT_ALIASES = {"kg": "кг", "кг.": "кг", "килограмм": "кг", "kilogram": "кг", "sht": "шт", "шт.": "шт", "dona": "шт"}


def _unit(raw) -> str:
    s = " ".join(str(raw or "").split()).lower()
    return UNIT_ALIASES.get(s, s) or "кг"


def _q2(x: Decimal) -> Decimal:
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def upgrade() -> None:
    bind = op.get_bind()

    # ---------- units + products ----------
    op.create_table(
        'units',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=20), nullable=False),
        sa.Column('code', sa.String(length=20), nullable=True),
        sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('name'),
    )
    op.add_column('products', sa.Column('sort', sa.String(length=100), nullable=True))
    op.add_column('products', sa.Column('unit_id', sa.Integer(), nullable=True))
    op.add_column('products', sa.Column('default_vat_kind', sa.String(length=4), server_default='12', nullable=False))
    op.create_foreign_key('products_unit_id_fkey', 'products', 'units', ['unit_id'], ['id'])

    products = bind.execute(sa.text("SELECT id, unit, unit_code FROM products ORDER BY id")).all()
    codes: dict[str, str | None] = {}
    for _, unit, code in products:
        name = _unit(unit)
        if codes.get(name) is None:
            codes[name] = (code or "").strip() or None
    codes.setdefault("кг", None)
    unit_ids = {}
    for name, code in codes.items():
        unit_ids[name] = bind.execute(
            sa.text("INSERT INTO units (name, code, active) VALUES (:n, :c, true) RETURNING id"), {"n": name, "c": code}
        ).scalar_one()
    for pid, unit, _ in products:
        name = _unit(unit)
        bind.execute(
            sa.text("UPDATE products SET unit = :u, unit_id = :i, unit_code = :c WHERE id = :p"),
            {"u": name, "i": unit_ids[name], "c": codes[name], "p": pid},
        )

    # ---------- clients ----------
    for col in (
        sa.Column('legal_name', sa.String(length=300), nullable=True),
        sa.Column('address', sa.String(length=300), nullable=True),
        sa.Column('bank_account', sa.String(length=20), nullable=True),
        sa.Column('mfo', sa.String(length=5), nullable=True),
        sa.Column('bank_name', sa.String(length=200), nullable=True),
        sa.Column('vat_reg_code', sa.String(length=20), nullable=True),
        sa.Column('director', sa.String(length=150), nullable=True),
        sa.Column('phone', sa.String(length=30), nullable=True),
        sa.Column('default_vat_scheme', sa.String(length=4), server_default='plus', nullable=False),
    ):
        op.add_column('clients', col)
    # one INN = one client from now on; a repeated INN (branches saved as separate clients)
    # stays only on the oldest row, the others are merged by the accountant
    bind.execute(sa.text(
        "UPDATE clients SET inn = NULL WHERE inn IS NOT NULL AND id <> "
        "(SELECT min(c2.id) FROM clients c2 WHERE c2.inn = clients.inn)"
    ))
    op.drop_index('ix_clients_inn', table_name='clients')
    op.create_index(
        'uq_clients_inn', 'clients', ['inn'], unique=True,
        postgresql_where=sa.text('inn IS NOT NULL'), sqlite_where=sa.text('inn IS NOT NULL'),
    )

    op.create_table(
        'delivery_points',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('address', sa.String(length=300), nullable=True),
        sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_delivery_points_client_id'), 'delivery_points', ['client_id'], unique=False)

    op.create_table(
        'contracts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('number', sa.String(length=50), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('valid_to', sa.Date(), nullable=False),
        sa.Column('payment_delay_days', sa.Integer(), server_default='0', nullable=False),
        sa.Column('debt_limit', MONEY, nullable=True),
        sa.Column('file_name', sa.String(length=200), nullable=True),
        sa.Column('file_data', sa.LargeBinary(), nullable=True),
        sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_contracts_client_id'), 'contracts', ['client_id'], unique=False)

    # ---------- sales ----------
    for col in (
        sa.Column('number', sa.Integer(), nullable=True),
        sa.Column('delivery_point_id', sa.Integer(), nullable=True),
        sa.Column('contract_id', sa.Integer(), nullable=True),
        sa.Column('vat_scheme', sa.String(length=4), server_default='plus', nullable=False),
        sa.Column('poa_number', sa.String(length=50), nullable=True),
        sa.Column('poa_date', sa.Date(), nullable=True),
        sa.Column('poa_person', sa.String(length=150), nullable=True),
        sa.Column('poa_pinfl', sa.String(length=14), nullable=True),
        sa.Column('director', sa.String(length=150), nullable=True),
        sa.Column('chief_accountant', sa.String(length=150), nullable=True),
        sa.Column('released_by', sa.String(length=150), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('esf_status', sa.String(length=12), server_default='not_issued', nullable=False),
        sa.Column('esf_number', sa.String(length=50), nullable=True),
        sa.Column('esf_date', sa.Date(), nullable=True),
        sa.Column('created_by', sa.String(length=100), nullable=True),
        sa.Column('checked_by', sa.String(length=100), nullable=True),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('delete_reason', sa.String(length=300), nullable=True),
    ):
        op.add_column('sales', col)
    bind.execute(sa.text("UPDATE sales SET number = id, created_by = 'tg:' || courier_id"))
    # the scheme of an old invoice = how its lines were typed
    bind.execute(sa.text(
        "UPDATE sales SET vat_scheme = 'incl' WHERE id IN (SELECT sale_id FROM sale_items WHERE entered_mode = 'with_vat')"
    ))
    op.alter_column('sales', 'number', nullable=False)
    op.create_unique_constraint('sales_number_key', 'sales', ['number'])
    op.create_index(op.f('ix_sales_client_id'), 'sales', ['client_id'], unique=False)
    op.create_foreign_key('sales_delivery_point_id_fkey', 'sales', 'delivery_points', ['delivery_point_id'], ['id'])
    op.create_foreign_key('sales_contract_id_fkey', 'sales', 'contracts', ['contract_id'], ['id'])

    # ---------- sale items: VAT kind + stored sums ----------
    op.add_column('sale_items', sa.Column('vat_kind', sa.String(length=4), server_default='12', nullable=False))
    op.add_column('sale_items', sa.Column('sum_ex', MONEY, server_default='0', nullable=False))
    op.add_column('sale_items', sa.Column('vat_sum', MONEY, server_default='0', nullable=False))
    op.add_column('sale_items', sa.Column('total', MONEY, server_default='0', nullable=False))
    op.create_index(op.f('ix_sale_items_product_id'), 'sale_items', ['product_id'], unique=False)
    items = bind.execute(
        sa.text("SELECT id, qty, price_ex_vat, entered_price, entered_mode, vat_rate FROM sale_items")
    ).all()
    for iid, qty, price_ex, entered, mode, rate in items:
        qty, price_ex, entered, rate = Decimal(qty), Decimal(price_ex), Decimal(entered), Decimal(rate)
        # rule of release 0001-0004: ex from the price without VAT, total from the typed price
        ex = _q2(qty * price_ex)
        total = _q2(qty * entered) if mode == 'with_vat' else _q2(qty * price_ex * (1 + rate / 100))
        kind = format(rate.normalize(), 'f')
        bind.execute(
            sa.text("UPDATE sale_items SET vat_kind = :k, sum_ex = :e, vat_sum = :v, total = :t WHERE id = :i"),
            {"k": kind, "e": ex, "v": total - ex, "t": total, "i": iid},
        )

    # ---------- counters, settings, history, periods ----------
    op.create_table(
        'counters',
        sa.Column('name', sa.String(length=30), nullable=False),
        sa.Column('value', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('name'),
    )
    last = bind.execute(sa.text("SELECT coalesce(max(number), 0) FROM sales")).scalar_one()
    bind.execute(sa.text("INSERT INTO counters (name, value) VALUES ('sale', :v), ('return', 0)"), {"v": last})

    op.create_table(
        'company_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=300), nullable=True),
        sa.Column('inn', sa.String(length=14), nullable=True),
        sa.Column('address', sa.String(length=300), nullable=True),
        sa.Column('bank_account', sa.String(length=20), nullable=True),
        sa.Column('mfo', sa.String(length=5), nullable=True),
        sa.Column('bank_name', sa.String(length=200), nullable=True),
        sa.Column('vat_reg_code', sa.String(length=20), nullable=True),
        sa.Column('director', sa.String(length=150), nullable=True),
        sa.Column('chief_accountant', sa.String(length=150), nullable=True),
        sa.Column('released_by', sa.String(length=150), nullable=True),
        sa.Column('courier_edit_minutes', sa.Integer(), server_default='30', nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )

    op.create_table(
        'sale_history',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('sale_id', sa.Integer(), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('actor', sa.String(length=100), nullable=False),
        sa.Column('action', sa.String(length=20), nullable=False),
        sa.Column('before', sa.JSON(), nullable=True),
        sa.Column('after', sa.JSON(), nullable=True),
        sa.Column('note', sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(['sale_id'], ['sales.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_sale_history_sale_id'), 'sale_history', ['sale_id'], unique=False)

    op.create_table(
        'closed_periods',
        sa.Column('month', sa.Date(), nullable=False),
        sa.Column('closed_by', sa.String(length=100), nullable=False),
        sa.Column('closed_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('month'),
    )

    op.create_table(
        'daily_prices',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('product_id', sa.Integer(), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('price', MONEY, nullable=False),
        sa.Column('set_by', sa.String(length=100), nullable=True),
        sa.ForeignKeyConstraint(['product_id'], ['products.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('product_id', 'day', name='uq_daily_prices_product_day'),
    )
    op.create_index(op.f('ix_daily_prices_product_id'), 'daily_prices', ['product_id'], unique=False)

    # ---------- money ----------
    op.create_table(
        'opening_balances',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('amount', MONEY, nullable=False),
        sa.Column('comment', sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('client_id'),
    )
    op.create_table(
        'payments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('amount', MONEY, nullable=False),
        sa.Column('method', sa.String(length=10), server_default='bank', nullable=False),
        sa.Column('doc_number', sa.String(length=50), nullable=True),
        sa.Column('contract_id', sa.Integer(), nullable=True),
        sa.Column('comment', sa.String(length=300), nullable=True),
        sa.Column('payer_inn', sa.String(length=14), nullable=True),
        sa.Column('manual', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('created_by', sa.String(length=100), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.ForeignKeyConstraint(['contract_id'], ['contracts.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_payments_client_id'), 'payments', ['client_id'], unique=False)
    op.create_index(op.f('ix_payments_date'), 'payments', ['date'], unique=False)
    op.create_table(
        'payment_allocations',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('payment_id', sa.Integer(), nullable=False),
        sa.Column('sale_id', sa.Integer(), nullable=True),
        sa.Column('amount', MONEY, nullable=False),
        sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['sale_id'], ['sales.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_payment_allocations_payment_id'), 'payment_allocations', ['payment_id'], unique=False)
    op.create_index(op.f('ix_payment_allocations_sale_id'), 'payment_allocations', ['sale_id'], unique=False)

    # ---------- returns, boxes ----------
    op.create_table(
        'returns',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('sale_id', sa.Integer(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('reason', sa.String(length=20), nullable=False),
        sa.Column('comment', sa.String(length=300), nullable=True),
        sa.Column('needs_corrective_esf', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('corrective_esf_status', sa.String(length=12), nullable=True),
        sa.Column('corrective_esf_number', sa.String(length=50), nullable=True),
        sa.Column('created_by', sa.String(length=100), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.ForeignKeyConstraint(['sale_id'], ['sales.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('number'),
    )
    op.create_index(op.f('ix_returns_client_id'), 'returns', ['client_id'], unique=False)
    op.create_index(op.f('ix_returns_date'), 'returns', ['date'], unique=False)
    op.create_index(op.f('ix_returns_sale_id'), 'returns', ['sale_id'], unique=False)
    op.create_table(
        'return_items',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('return_id', sa.Integer(), nullable=False),
        sa.Column('sale_item_id', sa.Integer(), nullable=False),
        sa.Column('qty', sa.Numeric(precision=18, scale=3), nullable=False),
        sa.Column('sum_ex', MONEY, nullable=False),
        sa.Column('vat_sum', MONEY, nullable=False),
        sa.Column('total', MONEY, nullable=False),
        sa.ForeignKeyConstraint(['return_id'], ['returns.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['sale_item_id'], ['sale_items.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_return_items_return_id'), 'return_items', ['return_id'], unique=False)
    op.create_index(op.f('ix_return_items_sale_item_id'), 'return_items', ['sale_item_id'], unique=False)
    op.create_table(
        'container_movements',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('sale_id', sa.Integer(), nullable=True),
        sa.Column('issued', sa.Integer(), server_default='0', nullable=False),
        sa.Column('returned', sa.Integer(), server_default='0', nullable=False),
        sa.Column('comment', sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id']),
        sa.ForeignKeyConstraint(['sale_id'], ['sales.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_container_movements_client_id'), 'container_movements', ['client_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_container_movements_client_id'), table_name='container_movements')
    op.drop_table('container_movements')
    op.drop_index(op.f('ix_return_items_sale_item_id'), table_name='return_items')
    op.drop_index(op.f('ix_return_items_return_id'), table_name='return_items')
    op.drop_table('return_items')
    op.drop_index(op.f('ix_returns_sale_id'), table_name='returns')
    op.drop_index(op.f('ix_returns_date'), table_name='returns')
    op.drop_index(op.f('ix_returns_client_id'), table_name='returns')
    op.drop_table('returns')
    op.drop_index(op.f('ix_payment_allocations_sale_id'), table_name='payment_allocations')
    op.drop_index(op.f('ix_payment_allocations_payment_id'), table_name='payment_allocations')
    op.drop_table('payment_allocations')
    op.drop_index(op.f('ix_payments_date'), table_name='payments')
    op.drop_index(op.f('ix_payments_client_id'), table_name='payments')
    op.drop_table('payments')
    op.drop_table('opening_balances')
    op.drop_index(op.f('ix_daily_prices_product_id'), table_name='daily_prices')
    op.drop_table('daily_prices')
    op.drop_table('closed_periods')
    op.drop_index(op.f('ix_sale_history_sale_id'), table_name='sale_history')
    op.drop_table('sale_history')
    op.drop_table('company_settings')
    op.drop_table('counters')

    op.drop_index(op.f('ix_sale_items_product_id'), table_name='sale_items')
    for col in ('total', 'vat_sum', 'sum_ex', 'vat_kind'):
        op.drop_column('sale_items', col)

    op.drop_constraint('sales_contract_id_fkey', 'sales', type_='foreignkey')
    op.drop_constraint('sales_delivery_point_id_fkey', 'sales', type_='foreignkey')
    op.drop_index(op.f('ix_sales_client_id'), table_name='sales')
    op.drop_constraint('sales_number_key', 'sales', type_='unique')
    for col in (
        'delete_reason', 'checked_at', 'checked_by', 'created_by', 'esf_date', 'esf_number', 'esf_status',
        'comment', 'released_by', 'chief_accountant', 'director', 'poa_pinfl', 'poa_person', 'poa_date',
        'poa_number', 'vat_scheme', 'contract_id', 'delivery_point_id', 'number',
    ):
        op.drop_column('sales', col)

    op.drop_index(op.f('ix_contracts_client_id'), table_name='contracts')
    op.drop_table('contracts')
    op.drop_index(op.f('ix_delivery_points_client_id'), table_name='delivery_points')
    op.drop_table('delivery_points')
    op.drop_index('uq_clients_inn', table_name='clients')
    op.create_index('ix_clients_inn', 'clients', ['inn'])
    for col in (
        'default_vat_scheme', 'phone', 'director', 'vat_reg_code', 'bank_name', 'mfo', 'bank_account',
        'address', 'legal_name',
    ):
        op.drop_column('clients', col)

    op.drop_constraint('products_unit_id_fkey', 'products', type_='foreignkey')
    for col in ('default_vat_kind', 'unit_id', 'sort'):
        op.drop_column('products', col)
    op.drop_table('units')
