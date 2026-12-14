"""Order requests only. No payments, inventory reservation or automatic discounts."""
import re
from decimal import Decimal
from html import escape

from sqlalchemy import select
from core.pin_auth import normalize_phone
from database.models import ArticleItem, Order

MODES = {"retail": "Розница", "wholesale": "Опт", "drop": "Дропшиппинг"}
FIELDS = {"retail": "price", "wholesale": "wholesale_price", "drop": "drop_price"}
STATUSES = {"new": "Заявка получена", "confirmed": "Подтверждена", "shipped": "Отправлена",
            "done": "Выполнена", "cancelled": "Отменена"}


def money(amount, currency):
    return f"{format(amount, 'f').replace('.', ',')} {currency}"


def quote(article, mode, quantity):
    if mode not in MODES or type(quantity) is not int or not 1 <= quantity <= 9999:
        raise ValueError("Проверьте формат и количество")
    currency = (article.currency or "₽").strip()
    raw = (getattr(article, FIELDS[mode]) or "").strip().removesuffix(currency).strip()
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)(?:[.,][0-9]{1,2})?", raw):
        return None, None
    price = Decimal("".join(raw.split()).replace(",", "."))
    if not 0 < price <= 1_000_000_000:
        return None, None
    return money(price, currency), money(price * quantity, currency)


def show_price(state, public_partners):
    if state["mode"] != "retail" and not public_partners:
        return "Условия и стоимость согласуем после заявки."
    if not state["unit"]:
        return "Стоимость уточним после заявки."
    return escape(f'{state["unit"]} × {state["quantity"]} шт. = {state["total"]} без доставки')


def sizes(article):
    return [k for k, count in (article.stock or {}).items() if str(count).isdigit() and int(count) > 0]


def details(state):
    lines = [state["title"], state["article_code"], MODES[state["mode"]],
             f'{state["quantity"]} шт. · {state["size"]} · {state["color"]}']
    for key in ("foot_size_cm", "height_weight", "name", "phone"):
        if state.get(key):
            lines.append(state[key])
    return escape("\n".join(lines))


def save_request(session, state, user):
    art = session.scalar(select(ArticleItem).where(
        ArticleItem.id == state["id"], ArticleItem.article_code == state["article_code"]
    ).with_for_update())
    if not art or not art.is_active or (art.stock and not sizes(art)):
        raise ValueError("Товар сейчас недоступен.")
    if state.get("stock_key") and state["stock_key"] not in sizes(art):
        raise ValueError("Выбранный размер закончился. Откройте товар заново.")
    mode, qty = state["mode"], state["quantity"]
    unit, total = quote(art, mode, qty)
    if (unit, total) != (state["unit"], state["total"]):
        raise ValueError("Цена изменилась. Откройте товар заново и проверьте условия.")
    normalize_phone(state["phone"])
    supplier = (f"Здравствуйте! Подскажите, есть ли в наличии {art.title.strip('* ')} "
                f"в количестве {qty} шт.?\nРазмер — {state['size']}\nЦвет — {state['color']}")
    if state.get("foot_size_cm"):
        supplier += "\nДлина стопы — " + state["foot_size_cm"]
    if state.get("height_weight"):
        supplier += "\nРост и вес — " + state["height_weight"]
    order = Order(id=state["request_id"], article_id=art.id, article_code=art.article_code,
                  purchase_mode=mode, quantity=qty, price_at_order=unit, order_total=total,
                  selected_size=state["size"], selected_color=state["color"],
                  customer_name=state["name"], customer_phone=state["phone"],
                  customer_telegram_id=str(user.id), customer_username=user.username,
                  foot_size_cm=state.get("foot_size_cm"), height_weight=state.get("height_weight"),
                  supplier_message=supplier, status="new")
    session.add(order)
    art.orders_count = ArticleItem.orders_count + 1
    session.commit()
    return state["request_id"][-6:].upper(), supplier
