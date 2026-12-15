"""Offline flow using real ORM rows and mocked Telegram. No credentials or external I/O."""
import io
import runpy
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, MagicMock

from PIL import Image, ImageDraw
from sqlalchemy import create_engine, select, text, inspect
from sqlalchemy.orm import Session

from database.models import Base, ArticleItem, Order, OrderBotConfig, StoreCart
from database.migrations import upgrade_auth_orders
from core.checkout import quote, pack_size
from core.supplier_matches import image_keys, compare


def item(code="ART-0323", source="alpha", price=3800):
    return ArticleItem(article_code=code, title="Вязаный костюм с пайетками",
                       original_text=f"Опт — 3400\nШтучно — {price} ₽",
                       price="5700 ₽", wholesale_price="4180 ₽", drop_price="4940 ₽",
                       source_channel=source, source_msg_id=1, target_channel="shop",
                       stock={"M": 1, "L": 0}, is_active=True, product_type="clothing", currency="₽")


class Bot(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as s:
            product = item()
            product.source_msg_id = None
            s.add_all([product, OrderBotConfig(is_active=True, bot_token="mock", manager_chat_id="88")])
            s.commit()
        self.api = MagicMock()
        self.api.message_handler.return_value = self.api.callback_query_handler.return_value = lambda f: f
        with patch("sqlalchemy.create_engine", return_value=self.engine), patch("dotenv.load_dotenv"), \
                patch.dict("os.environ", {"DATABASE_URL": "", "ORDER_SHOW_PARTNER_PRICES": "false"}), \
                patch("telebot.TeleBot", return_value=self.api):
            self.bot = runpy.run_path("order_bot_handler.py")
        self.msg = NS(chat=NS(id=18, type="private"), from_user=NS(id=18, username="shopper"), content_type="text")
        self.start()

    def start(self):
        self.msg.text = "/start ART-0323"
        self.bot["command"](self.msg)

    def send(self, value):
        self.msg.text = value
        self.bot["handle_text"](self.msg)

    def click(self, action, token=None):
        token = token or self.state()["token"]
        self.bot["button"](NS(id="test", message=self.msg, from_user=self.msg.from_user,
                              data=token + ":" + action))
        return token

    def state(self):
        return self.bot["user_state"][18]

    def first(self, mode):
        self.click(mode)
        self.send("3")
        self.click("s0")
        self.send("Бордовый")
        self.assertEqual(self.state()["step"], "cart")

    def checkout(self, mode, method="later"):
        self.click("checkout")
        self.send("Анна <А>")
        self.send("+7 900 000 00 00")
        if mode == "drop":
            self.send("Мария")
            self.send("+7 900 000 00 22")
            self.send("REF-02")
        self.click(method)
        if method != "later":
            self.send("Москва")
            self.send("Примерная улица 15")
        self.assertEqual(self.state()["step"], "review")
        self.assertIn("&lt;А&gt;", self.api.send_message.call_args.args[1])
        self.assertFalse(self.orders())

    def draft(self, mode):
        self.first(mode)
        self.checkout(mode)

    def orders(self):
        with Session(self.engine) as s:
            return s.scalars(select(Order)).all()

    def test_retail(self):
        self.draft("retail")
        self.assertIn("17100 ₽", self.api.send_message.call_args.args[1])
        token = self.click("submit")
        self.click("submit", token)
        order, = self.orders()
        self.assertEqual((order.quantity, order.purchase_mode, order.selected_color), (3, "retail", "Бордовый"))
        self.assertEqual(order.order_total, "17100 ₽")
        self.assertNotIn(order.customer_phone, order.supplier_message)

    def test_wholesale(self):
        self.set_pack("В пачке 5 шт.")
        self.click("wholesale")
        self.send("3")
        self.assertEqual(self.state()["step"], "qty")
        self.click("one")
        self.assertEqual(self.state()["step"], "color")
        self.send("Белый")
        self.click("edit0")
        self.send("6")
        self.assertEqual(self.state()["step"], "edit")
        self.send("10")
        self.checkout("wholesale")
        self.assertNotIn("4180", self.api.send_message.call_args.args[1])
        self.click("submit")
        order, = self.orders()
        self.assertEqual((order.price_at_order, order.order_total), ("4180 ₽", "41800 ₽"))
        self.assertIn("41800 ₽", self.api.send_message.call_args_list[-3].args[1])

        self.assertEqual(order.selected_size, "Весь размерный ряд")
        self.assertEqual(order.quantity, 10)

    def set_pack(self, desc):
        with Session(self.engine) as s:
            s.scalar(select(ArticleItem)).original_text = desc
            s.commit()

    def test_unknown_pack(self):
        self.click("wholesale")
        self.assertEqual(self.state()["step"], "mode")
        self.click("retail")
        self.assertEqual(self.state()["step"], "qty")
        for source, expected in [("Опт от 5 шт.", None), ("Пачка 5 шт, упаковка 6 шт", None),
                                 ("5 штук в упаковке", 5), ("Упаковка: 4 шт.", 4),
                                 ("Пачка 42–48", None), ("В пачке 0 шт.", None)]:
            self.assertEqual(pack_size(NS(original_text=source)), expected)

    def test_pack_changed_before_submission(self):
        self.set_pack("Пачка 5 шт.")
        self.click("wholesale")
        self.click("one")
        self.send("Белый")
        self.checkout("wholesale")
        self.set_pack("Пачка 3 шт.")
        self.click("submit")
        self.assertFalse(self.orders())
        self.cart()
        self.assertEqual(self.state()["items"][0]["quantity"], 5)

    def test_drop(self):
        self.draft("drop")
        self.click("submit")
        order, = self.orders()
        self.assertEqual((order.purchase_mode, order.order_total), ("drop", "14820 ₽"))

    def test_changed_price(self):
        self.draft("drop")
        with Session(self.engine) as s:
            s.scalar(select(ArticleItem)).drop_price = "5000 ₽"
            s.commit()
        self.click("submit")
        self.assertFalse(self.orders())

    def test_unavailable_size(self):
        self.draft("retail")
        with Session(self.engine) as s:
            s.scalar(select(ArticleItem)).stock = {"M": 0, "XL": 1}
            s.commit()
        self.click("submit")
        self.assertFalse(self.orders())

    def test_public_estimate(self):
        with patch.dict(self.bot["advance"].__globals__, {"PUBLIC_PARTNERS": True}):
            self.draft("drop")
            self.assertIn("14820 ₽", self.api.send_message.call_args.args[1])

    def test_controls(self):
        old = self.click("retail")
        self.click("drop", old)
        self.send("0")
        self.assertEqual(self.state()["step"], "qty")
        self.click("one")
        self.assertEqual(self.state()["sizes"], ["M"])
        self.click("measure")
        self.send("165/58")
        self.click("photo")
        self.click("checkout")
        self.send("Анна")
        self.send("000")
        self.assertEqual(self.state()["step"], "phone")
        self.click("cart")
        self.assertNotIn("phone", self.state())
        self.click("cancel")
        self.assertFalse(self.orders())

    def test_only_own_orders(self):
        self.draft("retail")
        self.click("submit")
        self.msg.text = "/orders"
        self.msg.chat.id = self.msg.from_user.id = 19
        self.bot["command"](self.msg)
        self.assertNotIn("ART-0323", self.api.send_message.call_args.args[1])

    def cart(self):
        self.msg.text = "/cart"
        self.bot["command"](self.msg)

    def add_second(self, mode, currency="₽"):
        with Session(self.engine) as s:
            second = item("ART-5", "beta")
            second.source_msg_id = None
            second.currency = currency
            s.add(second)
            s.commit()
        self.msg.text = "/start ART-5"
        self.bot["command"](self.msg)
        self.assertNotIn("wholesale", self.state()["choices"])
        self.click(mode)
        self.click("one")
        self.click("s0")
        self.send("Белый")

    def test_multiple_and_recipient(self):
        self.first("drop")
        self.add_second("drop")
        self.assertEqual(len(self.state()["items"]), 2)
        self.checkout("drop", "courier")
        self.assertNotIn("19760", self.api.send_message.call_args.args[1])
        self.click("submit")
        order, = self.orders()
        self.assertEqual((order.order_total, order.quantity), ("19760 ₽", 4))
        self.assertEqual(order.shipment["recipient"], "Мария")
        self.assertNotEqual(order.shipment["recipient_phone"], order.customer_phone)
        self.assertEqual(order.shipment["reference"], "REF-02")
        self.assertEqual(order.shipment["city"], "Москва")
        self.assertEqual(len(order.items), 2)
        self.assertEqual(order.items[1]["source"], "beta")
        self.assertNotIn("Мария", order.items[1]["supplier_request"])
        self.msg.text = "/drop REF-02"
        self.bot["command"](self.msg)
        self.assertIn(order.id[-6:].upper(), self.api.send_message.call_args.args[1])
        self.msg.chat.id = self.msg.from_user.id = 22
        self.bot["command"](self.msg)
        self.assertNotIn(order.id[-6:].upper(), self.api.send_message.call_args.args[1])
        for word in ("REF-02", "Примерная", "Мария", "Анна", "7900"):
            self.assertNotIn(word, order.supplier_message)
        with Session(self.engine) as s:
            self.assertFalse(s.scalar(select(StoreCart)))
            self.assertEqual(list(s.scalars(select(ArticleItem.orders_count))), [1, 1])

    def test_cart_restore_edit_remove(self):
        self.first("retail")
        self.add_second("retail")
        self.bot["user_state"].clear()
        self.cart()
        self.assertEqual(len(self.state()["items"]), 2)
        self.click("edit0")
        self.send("2")
        self.click("edit1")
        self.click("remove")
        self.checkout("retail", "pickup")
        self.click("submit")
        order, = self.orders()
        self.assertEqual(order.order_total, "11400 ₽")
        self.assertEqual(order.shipment["method"], "Пункт выдачи")
        self.assertNotIn("recipient", order.shipment)

    def test_cart_conflict_is_atomic(self):
        self.first("retail")
        self.add_second("retail")
        self.checkout("retail")
        with Session(self.engine) as s:
            s.scalar(select(ArticleItem).where(ArticleItem.article_code == "ART-5")).price = "1 ₽"
            s.commit()
        self.click("submit")
        self.assertFalse(self.orders())
        self.cart()
        self.assertEqual(len(self.state()["items"]), 2)
        with Session(self.engine) as s:
            self.assertEqual(list(s.scalars(select(ArticleItem.orders_count))), [0, 0])

    def test_separate_carts(self):
        self.first("retail")
        self.msg.chat.id = self.msg.from_user.id = 22
        self.cart()
        self.assertIn("пуста", self.api.send_message.call_args.args[1])
        self.msg.chat.id = self.msg.from_user.id = 18
        self.cart()
        self.click("clear")
        self.click("erase")
        self.assertFalse(self.bot["user_state"])

    def test_mixed_currency(self):
        self.first("retail")
        self.add_second("retail", "$")
        self.assertEqual(len(self.state()["items"]), 1)

    def test_delivery_change(self):
        self.first("drop")
        self.checkout("drop", "pickup")
        self.click("shipping")
        self.click("later")
        self.click("submit")
        order, = self.orders()
        self.assertNotIn("city", order.shipment)
        self.assertEqual(order.shipment["method"], "Согласовать позже")

    def test_missing_partner_price(self):
        art = item()
        art.wholesale_price = None
        self.assertEqual(quote(art, "wholesale", 3), (None, None))


class Compare(unittest.TestCase):
    def test_rates(self):
        a, b = item(), item("ART-7", "bravo", 3600)
        pair, = compare([a, b])
        self.assertEqual(pair["delta"], 200)
        self.assertEqual(pair["offers"][0]["code"], "ART-7")
        self.assertEqual(pair["offers"][0]["rates"], {"retail": 3600, "opt": 3400})
        a.original_text = "Опт 3400"
        b.original_text = "Цена 3500"
        self.assertFalse(compare([a, b]))

    def test_ignore_unrelated(self):
        a, b = item(), item("ART-2")
        self.assertFalse(compare([a, b]))
        b.source_channel = "other"
        b.title = "Шёлковое платье"
        self.assertFalse(compare([a, b]))

    def test_photos(self):
        buf = io.BytesIO()
        img = Image.new("RGB", (100, 100), "white")
        ImageDraw.Draw(img).ellipse((20, 10, 70, 90), fill="red")
        img.save(buf, "JPEG")
        a, b = item(), item("ART-5", "beta")
        a.supplier_hashes = b.supplier_hashes = image_keys([b"not an image", buf.getvalue()])
        b.title = "Костюм двойка"
        self.assertEqual(compare([a, b])[0]["reason"], "Похожие фотографии")

    def test_upgrade(self):
        with create_engine("sqlite://").begin() as c:
            for table in ["orders", "article_items", "users"]:
                c.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
            c.execute(text("INSERT INTO orders (id) VALUES (10)"))
            upgrade_auth_orders(c)
            upgrade_auth_orders(c)
            self.assertEqual(c.execute(text("SELECT quantity, purchase_mode FROM orders")).one(), (1, None))
            self.assertIn("supplier_hashes", {x["name"] for x in inspect(c).get_columns("article_items")})
