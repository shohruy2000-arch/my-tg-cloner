"""Ordered Telegram reads. No automatic retries of sends or paid calls."""
import asyncio
from datetime import datetime, timezone


def unique_channels(channels):
    """Telegram usernames are case insensitive, invite tokens are not."""
    result = {}
    for channel in channels:
        key = channel_key(channel)
        result.setdefault(key, channel)
    return list(result.values())


async def read_retry(call, *args, **kwargs):
    for attempt in range(3):
        try:
            return await call(*args, **kwargs)
        except (TimeoutError, ConnectionError):
            if attempt == 2:
                raise
            await asyncio.sleep(1 << attempt)


def has_media(m):
    return any(getattr(m, k, None) for k in ("photo", "video", "document", "media"))


def collect_posts(raw, channel, photos_only=False):
    """Group only actual albums. Consume an adjacent standalone caption once."""
    groups = {}
    for i, m in enumerate(raw):
        if getattr(m, "grouped_id", None):
            groups.setdefault(m.grouped_id, []).append(i)
    consumed = set()
    posts = []
    for i, m in enumerate(raw):
        if i in consumed:
            continue
        gid = getattr(m, "grouped_id", None)
        indexes = groups[gid] if gid else [i]
        consumed.update(indexes)
        album = [raw[j] for j in indexes]
        if photos_only and not all(getattr(x, "photo", None) for x in album):
            continue
        caption = max(((x.text or "").strip() for x in album), key=len)
        after = indexes[-1] + 1
        if not caption and has_media(m) and after < len(raw) and not has_media(raw[after]):
            caption = (raw[after].text or "").strip()
            consumed.add(after)
        if len(caption) >= 10:
            posts.append(dict(id=m.id, text=caption, date=m.date.isoformat() if m.date else "",
                              media_type="photo" if has_media(m) else "none", grouped_id=gid,
                              url=f"https://t.me/{channel.lstrip('@')}/{m.id}"))
    return posts


def settled(raw, capped=False):
    """Hold back a young suffix, an unfinished album or a pending caption."""
    now = datetime.now(timezone.utc)
    end = len(raw)
    while end and raw[end-1].date:
        date = raw[end-1].date
        if (now - (date if date.tzinfo else date.replace(tzinfo=timezone.utc))).total_seconds() >= 10:
            break
        end -= 1
    if not end:
        return []
    last = raw[end-1]
    gid = getattr(last, "grouped_id", None)
    start = end - 1
    while gid and start and getattr(raw[start-1], "grouped_id", None) == gid:
        start -= 1
    if (gid and (end < len(raw) and getattr(raw[end], "grouped_id", None) == gid
                 or end == len(raw) and capped)):
        return raw[:start]
    if has_media(last) and not any((m.text or "").strip() for m in raw[start:end]):
        return raw[:start]
    return raw[:end]


async def snapshot(client, channel, limit, photos_only=False):
    # One read for both initial posts and the watermark, avoiding a race.
    window = max(limit * 12, 100)
    batch = await read_retry(client.get_messages, channel, limit=window + 1)
    raw = sorted((m for m in batch if m), key=lambda m: m.id)
    # Do not start with the tail of an album cut by the history limit.
    if len(raw) > window:
        boundary = getattr(raw[0], "grouped_id", None)
        raw = [m for m in raw[1:] if not boundary or getattr(m, "grouped_id", None) != boundary]
    ready = settled(raw)
    cursor = ready[-1].id if ready else (raw[0].id - 1 if raw else 0)
    return collect_posts(ready, channel, photos_only)[-limit:][::-1], cursor


async def new_posts(client, channel, cursor, photos_only=False):
    batch = await read_retry(client.get_messages, channel, min_id=cursor, reverse=True, limit=100)
    distinct = {m.id: m for m in batch if m and m.id > cursor}
    raw = [distinct[k] for k in sorted(distinct)]
    ready = settled(raw, capped=len(batch) >= 100)
    return collect_posts(ready, channel, photos_only), ready[-1].id if ready else cursor


async def follow(sources, initial, fetch, manager, interval, *, cursors=None):
    if cursors is None:
        cursors = {s: max((p["id"] for ch, p in initial if ch == s), default=0) for s in sources}
    while not manager.get_state()["should_stop"]:
        manager.update_state({"is_live_monitoring": True, "status_message": "Ждём новые товары"})
        for _ in range(interval):
            if manager.get_state()["should_stop"]:
                return
            await asyncio.sleep(1)
        for channel in sources:
            if manager.get_state()["should_stop"]:
                return
            try:
                batch = await fetch(channel, cursors[channel])
            except (TimeoutError, ConnectionError):
                manager.add_log("Ошибка чтения", "", "error",
                                {"donor": channel, "detail": "Повторим со следующего опроса"})
                continue
            posts, end = batch if isinstance(batch, tuple) else (batch, cursors[channel])
            for post in sorted(posts, key=lambda p: p["id"]):
                if manager.get_state()["should_stop"]:
                    return
                if post["id"] > cursors[channel]:
                    yield channel, post
                    cursors[channel] = post["id"]
            cursors[channel] = max(cursors[channel], end)


def channel_key(channel):
    return channel.casefold() if channel.startswith("@") else channel


def delivery_key(owner, target, source, msg_id):
    return ((str(owner), channel_key(target)), channel_key(source), msg_id)


def next_article_code(prefix, codes):
    marker = prefix + "-"
    maximum = 0
    for code in codes:
        suffix = code[len(marker):]
        if code.startswith(marker) and suffix.isascii() and suffix.isdecimal():
            maximum = max(maximum, int(suffix))
    return f"{marker}{maximum + 1:04d}"
