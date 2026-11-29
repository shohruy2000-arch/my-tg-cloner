r"""Offline regressions for security stage 1 (ownership). Temporary DB; never starts Telegram.

Run: .venv\Scripts\python.exe -m unittest test_security_stage1 -v
"""
import asyncio
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_temporary = tempfile.TemporaryDirectory(prefix="clonner-stage1-")
_database = Path(_temporary.name) / "stage1.db"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + _database.as_posix()
os.environ["EDITORIAL_DB_URL"] = os.environ["DATABASE_URL"]
os.environ["JWT_SECRET_KEY"] = "offline-regression-key-not-for-production"
os.environ["TRUST_PROXY_HEADERS"] = "false"

import httpx
from sqlalchemy import delete, create_engine
from database.models import User, ArticleItem, Order, OrderBotConfig, ParsedPostItem, MiniAppPost
from database.session import engine, init_db, async_session
from database.migrations import upgrade_ownership
from core.auth import create_access_token
import server
logging.getLogger("httpx").setLevel(logging.WARNING)


class SecurityStage1Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        await init_db()
        server._RATE_BUCKETS.clear()
        async with async_session() as db:
            for model in (Order, ArticleItem, OrderBotConfig, ParsedPostItem, MiniAppPost, User):
                await db.execute(delete(model))
            db.add(User(id="owner-a", phone_number="+79990000201", is_active=True))
            db.add(User(id="owner-b", phone_number="+79990000202", is_active=True))
            db.add(User(id="admin-c", phone_number="+79990000203", is_active=True, is_admin=True))
            await db.flush()
            db.add(ArticleItem(id="art-a", user_id="owner-a", article_code="ART-0001", title="A"))
            db.add(ArticleItem(id="art-b", user_id="owner-b", article_code="ART-0002", title="B"))
            db.add(Order(id="ord-a", article_id="art-a", article_code="ART-0001", customer_phone="+70000000001"))
            db.add(Order(id="ord-b", article_id="art-b", article_code="ART-0002", customer_phone="+70000000002"))
            db.add(ParsedPostItem(id="pp-a", user_id="owner-a", title="a"))
            db.add(ParsedPostItem(id="pp-b", user_id="owner-b", title="b"))
            db.add(MiniAppPost(id="ma-a", user_id="owner-a", text="a"))
            db.add(MiniAppPost(id="ma-b", user_id="owner-b", text="b"))
            db.add(OrderBotConfig(id="cfg-c", user_id="admin-c", bot_token="offline-token", bot_username="shop_bot", is_active=True))
            await db.commit()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await engine.dispose()

    def as_user(self, user_id: str, phone: str = "+79990000201"):
        self.client.headers["Authorization"] = "Bearer " + create_access_token(user_id, phone)

    async def test_lists_show_only_own_rows(self):
        self.as_user("owner-a")
        articles = (await self.client.get("/api/articles")).json()["articles"]
        self.assertEqual([a["id"] for a in articles], ["art-a"])
        orders = (await self.client.get("/api/orders")).json()["orders"]
        self.assertEqual([o["id"] for o in orders], ["ord-a"])
        posts = (await self.client.get("/api/parsed_posts")).json()
        self.assertEqual(([p["id"] for p in posts["posts"]], posts["total"]), (["pp-a"], 1))
        feed = (await self.client.get("/api/miniapp/feed")).json()["feed"]
        self.assertEqual([p["id"] for p in feed], ["ma-a"])
        history = (await self.client.get("/api/activity/history")).json()["history"]
        self.assertTrue(all("+70000000002" not in h["details"] for h in history))

    async def test_miniapp_feed_requires_auth(self):
        self.assertEqual((await self.client.get("/api/miniapp/feed")).status_code, 401)

    async def test_cannot_touch_foreign_rows(self):
        self.as_user("owner-a")
        c = self.client
        self.assertEqual((await c.put("/api/articles/art-b/stock", json={"stock": {"41": 0}})).status_code, 404)
        self.assertEqual((await c.put("/api/articles/art-b/toggle")).status_code, 404)
        self.assertEqual((await c.delete("/api/articles/art-b")).status_code, 404)
        self.assertEqual((await c.get("/api/articles/art-b/image")).status_code, 404)
        self.assertEqual((await c.get("/api/articles/code/ART-0002/image")).status_code, 404)
        self.assertEqual((await c.put("/api/orders/ord-b/status", json={"status": "done"})).status_code, 404)
        self.assertEqual((await c.delete("/api/parsed_posts/pp-b")).status_code, 404)
        self.assertEqual((await c.delete("/api/miniapp/feed/ma-b")).status_code, 404)
        self.assertEqual((await c.delete("/api/parsed_posts")).status_code, 200)  # clears only own
        async with async_session() as db:
            self.assertIsNotNone(await db.get(ArticleItem, "art-b"))
            self.assertIsNotNone(await db.get(ParsedPostItem, "pp-b"))
            self.assertIsNone(await db.get(ParsedPostItem, "pp-a"))
            self.assertEqual((await db.get(Order, "ord-b")).status, "new")

    async def test_order_bot_is_admin_only_and_hidden(self):
        self.as_user("owner-a")
        cfg = (await self.client.get("/api/orderbot/config")).json()
        self.assertEqual(cfg["status"], "not_configured")
        with patch.object(server, "start_order_bot_subprocess") as spawn:
            r = await self.client.post("/api/orderbot/setup", json={"bot_token": "attacker-token"})
            self.assertEqual(r.status_code, 403)
            self.assertEqual((await self.client.post("/api/orderbot/start")).status_code, 403)
            self.assertEqual((await self.client.post("/api/orderbot/stop")).status_code, 403)
            spawn.assert_not_called()
        async with async_session() as db:
            self.assertEqual((await db.get(OrderBotConfig, "cfg-c")).bot_token, "offline-token")
        self.as_user("admin-c", "+79990000203")
        self.assertEqual((await self.client.get("/api/orderbot/config")).json()["config"]["bot_username"], "shop_bot")

    async def test_new_article_gets_owner(self):
        self.as_user("owner-b", "+79990000202")
        r = await self.client.post("/api/articles", json={"title": "new"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("shop_bot", r.json()["bot_deeplink"])  # admin bot does not sell owner-b goods
        async with async_session() as db:
            self.assertEqual((await db.get(ArticleItem, r.json()["article_id"])).user_id, "owner-b")

    async def test_registration_can_be_closed(self):
        with patch.dict(os.environ, {"ALLOW_REGISTRATION": "false"}):
            self.assertFalse(await server._registration_allowed("+79990009999", 999))
            self.assertTrue(await server._registration_allowed("+79990000201", None))
        with patch.dict(os.environ, {"ALLOW_REGISTRATION": "true"}):
            self.assertTrue(await server._registration_allowed("+79990009999", 999))

    def test_encrypt_has_no_plaintext_fallback(self):
        import builtins
        from database import session as session_module
        real_import = builtins.__import__

        def broken(name, *args, **kwargs):
            if name == "core.crypto":
                raise ValueError("ENCRYPTION_KEY must be set")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", broken):
            with self.assertRaises(RuntimeError):
                session_module._try_encrypt("session-secret")


class OwnershipMigrationTests(unittest.TestCase):
    def _legacy_db(self, admins: int) -> str:
        path = os.path.join(_temporary.name, f"legacy-{admins}.db")
        if os.path.exists(path):
            os.remove(path)
        con = sqlite3.connect(path)
        con.executescript("""
            CREATE TABLE users (id TEXT PRIMARY KEY, is_admin BOOLEAN);
            CREATE TABLE article_items (id TEXT PRIMARY KEY);
            CREATE TABLE order_bot_configs (id TEXT PRIMARY KEY);
            CREATE TABLE parsed_posts (id TEXT PRIMARY KEY);
            CREATE TABLE miniapp_posts (id TEXT PRIMARY KEY);
            INSERT INTO article_items VALUES ('a1'); INSERT INTO order_bot_configs VALUES ('c1');
            INSERT INTO parsed_posts VALUES ('p1'); INSERT INTO miniapp_posts VALUES ('m1');
            INSERT INTO users VALUES ('u1', 0);
        """)
        for i in range(admins):
            con.execute("INSERT INTO users VALUES (?, 1)", (f"admin{i}",))
        con.commit()
        con.close()
        return path

    def _owners(self, path):
        con = sqlite3.connect(path)
        try:
            return {t: con.execute(f"SELECT user_id FROM {t}").fetchone()[0]
                    for t in ("article_items", "order_bot_configs", "parsed_posts", "miniapp_posts")}
        finally:
            con.close()

    def test_legacy_rows_go_to_single_admin(self):
        path = self._legacy_db(1)
        sync = create_engine("sqlite:///" + path)
        with sync.begin() as conn:
            upgrade_ownership(conn)
        with sync.begin() as conn:
            upgrade_ownership(conn)  # idempotent
        sync.dispose()
        self.assertEqual(set(self._owners(path).values()), {"admin0"})

    def test_ambiguous_admins_leave_rows_unowned(self):
        path = self._legacy_db(2)
        sync = create_engine("sqlite:///" + path)
        with sync.begin() as conn:
            upgrade_ownership(conn)
        sync.dispose()
        self.assertEqual(set(self._owners(path).values()), {None})


if __name__ == "__main__":
    unittest.main()
