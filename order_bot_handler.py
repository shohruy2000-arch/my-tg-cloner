"""Telegram order requests. Run after the backend has upgraded the schema."""
import logging
import sys
import os
import socket
import requests as http_requests
from typing import Optional

import telebot
from telebot import types
from dotenv import load_dotenv

_lock_socket = None

def ensure_single_instance(port: int = 49152):
    """
    Гарантирует, что запущен только 1 экземпляр order_bot_handler.
    Предотвращает ошибку Telegram 409 Conflict при повторном запуске.
    """
    global _lock_socket
    try:
        _lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _lock_socket.bind(('127.0.0.1', port))
        _lock_socket.listen(1)
        return True
    except socket.error:
        logger.warning(f"[OrderBot] Другой экземпляр order_bot_handler уже работает (порт {port}). Завершаем дублирующий процесс.")
        sys.exit(0)

# ── БД через SQLAlchemy ───────────────────────────────────────
from sqlalchemy import select, create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from database.models import ArticleItem, Order, OrderBotConfig

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("order_bot")

# ── БД: PostgreSQL (prod) или SQLite (dev) — по DATABASE_URL из .env ──────
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()

if DATABASE_URL and not DATABASE_URL.startswith("sqlite"):
    # Сервер использует asyncpg; sync-боту нужен psycopg2
    _sync_url = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql+psycopg2://")
    engine = create_engine(_sync_url, pool_pre_ping=True, pool_size=5, max_overflow=10)
    logger.info("Order Bot: PostgreSQL")
else:
    sync_url = DATABASE_URL.replace("sqlite+aiosqlite:", "sqlite:") or "sqlite:///./editorial.db"
    engine = create_engine(
        sync_url,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    logger.info("Order Bot: SQLite (dev mode)")

    # WAL + busy_timeout: бот и сервер пишут в одну базу, без этого ловим "database is locked"
    from sqlalchemy import event as sa_event

    @sa_event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def get_session() -> Session:
    return Session(engine)


def get_bot_config() -> Optional[OrderBotConfig]:
    with get_session() as s:
        return s.execute(select(OrderBotConfig).limit(1)).scalar_one_or_none()


def normalize_article_code(raw: str) -> str:
    """Нормализует артикул: переводит в верхний регистр и заменяет похожие русские буквы."""
    if not raw:
        return ""
    s = raw.strip().upper()
    trans = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
    return s.translate(trans)


def get_article(code: str) -> Optional[ArticleItem]:
    norm = normalize_article_code(code)
    with get_session() as s:
        return s.execute(
            select(ArticleItem).where(ArticleItem.article_code == norm)
        ).scalar_one_or_none()


# ── Конфиг ───────────────────────────────────────────────────
cfg = get_bot_config()
if not cfg or not cfg.is_active:
    logger.info("Order bot is disabled or not configured")
    sys.exit(0)
if not cfg.bot_token:
    logger.error("❌ Токен бота не найден в базе данных!")
    logger.error("   Перейди в дашборд → 📦 Склад & Заказы → 🤖 Бот Заказов и введи токен.")
    sys.exit(1)

BOT_TOKEN = cfg.bot_token
MANAGER_CHAT_ID = cfg.manager_chat_id
ARTICLE_PREFIX = cfg.article_prefix or "ART"

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", num_threads=10)

# Private drafts. Rotate callback IDs on every prompt so old buttons cannot
# edit a different product or confirm a draft twice.
from html import escape
from secrets import token_hex
from threading import RLock, Thread
from uuid import uuid4
from time import monotonic
from functools import wraps
from core.checkout import (DELIVERY, MODES, STATUSES, PACK_LABEL, pack_size, check_pack, check_group, details, line_from,
                           quote, read_cart, save_request, set_cart, show_price, sizes, summary)
from core.pin_auth import normalize_phone
import re

PUBLIC_PARTNERS = os.getenv("ORDER_SHOW_PARTNER_PRICES", "false").lower() == "true"
user_state = {}
locks = [RLock() for _ in range(64)]


def expire_drafts():
    from time import sleep
    while True:
        sleep(60)
        for chat in list(user_state):
            with locks[chat % len(locks)]:
                if user_state.get(chat, {}).get("expires", float("inf")) < monotonic():
                    user_state.pop(chat, None)


def private(handler):
    @wraps(handler)
    def locked(event):
        msg = getattr(event, "message", None) or event
        if not getattr(msg, "chat", None) or msg.chat.type != "private" or msg.chat.id != event.from_user.id:
            return
        chat = msg.chat.id
        with locks[chat % len(locks)]:
            if user_state.get(chat, {}).get("expires", float("inf")) < monotonic():
                user_state.pop(chat, None)
            return handler(event, chat)
    return locked


def prompt(chat, state, step, text, buttons=()):
    token = token_hex(6)
    options = dict(buttons)
    if "items" in state and step != "cart":
        options["cart"] = "Вернуться в корзину"
    elif step not in ("mode", "cart"):
        options["restart"] = "↩️ Изменить заказ"
    options["cancel"] = "Закрыть" if step == "cart" else "Отменить оформление"
    kb = types.InlineKeyboardMarkup(row_width=3 if step == "size" else 1)
    kb.add(*(types.InlineKeyboardButton(label, callback_data=f"{token}:{action}")
             for action, label in options.items()))
    state.update(step=step, token=token, choices=list(options), expires=monotonic() + 1800)
    user_state[chat] = state
    # Split a long basket at line boundaries, keeping the controls on the last message.
    while len(text.encode("utf-16-le")) > 8000:
        split = text.rfind("\n", 1, 1900)
        if split < 1:
            break
        bot.send_message(chat, text[:split])
        text = text[split + 1:]
    bot.send_message(chat, text, reply_markup=kb)


def begin(chat, raw, photos=True):
    user_state.pop(chat, None)
    art = get_article(raw)
    if not art or not art.is_active or (art.stock and not sizes(art)):
        bot.send_message(chat, "Товар не найден или временно недоступен. Проверьте артикул.")
        return
    if photos:
        send_photos(chat, art)
    state = dict(id=art.id, request_id=str(uuid4()), article_code=art.article_code,
                 title=art.title.strip("* "), product_type=art.product_type, currency=art.currency or "₽",
                 owner=art.supplier_owner, channel=art.target_channel)
    with get_session() as session:
        items = read_cart(session, cart_key(chat))
    if items:
        mode = items[0]["mode"]
        return prompt(chat, state, "mode", f"<b>{escape(state['title'])}</b>\nВ корзине · {MODES[mode]}. "
                      "Для смены формата оформите или очистите текущую корзину.",
                      [(mode, "Добавить · " + MODES[mode]), ("cart", "Открыть корзину")])
    prompt(chat, state, "mode", f"<b>{escape(state['title'])}</b>\n{escape(art.article_code)}\n\n"
           "Как хотите купить?\n\nРозница — для себя.\nОпт — партия для магазина.\n"
           "Дропшиппинг — отправка вашему клиенту по согласованию.",
           MODES.items())


def send_photos(chat, art):
    # Only use the store album, without captions or links to the supplier.
    if art.target_channel and art.target_msg_id:
        channel = str(art.target_channel)
        channel = int(channel) if channel.lstrip("-").isdigit() else "@" + channel.lstrip("@")
        ids = sorted({int(x) for x in (art.media_urls or []) if str(x).isdigit()})
        try:
            if not ids:
                res = http_requests.get("http://127.0.0.1:8000/api/get_album_msg_ids",
                                        params=dict(channel=art.target_channel, msg_id=art.target_msg_id,
                                                    article_code=art.article_code), timeout=3)
                ids = res.json().get("msg_ids") or [art.target_msg_id]
            bot.copy_messages(chat, channel, ids[:10], remove_caption=True)
            return
        except Exception:
            logger.info("Store album unavailable")
    if art.source_msg_id:
        # Legacy items may have no store album ID. Get only image bytes, not the donor caption.
        try:
            from io import BytesIO
            from urllib.parse import quote as encode
            photo = http_requests.get("http://127.0.0.1:8000/api/articles/code/" +
                                      encode(art.article_code, safe="") + "/image", timeout=4)
            if photo.ok and photo.headers.get("content-type", "").startswith("image/"):
                bot.send_photo(chat, BytesIO(photo.content))
                return
        except Exception:
            logger.info("Article thumbnail unavailable")
    for url in art.media_urls or []:
        if str(url).startswith("https://"):
            try:
                bot.send_photo(chat, url)
            except Exception:
                logger.info("Article photo unavailable")
            break


@bot.message_handler(commands=["start", "cancel", "orders", "drop", "help", "cart"])
@private
def command(message, chat):
    cmd, *args = message.text.split()
    cmd = cmd.split("@")[0]
    if cmd == "/cart":
        return show_cart(chat)
    if cmd in ("/orders", "/drop"):
        query = select(Order).where(Order.customer_telegram_id == str(chat))
        if cmd == "/drop":
            query = query.where(Order.purchase_mode == "drop")
            if args:
                query = query.where(Order.shipment["reference"].as_string() == " ".join(args))
        lines = []
        with get_session() as session:
            for order in session.scalars(query.order_by(Order.created_at.desc()).limit(5)):
                label = order.article_code if not order.items or len(order.items) == 1 else f"{len(order.items)} поз."
                reference = (order.shipment or {}).get("reference")
                if reference:
                    label += " · " + reference
                lines.append(f"#{order.id[-6:].upper()} · {escape(label)} · {order.quantity or 1} шт.\n"
                             f"{STATUSES.get(order.status, 'Уточняется')}")
        if cmd == "/drop":
            lines.insert(0, "<b>Дропшиппинг</b>\nДля поиска укажите свой номер после /drop, например /drop REF-02.")
            if len(lines) == 1:
                lines.append("Дроп-заявок не найдено.")
        bot.send_message(chat, "\n\n".join(lines) or "У вас пока нет заявок.")
    elif cmd == "/cancel":
        user_state.pop(chat, None)
        bot.send_message(chat, "Оформление закрыто. Товары сохранены в /cart. Мои заявки — /orders.")
    elif cmd == "/start" and args:
        begin(chat, args[0])
    else:
        if cmd == "/start":
            user_state.pop(chat, None)
        bot.send_message(chat, f"Нажмите «Заказать» под товаром в канале или введите артикул, "
                         f"например {escape(ARTICLE_PREFIX)}-0001.\n/cart — корзина\n/orders — мои заявки\n/drop — мои дроп-заказы\n/cancel — закрыть черновик")


def select_size(chat, state, art):
    state["sizes"] = sizes(art)[:60]
    buttons = [(f"s{i}", "Единый размер" if key == "one_size" else key)
               for i, key in enumerate(state["sizes"])]
    if art.product_type in ("clothing", "shoes"):
        buttons.append(("measure", "Подбор по меркам"))
    prompt(chat, state, "size", f"<b>{MODES[state['mode']]}</b>\n{show_price(state, PUBLIC_PARTNERS)}\n\n"
           "Выберите размер или напишите его. Наличие проверим после заявки.", buttons)


def ask_color(chat, state):
    prompt(chat, state, "color", "Напишите цвет или выберите вариант ниже.", [("photo", "Как на фото")])


def cart_key(chat):
    return f"{cfg.id}:{chat}"


def show_cart(chat, note=""):
    with get_session() as session:
        items = read_cart(session, cart_key(chat))
    if not items:
        user_state.pop(chat, None)
        return bot.send_message(chat, "Корзина пуста. Выберите товар в канале или пришлите артикул.")
    buttons = [("checkout", "Оформить заявку"), ("add", "Добавить товар")]
    buttons += [(f"edit{i}", f"{i+1} · {x['article_code']} · изменить") for i, x in enumerate(items)]
    buttons.append(("clear", "Очистить корзину"))
    prompt(chat, {"items": items, "cart_key": cart_key(chat), "mode": items[0]["mode"]},
           "cart", escape(note) + "\n🛍 <b>Корзина</b>\n" + summary(items, PUBLIC_PARTNERS), buttons)


def put(chat, state):
    with get_session() as session:
        items = read_cart(session, cart_key(chat)) + [line_from(state)]
        try:
            check_group(items)
        except ValueError as exc:
            return show_cart(chat, str(exc))
        set_cart(session, cart_key(chat), items)
    show_cart(chat)


def delivery(chat, state):
    prompt(chat, state, "delivery", "Как передать заказ? Способ, стоимость и срок согласуем после заявки.",
           DELIVERY.items())


def confirm_details(chat, state):
    if state["mode"] == "drop":
        prompt(chat, state, "recipient", "Укажите имя получателя посылки. Передавайте данные клиента только с его разрешения.")
    else:
        delivery(chat, state)


def cart_action(chat, state, action):
    if action == "cart":
        return show_cart(chat)
    if action == "add":
        user_state.pop(chat, None)
        return bot.send_message(chat, "Откройте ещё один товар в канале или пришлите артикул. Вернуться — /cart.")
    if action == "checkout":
        state["request_id"] = str(uuid4())
        return prompt(chat, state, "name", "Как к вам обращаться?" if state["mode"] != "drop"
                      else "Укажите ваше имя как партнёра. Данные получателя спросим отдельно.")
    if action.startswith("edit"):
        state["index"] = int(action[4:])
        n = state["items"][state["index"]].get("pack_size")
        hint = f"Введите количество штук, кратное {n}." if n else "Введите новое количество или удалите позицию."
        return prompt(chat, state, "edit", hint,
                      [("remove", "Удалить позицию")])
    if action == "clear":
        return prompt(chat, state, "clear", "Удалить все товары из корзины?", [("erase", "Да, удалить всё")])
    if action in ("erase", "remove"):
        items = list(state["items"])
        if action == "remove":
            del items[state["index"]]
        else:
            items.clear()
        with get_session() as session:
            set_cart(session, state["cart_key"], items)
        return show_cart(chat)
    if action in DELIVERY:
        state["method"] = action
        if action == "later":
            return review(chat, state)
        return prompt(chat, state, "city", "Укажите город или населённый пункт.")
    if action == "no_ref":
        return delivery(chat, state)
    if action == "shipping":
        return delivery(chat, state)


def review(chat, state):
    prompt(chat, state, "review", "<b>Проверьте заявку</b>\n\n" + summary(state["items"], PUBLIC_PARTNERS) +
           "\n\n" + details(state) + "\n\nЗаявка без оплаты. Наличие и доставку уточним.",
           [("submit", "Отправить заявку"), ("shipping", "Изменить доставку"),
            ("contacts", "Ввести контакты заново")])


def submit(chat, state, user):
    try:
        with get_session() as session:
            number, supplier = save_request(session, state, user)
    except ValueError as exc:
        user_state.pop(chat, None)
        bot.send_message(chat, escape(str(exc)))
        return
    except Exception:
        logger.error("Could not save order")
        bot.send_message(chat, "Не удалось сохранить заявку. Повторите отправку или проверьте /orders.")
        return
    user_state.pop(chat, None)
    if MANAGER_CHAT_ID:
        handle = "@" + escape(user.username) if user.username else str(user.id)
        try:
            listing = summary(state["items"], True)
            if len(listing.encode("utf-16-le")) > 5000:
                listing = f'{MODES[state["mode"]]} · {len(state["items"])} поз. · Состав в разделе «Заказы»'
            bot.send_message(MANAGER_CHAT_ID, f"<b>Новая заявка #{number}</b>\n{listing}\n"
                             f"{details(state)}\nTelegram · {handle}")
            if len(state["items"]) == 1:
                bot.send_message(MANAGER_CHAT_ID, f"Запрос поставщику · #{number}\n<code>{escape(supplier)}</code>")
        except Exception:
            logger.warning("Notification failed for order %s", number)
    bot.send_message(chat, f"Заявка <b>#{number}</b> получена. Проверить статус — /orders.")


@bot.callback_query_handler(func=lambda call: True)
@private
def button(call, chat):
    state = user_state.get(chat)
    token, _, action = (call.data or "").partition(":")
    if not state or state["token"] != token or action not in state["choices"]:
        bot.answer_callback_query(call.id, "Кнопка устарела. Откройте последнюю заявку или товар.")
        return
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        logger.info("Callback acknowledgement expired")
    if action == "cancel":
        user_state.pop(chat, None)
        bot.send_message(chat, "Оформление закрыто. Вернуться к товарам — /cart.")
    elif action == "contacts":
        return cart_action(chat, {k: state[k] for k in ("cart_key", "items", "mode")}, "checkout")
    elif action == "cart" or ("items" in state and action != "submit"):
        return cart_action(chat, state, action)
    elif action == "restart":
        begin(chat, state["article_code"], False)
    elif action in MODES:
        art = get_article(state["article_code"])
        if not art or not art.is_active:
            return begin(chat, state["article_code"], False)
        if action == "wholesale":
            n = pack_size(art)
            if not n:
                return bot.send_message(chat, "Опт недоступен до уточнения количества штук в пачке.")
            unit, total = quote(art, action, n)
            state.update(mode=action, pack_size=n, unit=unit, total=total, quantity=n, size=PACK_LABEL)
            return prompt(chat, state, "qty",
                          f"Опт · весь размерный ряд · {n} шт. в пачке.\n{show_price(state, PUBLIC_PARTNERS)}\n"
                          f"Введите количество штук, кратное {n}.", [("one", f"1 пачка · {n} шт.")])
        unit, total = quote(art, action, 1)
        state.update(mode=action, unit=unit, total=total, quantity=1)
        prompt(chat, state, "qty", f"{MODES[action]}\n{show_price(state, PUBLIC_PARTNERS)}\n\n"
               "Сколько штук одного размера и цвета нужно? Напишите число или нажмите кнопку.",
               [("one", "1 шт.")])
    elif action == "one":
        advance(chat, state, str(state.get("pack_size", 1)))
    elif action == "measure":
        shoe = state["product_type"] == "shoes"
        prompt(chat, state, "measure", "Укажите длину стопы в см." if shoe else "Укажите рост и вес для подбора размера.",
               [("skip", "Уточнить позже")])
    elif action == "skip":
        state["size"] = "Уточнить"
        ask_color(chat, state)
    elif action == "submit":
        submit(chat, state, call.from_user)
    elif action == "photo":
        advance(chat, state, "Как на фото")
    elif action.startswith("s"):
        key = state["sizes"][int(action[1:])]
        state["stock_key"] = key
        advance(chat, state, "Единый размер" if key == "one_size" else key)


def advance(chat, state, text):
    step = state["step"]
    if not text or len(text) > (240 if step == "address" else 100) or "\n" in text:
        return bot.send_message(chat, "Введите короткий ответ одной строкой.")
    if step in ("qty", "edit"):
        if not re.fullmatch("[1-9][0-9]{0,3}", text):
            return bot.send_message(chat, "Укажите целое количество от 1 до 9999.")
        quantity = int(text)
        current = state["items"][state["index"]] if step == "edit" else state
        if current["mode"] == "wholesale":
            n = current.get("pack_size")
            if not n:
                return show_cart(chat, "Удалите старую позицию и добавьте товар заново.")
            if quantity % n:
                return bot.send_message(chat, f"Только целые пачки по {n} шт. Введите количество штук.")
        if step == "edit":
            items = list(state["items"])
            line = items[state["index"]].copy()
            art = get_article(line["article_code"])
            if not art or not art.is_active or art.id != line["id"]:
                return show_cart(chat, "Позиция недоступна. Удалите её из корзины.")
            if line["mode"] == "wholesale":
                try:
                    check_pack(art, line)
                except ValueError as exc:
                    return show_cart(chat, str(exc))
            unit, total = quote(art, line["mode"], quantity)
            line.update(quantity=quantity, unit=unit, total=total)
            items[state["index"]] = line
            with get_session() as session:
                set_cart(session, state["cart_key"], items)
            return show_cart(chat)
        art = get_article(state["article_code"])
        if not art or not art.is_active:
            return begin(chat, state["article_code"], False)
        unit, total = quote(art, state["mode"], quantity)
        state.update(unit=unit, total=total, quantity=quantity)
        if state["mode"] == "wholesale":
            if pack_size(art) != state["pack_size"]:
                return begin(chat, state["article_code"], False)
            return ask_color(chat, state)
        select_size(chat, state, art)
    elif step in ("measure", "size"):
        if len(text) > 50:
            return bot.send_message(chat, "Укажите размер короче, до 50 символов.")
        if step == "measure":
            state["foot_size_cm" if state["product_type"] == "shoes" else "height_weight"] = text
            state["size"] = "Подбор по меркам"
        else:
            state["size"] = text
            if text in state["sizes"]:
                state["stock_key"] = text
        ask_color(chat, state)
    elif step == "color":
        state["color"] = text
        put(chat, state)
    elif step == "name":
        if len(text) < 2:
            return bot.send_message(chat, "Напишите имя полностью.")
        state["name"] = text
        prompt(chat, state, "phone", "Укажите ваш номер телефона с кодом страны для связи по заявке.")
    elif step in ("phone", "recipient_phone"):
        try:
            digits = normalize_phone(text)
        except ValueError:
            return bot.send_message(chat, "Проверьте номер. Пример — +7 900 123-45-67.")
        state[step] = "+" + digits if text.startswith("+") else digits
        if step == "phone":
            confirm_details(chat, state)
        else:
            prompt(chat, state, "reference", "Ваш номер заказа для сверки (без данных клиента) или пропустите.",
                   [("no_ref", "Пропустить")])
    elif step == "recipient":
        if len(text) < 2:
            return bot.send_message(chat, "Укажите имя получателя.")
        state["recipient"] = text
        prompt(chat, state, "recipient_phone", "Номер телефона получателя с кодом страны для доставки.")
    elif step == "reference":
        state["reference"] = text
        delivery(chat, state)
    elif step == "city":
        if len(text) < 2:
            return bot.send_message(chat, "Укажите населённый пункт.")
        state["city"] = text
        prompt(chat, state, "address", "Служба доставки и адрес пункта выдачи." if state["method"] == "pickup"
               else "Укажите улицу, дом и квартиру или офис.")
    elif step == "address":
        if len(text) < 4:
            return bot.send_message(chat, "Уточните адрес.")
        state["address"] = text
        review(chat, state)
    elif step == "cart":
        begin(chat, text)
    else:
        bot.send_message(chat, "Выберите действие под последним сообщением.")


@bot.message_handler(content_types=["text", "contact"])
@private
def handle_text(message, chat):
    state = user_state.get(chat)
    if message.content_type == "contact":
        if not state or state["step"] != "phone" or message.contact.user_id != chat:
            return bot.send_message(chat, "Укажите свой телефон на шаге ввода номера.")
        return advance(chat, state, message.contact.phone_number)
    text = message.text.strip()
    if not state:
        return begin(chat, text)
    advance(chat, state, text)


# ── Запуск ────────────────────────────────────────────────────
if __name__ == "__main__":
    ensure_single_instance()
    Thread(target=expire_drafts, daemon=True).start()
    logger.info("=" * 50)
    logger.info("🤖 Order Bot запущен!")
    logger.info(f"   Prefix: {ARTICLE_PREFIX}")
    logger.info(f"   Manager: {MANAGER_CHAT_ID or 'не задан'}")
    logger.info("=" * 50)
    try:
        bot.infinity_polling(logger_level=logging.WARNING, timeout=30, long_polling_timeout=20)
    except Exception as e:
        logger.error(f"[OrderBot] Polling terminated: {e}")

