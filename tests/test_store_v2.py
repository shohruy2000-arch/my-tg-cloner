"""Offline regression suite. Run python -m unittest discover -s tests -p test_store_v2.py."""
import unittest
from unittest.mock import AsyncMock, patch

from core.product_pricing import PriceSettings, base_price, prices
from core.store_cards import category, description, render
from core.store_stream import follow
from core.task_manager import BackgroundTaskManager

SOURCE = "Вязаный костюм с пайетками\nОпт — 3400\nШтучно — 3800Р\nРазмер единый 42–48"
SIGNATURE = "Velora — Стиль на каждый день"


def settings(**card):
    return PriceSettings(price_mode="three_tier", wholesale_markup=20, drop_markup=30,
                         retail_markup=99, card=card)


class Quotes(unittest.TestCase):
    def test_velora(self):
        self.assertEqual(prices(SOURCE, settings()), dict(wholesale=4080, drop=4940, retail=7562))

    def test_article(self):
        self.assertEqual(base_price("Цена 3800 ₽\nАртикул: 9876"), 3800)

    def test_old(self):
        self.assertEqual(base_price("Старая цена 4500 ₽\nНовая цена 2900 ₽"), 2900)

    def test_separate_costs(self):
        for source in (SOURCE + "\nДроп 3600 ₽", "Дроп 3600 ₽\n" + SOURCE):
            self.assertEqual(prices(source, settings()), dict(wholesale=4080, drop=4680, retail=7562))
        self.assertEqual(prices("Цена 3800 ₽", settings()), dict(wholesale=4560, drop=4940, retail=7562))
        self.assertEqual(prices(SOURCE + "\nОпт 3200", settings()), {})

    def test_delivery_not_merchandise(self):
        self.assertEqual(prices("Доставка до ТК 200 ₽", settings()), {})
        self.assertEqual(prices(SOURCE + "\nДоставка до транспортной компании: 200 ₽", settings()),
                         prices(SOURCE, settings()))

    def test_pack_total_is_not_a_unit_price(self):
        for s in ("Опт 17000 ₽ за пачку", "Цена 17000 за 5 шт.", "Цена упаковки 17000 ₽"):
            self.assertEqual(prices(s + "\nШтучно 3800 ₽", settings()), {})

    def test_supplier_separators(self):
        for s in ("Опт от 5 шт. 3400\nШтучно 3800 ₽", "Опт 3400 / Штучно 3800Р"):
            self.assertEqual(prices(s, settings()), prices(SOURCE, settings()))

    def test_non_prices(self):
        for s in ("Артикул: 9876\nРазмер 42–48", "Павильон 1200, 2026 г.", "+7 (901) 000-00-00",
                  "Доставка 900 ₽", "Скидка 800 ₽", "Цена отсутствует", "Цена от 1000 ₽"):
            with self.subTest(s=s):
                self.assertEqual(prices(s, settings()), {})

    def test_grouped(self):
        self.assertEqual(base_price("Цена 1 500 рублей\nМатериал 100% хлопок\nРазмер 44–52"), 1500)
        self.assertEqual(base_price("Цена 1\u202f500 ₽"), 1500)

    def test_ambiguous(self):
        for s in ("Цена 1000–2000 ₽", "Рубашка 1500 ₽\nБрюки 2300 ₽", "Цена 100 USD", "Цена 1000 €"):
            with self.subTest(s=s):
                self.assertIsNone(base_price(s))

    def test_tiers(self):
        cfg = settings(tiers=[dict(minimum=1000, percent=90), dict(minimum=3800, percent=60)])
        for n, result in [(900, 1791), (1000, 1900), (2000, 3800), (3800, 6080)]:
            self.assertEqual(prices(f"Цена {n}", cfg)["retail"], result)

    def test_reject_tiers(self):
        for limits in [(10, 10), (1000, 900), (-10, 0)]:
            with self.assertRaises(ValueError):
                settings(tiers=[dict(minimum=v, percent=50) for v in limits])

    def test_rounding(self):
        cfg = PriceSettings(single_markup=0, card={"round90": True})
        self.assertEqual(prices("Цена 1990", cfg), dict(retail=1990))
        self.assertEqual(prices("Цена 1991", cfg), dict(retail=2090))
        self.assertEqual(prices("Цена 150,50 руб", PriceSettings(single_markup=0)), dict(retail=151))

    def test_modes(self):
        cfg = PriceSettings(price_mode="opt_retail")
        self.assertEqual(prices(SOURCE, cfg), dict(retail=4940, wholesale=3740))
        self.assertEqual(base_price("Опт от 5 шт 2200"), 2200)


class Cards(unittest.TestCase):
    def test_hidden_price(self):
        cfg = settings(partners=False, hashtag=True, signature=SIGNATURE, bold=True)
        quote = prices(SOURCE, cfg)
        text = render(SOURCE + "\nЦена 9999 ₽\nДля заказа пишите в личные сообщения\n" + SIGNATURE,
                      SOURCE, cfg, quote)
        self.assertTrue(text.startswith("**Вязаный костюм с пайетками**"))
        self.assertTrue(text.endswith("#Костюмы\n\n" + SIGNATURE))
        self.assertEqual(text.count("Velora"), 1)
        self.assertEqual(text.count("₽"), 1)
        self.assertIn("7562", text)
        self.assertEqual(quote["wholesale"], 4080)
        for word in ["опт", "дроп", "личные", "9999", "3800", "3400"]:
            self.assertNotIn(word, text.lower())

    def test_compat(self):
        cfg = settings()
        result = render("Рубашка\nЦвет белый\nЦена 100 ₽", SOURCE, cfg, prices(SOURCE, cfg))
        self.assertIn("Рубашка", result)
        self.assertEqual(result.count("₽"), 3)
        self.assertNotIn("Velora", result)

    def test_length(self):
        cfg = settings(signature=SIGNATURE)
        result = render("Платье\n" + "🧡" * 1500 + " красивое", SOURCE, cfg, prices(SOURCE, cfg))
        self.assertLessEqual(len(result.encode("utf-16-le")) // 2, 820)
        self.assertIn("7562", result)
        self.assertTrue(result.endswith(SIGNATURE))

    def test_categories(self):
        self.assertEqual(category("Кардиган к джинсам"), "Кардиганы")
        self.assertEqual(category("Джинсовая юбка"), "Юбки")
        self.assertIsNone(category("Товар без названия"))

    def test_cleanup(self):
        self.assertEqual(description("Рубашка\nТкань: пайетки\n@donor\nЦена: 1000", settings().card), "Рубашка")


class Monitoring(unittest.IsolatedAsyncioTestCase):
    @patch("core.store_stream.asyncio.sleep", new_callable=AsyncMock)
    async def test_cursors(self, _sleep):
        manager = BackgroundTaskManager()
        async def fetch(channel, cursor):
            self.assertEqual(cursor, 3 if channel == "a" else 4)
            return [{"id": 5}, {"id": 4}, {"id": 3}]
        seen = []
        async for channel, post in follow(["a", "b"], [("a", {"id": 3}), ("b", {"id": 4})],
                                          fetch, manager, 60):
            seen.append((channel, post["id"]))
            if len(seen) == 3:
                manager.stop()
        self.assertEqual(seen, [("a", 4), ("a", 5), ("b", 5)])
