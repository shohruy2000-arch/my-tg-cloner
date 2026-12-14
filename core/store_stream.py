"""Follow store feeds in the same process, retaining the validated settings."""
import asyncio


async def follow(sources, initial, fetch, manager, interval):
    cursors = {s: max((p["id"] for channel, p in initial if channel == s), default=0) for s in sources}
    while not manager.get_state()["should_stop"]:
        manager.update_state({"is_live_monitoring": True, "status_message": "Ждём новые товары"})
        await asyncio.sleep(interval)
        for channel in sources:
            if manager.get_state()["should_stop"]:
                return
            batch = await fetch(channel, cursors[channel])
            fresh = sorted((p for p in batch if p["id"] > cursors[channel]), key=lambda p: p["id"])
            if len(fresh) >= 20:
                raise ValueError(f"{channel}: 20 или более новых постов. Проверьте историю и повторите импорт.")
            for post in fresh:
                if manager.get_state()["should_stop"]:
                    return
                cursors[channel] = post["id"]
                yield channel, post
