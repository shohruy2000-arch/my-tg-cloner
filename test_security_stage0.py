r"""Offline regressions for security stage 0. Temporary DB; never starts Telegram or app lifespan.

Run: .venv\Scripts\python.exe -m unittest test_security_stage0 -v
"""
import asyncio
import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_temporary = tempfile.TemporaryDirectory(prefix="clonner-stage0-")
_database = Path(_temporary.name) / "stage0.db"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + _database.as_posix()
os.environ["EDITORIAL_DB_URL"] = os.environ["DATABASE_URL"]
os.environ["JWT_SECRET_KEY"] = "offline-regression-key-not-for-production"
os.environ["TRUST_PROXY_HEADERS"] = "false"

import httpx
from PIL import Image
from sqlalchemy import delete
from database.models import User, ArticleItem
from database.session import engine, init_db, async_session
from core.auth import create_access_token
import server
import telegram_service.client as tg_client_module
logging.getLogger("httpx").setLevel(logging.WARNING)


def _make_image(path: str) -> str:
    Image.new("RGB", (400, 400), (120, 30, 200)).save(path, "JPEG", quality=95)
    return path


class SecurityStage0Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        await init_db()
        server._RATE_BUCKETS.clear()
        async with async_session() as db:
            for model in (ArticleItem, User):
                await db.execute(delete(model))
            db.add(User(id="owner-a", phone_number="+79990000101", is_active=True))
            db.add(User(id="owner-b", phone_number="+79990000102", is_active=True))
            db.add(User(id="admin-c", phone_number="+79990000103", is_active=True, is_admin=True))
            await db.commit()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test")
        self._dirs = [server._user_media_dir(u) for u in ("owner-a", "owner-b", "admin-c")]

    async def asyncTearDown(self):
        await self.client.aclose()
        await engine.dispose()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    def as_user(self, user_id: str, phone: str = "+79990000101"):
        self.client.headers["Authorization"] = "Bearer " + create_access_token(user_id, phone)

    async def test_watermark_preview_requires_auth(self):
        response = await self.client.post("/api/watermark/preview", json={})
        self.assertEqual(response.status_code, 401)
        response = await self.client.post("/api/vton/preview", json={})
        self.assertEqual(response.status_code, 401)

    async def test_preview_ignores_arbitrary_server_path(self):
        outside = _make_image(os.path.join(_temporary.name, "secret.jpg"))
        self.as_user("owner-a")
        with patch("core.watermark_cleaner.watermark_cleaner.clean_image") as clean:
            response = await self.client.post("/api/watermark/preview", json={"garment_path": outside})
        self.assertEqual(response.status_code, 404, response.text)
        clean.assert_not_called()

    async def test_preview_result_visible_only_to_owner(self):
        _make_image(server._user_latest_garment_path("owner-a"))
        produced = _make_image(os.path.join(_temporary.name, "cleaned.jpg"))
        self.as_user("owner-a")
        with patch("core.watermark_cleaner.watermark_cleaner.clean_image", return_value=produced):
            response = await self.client.post("/api/watermark/preview", json={})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn(os.sep, body["result_path"])  # no absolute server path leaked
        url = body["preview_url"]
        self.assertEqual((await self.client.get(url)).status_code, 200)
        self.assertEqual((await self.client.get(body["garment_url"])).status_code, 200)
        self.as_user("owner-b", "+79990000102")
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.assertEqual((await self.client.get("/api/watermark/source")).status_code, 404)
        self.client.headers.pop("Authorization")
        self.assertEqual((await self.client.get(url)).status_code, 401)
        self.assertEqual((await self.client.get("/api/watermark/result/../../.env")).status_code, 404)

    async def test_temp_media_is_not_served(self):
        os.makedirs("temp_media", exist_ok=True)
        probe = os.path.join("temp_media", "stage0_probe.log")
        Path(probe).write_text("private", encoding="utf-8")
        try:
            self.assertEqual((await self.client.get("/temp_media/stage0_probe.log")).status_code, 404)
        finally:
            os.remove(probe)

    async def test_article_image_requires_auth(self):
        self.assertEqual((await self.client.get("/api/articles/any-id/image")).status_code, 401)
        self.assertEqual((await self.client.get("/api/articles/code/ART-0001/image")).status_code, 401)

    async def test_media_routes_never_use_system_account(self):
        system = MagicMock()
        system.get_messages = AsyncMock(side_effect=AssertionError("system account used"))
        self.as_user("owner-a")
        with patch.object(server.tg_manager, "client", system):
            response = await self.client.get("/api/fetch_article_media", params={"channel": "@any", "msg_id": 5})
            self.assertEqual(response.status_code, 401, response.text)
            response = await self.client.get("/api/get_album_msg_ids", params={"channel": "@any", "msg_id": 5})
            self.assertEqual(response.json()["msg_ids"], [5])
            with self.assertRaises(ValueError):
                user = MagicMock(id="owner-a", tg_session_string=None, tg_api_id=None, tg_api_hash_encrypted=None)
                await tg_client_module.UserClientManager().get_client(user)
        system.get_messages.assert_not_called()

    async def test_sign_in_does_not_become_shared_account(self):
        manager = tg_client_module.TelegramManager()
        fake = MagicMock()
        fake.sign_in = AsyncMock()
        fake.get_me = AsyncMock(return_value=MagicMock(id=1, first_name="A", last_name="", username="a", phone="1"))
        fake.session.save.return_value = "session-string"
        fake.disconnect = AsyncMock()
        manager._pending["+79990000101"] = {"client": fake, "api_id": 1, "api_hash": "h", "phone_code_hash": "x"}
        with patch.object(manager, "_save_session") as save:
            result = await manager.sign_in("+79990000101", "12345")
        self.assertIsNone(manager.client)
        save.assert_not_called()
        fake.disconnect.assert_awaited()
        self.assertEqual(result["me"]["session_string"], "session-string")
        self.assertEqual(result["me"]["api_id"], 1)

    async def test_env_ai_key_has_daily_quota(self):
        self.as_user("owner-a")
        payload = {"text": "Товар", "prompt": "Перепиши"}
        with patch.object(server, "PLATFORM_AI_DAILY_LIMIT", 2), \
             patch.object(server, "get_default_ai_key", return_value="offline-key"), \
             patch.object(server, "call_gemini_with_retry", AsyncMock(return_value=("ok", 1))) as ai:
            codes = [(await self.client.post("/api/ai/rewrite", json=payload)).status_code for _ in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            self.assertEqual(ai.await_count, 2)
            self.as_user("admin-c", "+79990000103")
            self.assertEqual((await self.client.post("/api/ai/rewrite", json=payload)).status_code, 200)
            too_long = {"text": "x" * 20001, "prompt": "p"}
            self.assertEqual((await self.client.post("/api/ai/rewrite", json=too_long)).status_code, 422)

    async def test_platform_tooken_key_only_for_admin(self):
        import io
        from core import product_parser, product_images
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 200, 10)).save(buf, "PNG")
        png = buf.getvalue()
        not_ready = AsyncMock(return_value=(False, "", 0, "tooken"))
        with patch.dict(os.environ, {"TOOKEN_API_KEY": "offline-platform-key"}), \
             patch.object(product_images, "resolve_configuration", not_ready), \
             patch.object(product_images, "edit_product", AsyncMock(return_value=png)) as edit, \
             patch.object(product_parser, "update", AsyncMock()), \
             patch.object(product_images, "ROOT", Path(_temporary.name) / "img"):
            with self.assertRaises(ValueError):
                await product_parser.generate_album("job", "owner-a", [png], [png], {"scene": "s", "subject": "x"}, "high", lambda: False)
            edit.assert_not_awaited()
            await product_parser.generate_album("job", "admin-c", [png], [png], {"scene": "s", "subject": "x"}, "high", lambda: False)
            self.assertEqual(edit.await_args.args[1], "offline-platform-key")

    def test_image_model_matches_provider(self):
        from core import product_images
        self.assertEqual(product_images.model_for("tooken"), "gpt-image-2.5")
        self.assertEqual(product_images.model_for("zapro"), "gpt-image-2")
        self.assertEqual(product_images.model_for("openai"), "gpt-image-2")


if __name__ == "__main__":
    unittest.main()
