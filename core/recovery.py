"""Database checkpoints and fail-closed Telegram delivery receipts."""
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from database.models import StoreMonitor, StoreDelivery, User
from core.product_pricing import PriceSettings


def restorable(payload):
    return (payload.get("module", "store") == "store" and payload.get("run_on_server") is True
            and payload.get("live_monitoring") is True and not payload.get("enable_video_gen")
            and not payload.get("vton_enabled"))


def settings(payload):
    # Never persist arbitrary client keys, credentials, or the raw request.
    fields = ("donor", "donors", "targets", "limit", "total", "interval_seconds",
              "prompt", "filter_ads", "download_photos", "create_articles",
              "sync_to_miniapp", "article_prefix")
    result = {k: payload[k] for k in fields if k in payload}
    result.update(PriceSettings.model_validate(payload).model_dump(mode="json"))
    return dict(result, module="store", live_monitoring=True, run_on_server=True)


async def configure(factory, uid, payload=None):
    async with factory() as db:
        await db.execute(delete(StoreMonitor).where(StoreMonitor.owner == uid))
        job = None
        if payload and restorable(payload):
            job = StoreMonitor(owner=uid, generation=str(uuid4()), settings=settings(payload),
                               cursors={}, pending=[], position=0)
            db.add(job)
        await db.commit()
        return job


async def recoverable(factory):
    async with factory() as db:
        return list((await db.scalars(select(StoreMonitor).join(User).where(User.is_active.is_(True)))).all())


async def write(factory, job, **changes):
    async with factory() as db:
        result = await db.execute(update(StoreMonitor).where(
            StoreMonitor.owner == job.owner, StoreMonitor.generation == job.generation
        ).values(**changes))
        if result.rowcount != 1:
            raise RuntimeError("Задача остановлена или заменена.")
        await db.commit()


async def save_page(factory, job, cursors, items):
    # The cursor and its not-yet-processed messages must move in one transaction.
    pending = [[channel, {"id": post["id"], "text": post["text"]}] for channel, post in items]
    await write(factory, job, cursors=dict(cursors), pending=pending, position=0)
    job.cursors, job.pending, job.position = dict(cursors), pending, 0


async def advance(factory, job):
    job.prepared = None
    pos = job.position + 1
    if pos >= len(job.pending):
        await write(factory, job, pending=[], position=0, prepared=None)
        job.pending, job.position = [], 0
    else:
        await write(factory, job, position=pos, prepared=None)
        job.position = pos


def identity(key):
    (owner, target), source, source_id = key
    return owner, target, source, source_id


async def delivery_state(factory, key):
    async with factory() as db:
        row = await db.get(StoreDelivery, identity(key))
        return ("sent" if row.sent_id else "unknown") if row else None


async def send_guarded(factory, key, send, *args, **kwargs):
    """Commit intent immediately before I/O. Never infer a failure from a timeout."""
    if not key:
        return await send(*args, **kwargs)
    owner, target, source, source_id = identity(key)
    async with factory() as db:
        db.add(StoreDelivery(owner=owner, target=target, source=source, source_id=source_id))
        try:
            await db.commit()
        except IntegrityError as exc:
            raise RuntimeError("Отправка уже начата. Проверьте целевой канал.") from exc
    result = await send(*args, **kwargs)
    replies = result if isinstance(result, list) else [result]
    expected = len(args[1]) if len(args) > 1 and isinstance(args[1], list) else 1
    if len(replies) != expected or not all(getattr(m, "id", None) for m in replies):
        raise RuntimeError("Telegram не подтвердил всю отправку. Проверьте канал.")
    async with factory() as db:
        row = await db.get(StoreDelivery, identity(key))
        row.sent_id = replies[0].id
        await db.commit()
    return result


async def unconfirmed(factory, uid):
    async with factory() as db:
        rows = await db.scalars(select(StoreDelivery).where(
            StoreDelivery.owner == uid, StoreDelivery.sent_id.is_(None)
        ).order_by(StoreDelivery.created_at.desc()).limit(20))
        return [{"source": r.source, "id": r.source_id, "target": r.target} for r in rows]
