"""Cold restart checks against a real file-backed database, without Telegram."""
import ast
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from core import recovery
from core.store_stream import unique_channels, delivery_key
from core.task_manager import UserTaskManagers
from core.product_pricing import prices, PriceSettings
from core.store_rewrite import prepare_card, UnsafeCard
from database.models import Base, User, OrderBotConfig

PAYLOAD = dict(module="store", donors=["@feed"], targets=["@a", "@b"], run_on_server=True,
               live_monitoring=True, retail_markup=99, create_articles=False)


class Restart(unittest.IsolatedAsyncioTestCase):
    def connect(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///" + str(self.path))
        self.db = sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"shop.db"
        self.connect()
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.db() as db:
            db.add(User(id="u", phone_number="test"))
            await db.commit()
        self.key = delivery_key("u","@a","@feed",10)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def restart(self):
        await self.engine.dispose()
        self.connect()
        return await recovery.recoverable(self.db)

    async def test_checkpoint_and_stop(self):
        job = await recovery.configure(self.db, "u", dict(PAYLOAD, video_api_key="secret"))
        await recovery.save_page(self.db,job,{"@feed":14},[("@feed",dict(id=i,text="Платье")) for i in [10,12]])
        await recovery.advance(self.db,job)
        restored, = await self.restart()
        self.assertEqual(restored.cursors, {"@feed":14})
        self.assertEqual(restored.pending[restored.position][1]["id"],12)
        self.assertEqual(restored.settings["retail_markup"],99)
        self.assertNotIn("video_api_key", restored.settings)
        await recovery.configure(self.db,"u")
        self.assertEqual(await self.restart(), [])
        with self.assertRaises(RuntimeError):
            await recovery.advance(self.db,restored)

    async def test_replaced_or_inactive(self):
        job = await recovery.configure(self.db,"u",PAYLOAD)
        await recovery.configure(self.db,"u",PAYLOAD)
        with self.assertRaises(RuntimeError):
            await recovery.write(self.db,job,position=1)
        async with self.db() as db:
            (await db.get(User,"u")).is_active=False
            await db.commit()
        self.assertEqual(await self.restart(), [])

    async def test_paid_media_excluded(self):
        for opt in [dict(enable_video_gen=True),dict(vton_enabled=True),dict(live_monitoring=False)]:
            self.assertIsNone(await recovery.configure(self.db,"u",dict(PAYLOAD,**opt)))
        self.assertFalse(await self.restart())

    async def test_lost_reply(self):
        send = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await recovery.send_guarded(self.db,self.key,send,"@a","text")
        await self.restart()
        self.assertEqual(await recovery.delivery_state(self.db,self.key),"unknown")
        with self.assertRaises(RuntimeError):
            await recovery.send_guarded(self.db,self.key,send,"@a","text")
        send.assert_awaited_once()
        self.assertEqual(await recovery.unconfirmed(self.db, "other"), [])
        self.assertEqual(await recovery.unconfirmed(self.db, "u"),
                         [{"source":"@feed","id":10,"target":"@a"}])

    async def test_stop_endpoint(self):
        await recovery.configure(self.db, "u", PAYLOAD)
        worker = asyncio.create_task(asyncio.sleep(60))
        tree = ast.parse((Path(__file__).resolve().parents[1]/"server.py").read_text(encoding="utf8"))
        functions = [node for node in tree.body if getattr(node, "name", "") in {"stop_tasks","_stop_tasks"}]
        for node in functions:
            node.decorator_list = []
        env = dict(asyncio=asyncio, User=User, Depends=lambda f:None, get_current_user=None,
                   recovery=recovery, recovery_db=self.db, task_managers=UserTaskManagers(),
                   BACKGROUND_BATCH_WORKERS={"u":worker},logger=MagicMock())
        exec(compile(ast.Module(body=functions,type_ignores=[]),"server.py","exec"),env)
        with patch.dict(sys.modules, {"core.product_parser":NS(start_lock=asyncio.Lock())}):
            await env["stop_tasks"](NS(id="u",phone_number="test"))
        self.assertTrue(worker.cancelled())
        self.assertEqual(await self.restart(), [])

    async def test_partial_album(self):
        with self.assertRaises(RuntimeError):
            await recovery.send_guarded(self.db,self.key,AsyncMock(return_value=[NS(id=7)]),"@a",["x","y"])
        self.assertEqual(await recovery.delivery_state(self.db,self.key),"unknown")

    async def test_worker_recovers_second_destination(self):
        job = await recovery.configure(self.db,"u",PAYLOAD)
        await recovery.save_page(self.db, job, {"@feed":11}, [("@feed",dict(id=10,text="Платье цена 1300 ₽"))])
        await recovery.write(self.db,job,prepared=dict(text="Готовая карточка",article="ART-11"))
        await recovery.send_guarded(self.db,self.key,AsyncMock(return_value=NS(id=90)),"@a","text")
        await self.restart()
        send = await self.resume_worker()
        req = send.await_args.args[0]
        self.assertEqual((req.destination,req.text,req.article_code),("@b","Готовая карточка","ART-11"))
        job, = await self.restart()
        self.assertEqual(job.pending,[])
        self.assertIsNone(job.prepared)

    async def test_worker_skips_broken_then_uses_safe_fallback(self):
        job = await recovery.configure(self.db,"u",dict(PAYLOAD,targets=["@a"]))
        await recovery.save_page(self.db, job, {"@feed":12}, [
            ("@feed",dict(id=10,text="@donor\nЦена 1500 ₽")),
            ("@feed",dict(id=11,text="Платье\nРазмер 42–48\nЦена 1300 ₽\nt.me/vendor"))])
        await self.restart()
        send = await self.resume_worker()
        req = send.await_args.args[0]
        self.assertEqual(req.msg_id,11)
        self.assertIn("Размер 42–48",req.text)
        self.assertNotIn("vendor",req.text)
        job, = await self.restart()
        self.assertEqual(job.pending,[])

    async def resume_worker(self):
        tree = ast.parse((Path(__file__).resolve().parents[1]/"server.py").read_text(encoding="utf8"))
        functions = [node for node in tree.body if getattr(node,"name","") in
                     {"restore_store_jobs","_run_autonomous_batch_worker","clean_channel_identifier"}]
        async def end(*args, **kwargs):
            if False:
                yield
        workers = {}
        send = AsyncMock(return_value={"status":"sent"})
        env = dict(asyncio=asyncio, recovery_db=self.db, recovery=recovery, task_managers=UserTaskManagers(),
                   BACKGROUND_BATCH_WORKERS=workers, logger=MagicMock(), User=User, OrderBotConfig=OrderBotConfig,
                   select=select, unique_channels=unique_channels, delivery_key=delivery_key,
                   user_clients=NS(get_client=AsyncMock()), PriceSettings=PriceSettings, follow=end,
                   PUBLISHED_POST_KEYS=set(), calc_prices=prices, prepare_card=prepare_card, UnsafeCard=UnsafeCard,
                   store_editor=lambda *_: AsyncMock(side_effect=TimeoutError()),
                   SendRequest=NS, batch_send=send)
        exec(compile(ast.Module(body=functions,type_ignores=[]),"server.py","exec"),env)
        with patch.dict(sys.modules,{"database.session": NS(async_session=self.db)}):
            await env["restore_store_jobs"]()
            await workers["u"]
        env["logger"].error.assert_not_called()
        send.assert_awaited_once()
        return send
