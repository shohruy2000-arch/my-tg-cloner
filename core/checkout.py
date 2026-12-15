"""Order requests only. No payments, inventory reservation or automatic discounts."""
import re
from decimal import Decimal
from html import escape

from sqlalchemy import select
from core.pin_auth import normalize_phone
from database.models import ArticleItem, Order, StoreCart

MODES = {"retail": "Розница", "wholesale": "Опт", "drop": "Дропшиппинг"}
FIELDS = {"retail": "price", "wholesale": "wholesale_price", "drop": "drop_price"}
STATUSES = {"new": "Заявка получена", "confirmed": "Подтверждена", "shipped": "Отправлена",
            "done": "Выполнена", "cancelled": "Отменена"}


PACK = re.compile(
    r"\b(?:в\s+)?(?:пачк[аеу]|упаковк[аеу]|упак|уп)\b[. :–—=\-]*(?:по\s+)?"
    r"([1-9][0-9]{0,3})\s*(?:шт(?:ук[аи]?)?|ед|пар[ыа]?)\b"
    r"|\b([1-9][0-9]{0,3})\s*(?:шт(?:ук[аи]?)?|ед|пар[ыа]?)\.?\s+в\s+(?:пачке|упаковке)\b",
    re.I,
)
PACK_LABEL = "Весь размерный ряд"


def pack_size(article):
    # A minimum order, a price, and the number of listed sizes are not pack sizes.
    text = (article.original_text or "").replace("*", "")
    values = {int(a or b) for a, b in PACK.findall(text)}
    return values.pop() if len(values) == 1 else None


def check_pack(article, line):
    n = pack_size(article)
    if not n or n != line.get("pack_size") or line["size"] != PACK_LABEL or line["quantity"] % n:
        raise ValueError(f"{article.article_code} · проверьте упаковку. Добавьте товар заново через /cart.")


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


DELIVERY = {"pickup": "Пункт выдачи", "courier": "Курьер", "later": "Согласовать позже"}
MAX_LINES = 10
LINE_KEYS = ("pack_size", "id", "article_code", "title", "mode", "quantity", "unit", "total", "currency",
             "stock_key", "size", "color", "foot_size_cm", "height_weight", "owner", "channel")


def read_cart(session, key):
    row = session.get(StoreCart, key)
    return row.items if row else []


def set_cart(session, key, items):
    row = session.get(StoreCart, key)
    if not items:
        if row:
            session.delete(row)
    elif row:
        row.items = items
    else:
        session.add(StoreCart(key=key, items=items))
    session.commit()


def line_from(state):
    return {k: state.get(k) for k in LINE_KEYS}


def check_group(items):
    if not items or len(items) > MAX_LINES:
        raise ValueError(f"В одной заявке от 1 до {MAX_LINES} позиций.")
    if len({(x["owner"], x["channel"], x["currency"], x["mode"]) for x in items}) > 1:
        raise ValueError("Разные магазины, валюты или форматы покупки оформляются отдельно.")


def cart_total(items):
    check_group(items)
    if any(not x["total"] for x in items):
        return None
    amount = sum(Decimal(x["total"].split()[0].replace(",", ".")) for x in items)
    return money(amount, items[0]["currency"])


def summary(items, public):
    reveal = public or items[0]["mode"] == "retail"
    rows = [f'<b>{MODES[items[0]["mode"]]}</b>']
    for i, line in enumerate(items, 1):
        label = f'{i}. {line["title"][:46]} · {line["article_code"]}'
        spec = f'{line["size"]} · {line["color"]} · {line["quantity"]} шт.'
        measure = line.get("height_weight") or line.get("foot_size_cm")
        if measure:
            spec += f" · {measure}"
        if reveal and line["total"]:
            spec += f' · {line["total"]}'
        rows.append(escape(label + "\n" + spec))
    total = cart_total(items)
    rows.append(f"<b>Итого без доставки · {escape(total)}</b>" if reveal and total
                else "Стоимость согласуем после заявки.")
    return "\n\n".join(rows)


def shipping(state):
    method = state["method"]
    if method not in DELIVERY:
        raise ValueError("Выберите способ доставки.")
    result = {"method": DELIVERY[method]}
    if method != "later":
        result.update(city=state["city"], address=state["address"])
    if state["mode"] == "drop":
        normalize_phone(state["recipient_phone"])
        result.update(recipient=state["recipient"], recipient_phone=state["recipient_phone"])
        if state.get("reference"):
            result["reference"] = state["reference"]
    return result


def details(state):
    data = shipping(state)
    rows = [f'Заказчик · {state["name"]} · {state["phone"]}']
    if "recipient" in data:
        rows.append(f'Получатель · {data["recipient"]} · {data["recipient_phone"]}')
    if data.get("reference"):
        rows.append("Заказ партнёра · " + data["reference"])
    rows.append(" · ".join(data[k] for k in ("method", "city", "address") if k in data))
    return escape("\n".join(rows))


def supplier_request(line):
    parts = [f'Здравствуйте! Есть ли в наличии {line["title"]} в количестве {line["quantity"]} шт.?',
             "Размер — " + line["size"], "Цвет — " + line["color"]]
    for key, label in [("foot_size_cm", "Стопа"), ("height_weight", "Рост и вес")]:
        if line.get(key):
            parts.append(f"{label} — {line[key]}")
    return "\n".join(parts)


def save_request(session, state, user):
    cart = session.get(StoreCart, state["cart_key"], with_for_update=True)
    if not cart or cart.items != state["items"]:
        raise ValueError("Корзина изменилась. Проверьте её ещё раз через /cart.")
    items = cart.items
    check_group(items)
    mode = items[0]["mode"]
    if mode != state["mode"]:
        raise ValueError("Проверьте формат покупки.")
    normalize_phone(state["phone"])
    shipment = shipping(state)
    ids = {line["id"] for line in items}
    articles = {a.id: a for a in session.scalars(select(ArticleItem).where(ArticleItem.id.in_(ids))
                                                 .order_by(ArticleItem.id).with_for_update())}
    for line in items:
        art = articles.get(line["id"])
        code = line["article_code"]
        if (not art or art.article_code != code or not art.is_active or (art.stock and not sizes(art))
                or art.supplier_owner != line["owner"] or art.target_channel != line["channel"]):
            raise ValueError(f"{code} сейчас недоступен. Измените /cart.")
        if mode == "wholesale":
            check_pack(art, line)
        if line.get("stock_key") and line["stock_key"] not in sizes(art):
            raise ValueError(f"{code} · размер закончился. Измените /cart.")
        if quote(art, mode, line["quantity"]) != (line["unit"], line["total"]):
            raise ValueError(f"{code} · цена изменилась. Добавьте товар заново через /cart.")
    first = items[0]
    single = len(items) == 1
    supplier = "\n\n".join(supplier_request(line) for line in items)
    snapshot = [{k: v for k, v in line.items() if k not in ("owner", "channel")} for line in items]
    for record, line in zip(snapshot, items):
        record["supplier_request"] = supplier_request(line)
        record["source"] = articles[line["id"]].source_channel
    order = Order(id=state["request_id"], article_id=first["id"], article_code=first["article_code"],
                  items=snapshot, shipment=shipment, purchase_mode=mode,
                  quantity=sum(line["quantity"] for line in items),
                  price_at_order=first["unit"] if single else None, order_total=cart_total(items),
                  selected_size=first["size"] if single else None,
                  selected_color=first["color"] if single else None,
                  customer_name=state["name"], customer_phone=state["phone"],
                  customer_telegram_id=str(user.id), customer_username=user.username,
                  foot_size_cm=first["foot_size_cm"] if single else None,
                  height_weight=first["height_weight"] if single else None,
                  supplier_message=supplier, status="new")
    session.add(order)
    for art in articles.values():
        art.orders_count = ArticleItem.orders_count + 1
    session.delete(cart)
    session.commit()
    return state["request_id"][-6:].upper(), supplier
