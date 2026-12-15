"""No Telegram sessions, API spending or production database in this suite."""
import ast
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from core import recovery
from database.models import Base, User
from core.store_stream import channel_key, delivery_key, next_article_code, collect_posts, follow, new_posts, read_retry, snapshot, unique_channels
from core.task_manager import BackgroundTaskManager


def msg(i, text="Костюм · цена 3800 ₽", group=None, photo=True, age=60):
    return NS(id=i, text=text, grouped_id=group, media=photo, photo=photo,
              date=datetime.now(timezone.utc)-timedelta(seconds=age))


class Stream(unittest.IsolatedAsyncioTestCase):
    def test_article_holes(self):
        self.assertEqual(next_article_code("ART", ["ART-0001","ART-0003","ART-X","X-9999"]), "ART-0004")
        self.assertEqual(next_article_code("ART", ["ART-9999"]), "ART-10000")

    async def test_ordered_backlog(self):
        manager = BackgroundTaskManager()
        fetch = AsyncMock(return_value=([{"id": i} for i in range(40,0,-1)],40))
        received = []
        async for channel, post in follow(["@a"], [], fetch, manager, 0):
            received.append(post["id"])
            if len(received) == 40:
                manager.stop()
        self.assertEqual(received, list(range(1,41)))

    async def test_album_caption_consumed_once(self):
        page = [msg(10, "", 11), msg(11, "", 11), msg(12, photo=False), msg(13)]
        self.assertEqual([p["id"] for p in collect_posts(page, "@test")], [10, 13])
        page[0].text = "Подпись альбома"
        self.assertEqual([p["id"] for p in collect_posts(page, "@test")], [10, 12, 13])

    async def test_busy_feed_and_caption_split(self):
        c = NS(get_messages=AsyncMock(return_value=[msg(1), msg(2, ""), msg(3, photo=False, age=1)]))
        posts, cursor = await new_posts(c, "a", 0)
        self.assertEqual(([x["id"] for x in posts], cursor), ([1], 1))
        c.get_messages.return_value = [msg(2, ""), msg(3, photo=False), msg(4, age=1)]
        posts, cursor = await new_posts(c, "a", cursor, photos_only=True)
        self.assertEqual(([x["id"] for x in posts], cursor), ([2], 3))

    async def test_page_boundary(self):
        c = NS(get_messages=AsyncMock(return_value=[msg(i) for i in range(1,100)]+[msg(100, group=12)]))
        posts, cursor = await new_posts(c, "a", 0)
        self.assertEqual((len(posts), cursor), (99, 99))
        c.get_messages.return_value = [msg(100, group=12), msg(101, group=12), msg(102)]
        posts, cursor = await new_posts(c, "a", cursor)
        self.assertEqual(([x["id"] for x in posts], cursor), ([100,102],102))

    async def test_initial_watermark(self):
        c = NS(get_messages=AsyncMock(return_value=[msg(9, "", 8, age=1), msg(8, group=8), msg(7), msg(6)]))
        posts, cursor = await snapshot(c, "@a", 1)
        self.assertEqual(([x["id"] for x in posts], cursor), ([7], 7))
        self.assertEqual(unique_channels(["@Test", "@test", "@b"]), ["@Test", "@b"])

    async def test_donor_failure_and_duplicate_ids(self):
        manager = BackgroundTaskManager()
        cursors = {"a": 1, "b": 1}
        fetch = AsyncMock(side_effect=[TimeoutError(), ([{"id": 2}, {"id": 2}], 3),
                                       ([{"id": 4}], 4)])
        out = []
        async for channel, post in follow(["a","b"], [], fetch, manager, 0, cursors=cursors):
            out.append((channel,post["id"]))
            if len(out) == 2:
                manager.stop()
        self.assertEqual(out, [("b",2),("a",4)])
        self.assertEqual(cursors, {"a":4,"b":3})
        self.assertEqual(fetch.await_args_list[-1].args, ("a",1))

    @patch("core.store_stream.asyncio.sleep", new_callable=AsyncMock)
    async def test_bounded_retries(self, sleep):
        call = AsyncMock(side_effect=[TimeoutError(), ConnectionError(), 1])
        self.assertEqual(await read_retry(call), 1)
        self.assertEqual(sleep.await_count, 2)
        with self.assertRaises(ValueError):
            await read_retry(AsyncMock(side_effect=ValueError()))


class Failure(Exception):
    def __init__(self, status_code, detail, **kwargs):
        super().__init__(detail)


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as db:
            db.add_all([User(id=str(i), phone_number=str(i)) for i in [1, 2]])
            await db.commit()

        # Load the real endpoint without running server startup hooks or connecting to Telegram.
        tree = ast.parse((Path(__file__).resolve().parents[1]/"server.py").read_text(encoding="utf-8"))
        functions = []
        for node in tree.body:
            if getattr(node, "name", "") in {"batch_send", "_send_once", "get_simple_hash", "clean_channel_identifier"}:
                node.decorator_list = []
                functions.append(node)
        self.client = AsyncMock()
        self.client.send_message.return_value = NS(id=1)
        self.client.send_file.return_value = NS(id=2)
        self.client.get_messages.return_value = msg(7)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        async def download(m, file):
            path = Path(file)/f"{m.id}.jpg"
            path.write_bytes(b"test")
            return str(path)
        self.client.download_media.side_effect = download
        env = dict(recovery=recovery, recovery_db=factory, channel_key=channel_key, delivery_key=delivery_key, asyncio=asyncio, os=os, tempfile=tempfile, read_retry=read_retry,
                   Depends=lambda x:None, get_current_user=None, SendRequest=NS, User=NS, Request=NS,
                   logger=MagicMock(), HTTPException=Failure, check_rate_limit=lambda r:None,
                   FloodWaitError=KeyError, UsernameNotOccupiedError=KeyError, UsernameInvalidError=KeyError,
                   ChannelPrivateError=KeyError, ChatAdminRequiredError=KeyError,
                   PUBLISHED_POST_KEYS=set(), PUBLISHED_TEXT_HASHES=set(),
                   SEND_LOCKS=[asyncio.Lock() for _ in range(128)],
                   user_clients=NS(get_client=AsyncMock(return_value=self.client)),
                   register_image_hash=MagicMock(), _is_valid_image_file=lambda f:False)
        exec(compile(ast.Module(body=functions, type_ignores=[]), "server.py", "exec"), env)
        self.send = env["batch_send"]
        for ctx in (patch.dict(sys.modules, {"telethon": MagicMock(), "database.session": MagicMock()}),
                    patch("os.getcwd", return_value=self.temp.name)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def request(self, destination="shop", user=1):
        req = NS(destination=destination, source_channel="@donor", msg_id=7,
                 text="Костюм с пайетками", article_code=None, bot_username=None,
                 download_media=True, vton_enabled=False, generate_video=False)
        return self.send(req, NS(id=user))

    async def test_parallel_duplicate_and_independent_destinations(self):
        a,b = await asyncio.gather(self.request(), self.request("@Shop"))
        self.assertEqual([a["status"],b["status"]], ["sent","skipped"])
        await self.request("other")
        await self.request(user=2)
        self.assertEqual(self.client.send_file.await_count, 3)

    async def test_send_timeout_no_repeat(self):
        self.client.send_file.side_effect = TimeoutError()
        with self.assertRaises(Failure):
            await self.request()
        self.client.send_file.assert_awaited_once()
        self.client.send_message.assert_not_awaited()
        self.assertFalse(list(Path(self.temp.name).rglob("*.jpg")))

    async def test_text_never_borrows_neighbour(self):
        self.client.get_messages.return_value = msg(7,photo=False)
        self.client.send_message.side_effect = TimeoutError()
        with self.assertRaises(Failure):
            await self.request()
        self.client.get_messages.assert_awaited_once()
        self.client.send_message.assert_awaited_once()
        self.client.send_file.assert_not_awaited()

    async def test_incomplete_download(self):
        source = msg(7, group=21)
        self.client.get_messages.side_effect = [source, [msg(6), source, msg(8,group=21)]]
        self.client.download_media.side_effect = [None]
        with self.assertRaises(Failure):
            await self.request()
        self.client.send_file.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
