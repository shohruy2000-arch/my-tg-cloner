"""No provider credentials, messages, or billable image calls."""
import ast
import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from core import ai_rewriter as ai
from core.product_pricing import PriceSettings, prices
from core.store_rewrite import prepare_card, UnsafeCard

RAW = """Вязаный костюм с пайетками
Опт — 3400
Штучно — 3800Р
Размер единый: 42–48
Ткань: Пайетки
Производство: фабричный Китай
📍 Где найти: ТЦ «Садовод», Корпус Б.2а-54
Для заказа писать только сюда:
TELEGRAM WHATSAPP
t.me/supplier
@donor
+7 900 123 45 67"""
REQ = PriceSettings(price_mode="three_tier", wholesale_markup=20, drop_markup=30,
                    retail_markup=99, card={"signature":"Velora — Стиль на каждый день", "bold":True})
AMOUNTS = prices(RAW, REQ)


class Cards(unittest.IsolatedAsyncioTestCase):
    async def test_title_only(self):
        edit = AsyncMock(return_value={"rewritten_text":"✨ Эффектный вязаный костюм с пайетками"})
        text = await prepare_card(RAW, REQ, AMOUNTS, edit)
        self.assertEqual(edit.await_args.args[0], RAW.splitlines()[0])
        for expected in ("Эффектный", "Размер единый: 42–48", "фабричный Китай",
                         "4080 ₽", "4940 ₽", "7562 ₽", REQ.card.signature):
            self.assertIn(expected, text)
        for forbidden in ("3400", "3800", "Садовод", "TELEGRAM", "@", "t.me", "900"):
            self.assertNotIn(forbidden, text)

    async def test_corrupt(self):
        safe = await prepare_card(RAW, REQ, AMOUNTS)
        for reply in ("", None, "Вязаный костюм с пайетками 44-52", "Цена 1 ₽",
                      "Платье", "Ошибка", "Вязаный костюм с пайетками @seller",
                      "Вязаный костюм с пайетками из шерсти", "Размер XL", "напишите нам"):
            edit = AsyncMock(return_value={"rewritten_text":reply})
            self.assertEqual(await prepare_card(RAW, REQ, AMOUNTS, edit), safe)
        for err in (TimeoutError(), ai.AIQuotaError(), ConnectionError()):
            self.assertEqual(await prepare_card(RAW, REQ, AMOUNTS, AsyncMock(side_effect=err)), safe)

    async def test_skips_before_ai(self):
        edit = AsyncMock()
        for raw in ("@seller\nЦена 1000", "Размер 42–48\nЦена 1000", "Костюм\n" + "цвет "*200,
                    "Костюм\nРазмер 42 @donor", "x"*130):
            with self.assertRaises(UnsafeCard):
                await prepare_card(raw, REQ, AMOUNTS, edit)
        edit.assert_not_called()

    async def test_sizes(self):
        for sizes in ("42 44 46 48 50", "42-44-46-48-50"):
            card = await prepare_card("Костюм\nРазмеры " + sizes, REQ, AMOUNTS)
            self.assertIn("42, 44, 46, 48, 50", card)

    async def test_photo_path(self):
        tree = ast.parse((Path(__file__).resolve().parents[1]/"server.py").read_text(encoding="utf8"))
        funcs = [f for f in tree.body if getattr(f,"name","") == "prepare_product_parser_post"]
        env = dict(prepare_card=prepare_card, UnsafeCard=UnsafeCard,
                   store_editor=lambda *_: AsyncMock(side_effect=TimeoutError()))
        exec(compile(ast.Module(body=funcs,type_ignores=[]),"server.py","exec"),env)
        req = NS(**vars(REQ), module="store", prompt="оформи", create_articles=False)
        with patch.dict(sys.modules,{"database.session":NS(async_session=None)}):
            card, article = await env["prepare_product_parser_post"](req, {"text":RAW}, "feed", None)
            self.assertIsNone(article)
            self.assertEqual(card, await prepare_card(RAW, REQ, AMOUNTS))


@patch.dict(os.environ, {}, clear=True)
class Queue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ai._cooldowns.clear()
        self.addCleanup(ai._cooldowns.clear)

    async def test_quota_per_key(self):
        with patch.object(ai,"_call_gemini_native",side_effect=[Exception("429"),("ok",1)]) as call:
            for _ in range(2):
                with self.assertRaises(ai.AIQuotaError):
                    await ai.call_gemini_with_retry("a","b",api_key="key-a")
            self.assertEqual(await ai.call_gemini_with_retry("a","b",api_key="key-b"), ("ok",1))
            self.assertEqual(call.await_count,2)

    async def test_empty_and_outage(self):
        with patch.object(ai,"_call_gemini_native",side_effect=[(" ",0),TimeoutError(),("ok",1)]) as call, \
                patch.object(ai.asyncio,"sleep") as wait:
            self.assertEqual(await ai.call_gemini_with_retry("a","b",api_key="fake"), ("ok",1))
            self.assertEqual([c.kwargs["attempt"] for c in call.await_args_list],[1,2,3])
            self.assertEqual(wait.await_count,2)

    async def test_bound(self):
        with patch.object(ai,"_call_openai_compatible_api",return_value=("",0)) as call, patch.object(ai.asyncio,"sleep"):
            with self.assertRaises(ai.AIRewriteError):
                await ai.call_gemini_with_retry("a","b",api_key="sk-fake")
            self.assertEqual(call.await_count,3)

    async def test_cancel(self):
        with patch.object(ai,"_call_gemini_native",side_effect=TimeoutError()) as call, \
                patch.object(ai.asyncio,"sleep",side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                await ai.call_gemini_with_retry("a","b",api_key="fake")
            self.assertEqual(call.await_count,1)
