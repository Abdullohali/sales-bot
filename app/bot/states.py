from aiogram.fsm.state import State, StatesGroup


class SaleFlow(StatesGroup):
    choose_courier = State()  # admins record shipments on behalf of a courier
    choose_client = State()
    choose_point = State()
    choose_product = State()
    enter_qty = State()
    enter_price = State()
    draft = State()
    saving = State()  # guards against double "✅ Завершить"


class EditFlow(StatesGroup):
    """Courier fixes weight or price of own invoice within N minutes after saving."""

    enter_value = State()
