import asyncio
from contextlib import contextmanager, asynccontextmanager
import logging
from pathlib import Path
import unittest

import aiohttp
from aiohttp import web

from bot import HTTP, LOG, MonitorHealth, Problem, Snapshot, Source, SourceError, Store, Team, heartbeat, monitor


@asynccontextmanager
async def serve(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


@contextmanager
def capture_heartbeat():
    class Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []
            self.two_heartbeats = asyncio.Event()

        def emit(self, record):
            self.records.append(record.getMessage())
            if sum(line.startswith("Бот работает:") for line in self.records) >= 2:
                self.two_heartbeats.set()

    handler = Capture()
    old_level, old_propagate = LOG.level, LOG.propagate
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    LOG.addHandler(handler)
    try:
        yield handler
    finally:
        LOG.removeHandler(handler)
        LOG.setLevel(old_level)
        LOG.propagate = old_propagate
        handler.close()


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_reads_keep_publication_age_and_body_change_resets_it(self):
        xml = (Path(__file__).parent / "fixtures" / "pcms.xml").read_bytes()
        state = {"etag": "1", "body": xml, "unchanged": 0}
        changed_read = asyncio.Event()

        async def response(request):
            if request.headers.get("If-None-Match") == state["etag"]:
                state["unchanged"] += 1
                return web.Response(status=304)
            return web.Response(body=state["body"], headers={"ETag": state["etag"]}, content_type="application/xml")

        class ObservedSource(Source):
            async def fetch(self):
                snapshot = await super().fetch()
                if state["etag"] == "2":
                    changed_read.set()
                return snapshot

        app = web.Application()
        app.router.add_get("/standings.xml", response)
        store, health = Store(":memory:", "cached-heartbeat"), MonitorHealth()
        tasks = []
        try:
            async with serve(app) as base, aiohttp.ClientSession() as session:
                with capture_heartbeat() as logs:
                    source = ObservedSource({"kind": "pcms", "url": base + "/standings.xml"}, HTTP(session))
                    tasks = [asyncio.create_task(monitor(source, store,
                             {"poll_interval": .01, "event_min_interval": .01},
                             asyncio.Event(), asyncio.Event(), health=health)),
                             asyncio.create_task(heartbeat(health, store, .03))]
                    await asyncio.wait_for(logs.two_heartbeats.wait(), 2)
                    self.assertGreaterEqual(state["unchanged"], 2)
                    old_change = health.source_changed
                    old_clock = health.snapshot.source_time_ms
                    self.assertGreater(health.last_success, old_change)
                    self.assertTrue(any("source_age_s=" in line for line in logs.records))
                    state["etag"], state["body"] = "2", xml.replace(b"ITMO", b"ITMO-renamed")
                    await asyncio.wait_for(changed_read.wait(), 2)
                    self.assertGreater(health.source_changed, old_change)
                    self.assertEqual(health.snapshot.source_time_ms, old_clock)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()

    async def test_error_stale_stale_ok_logs_one_recovery_and_stale_transition(self):
        ready = asyncio.Event()

        class SequenceSource:
            calls = 0

            async def fetch(self):
                self.calls += 1
                if self.calls == 2:
                    raise SourceError("temporary failure")
                timestamp = 10000 if self.calls in (3, 4) else (20000 if self.calls == 1 else 21000)
                if self.calls >= 5:
                    ready.set()
                return Snapshot("0:20", [], "Contest", timestamp, "1000")

        store, health = Store(":memory:", "recovery-heartbeat"), MonitorHealth()
        task = None
        try:
            with capture_heartbeat() as logs:
                task = asyncio.create_task(monitor(SequenceSource(), store,
                       {"poll_interval": .01, "event_min_interval": .01},
                       asyncio.Event(), asyncio.Event(), health=health))
                await asyncio.wait_for(ready.wait(), 3)
                self.assertEqual(sum("Получен устаревший снимок" in line for line in logs.records), 1)
                self.assertEqual(sum("Получение актуального табло восстановлено" in line for line in logs.records), 1)
                self.assertEqual(health.failures, 0)
                self.assertEqual(health.state, "ok")
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            store.close()

    async def test_idle_polling_logs_heartbeat_without_fts_and_counts_full_queue(self):
        class IdleSource:
            calls = 0

            async def fetch(self):
                self.calls += 1
                return Snapshot("1:00", [Team("t", "Idle", 1, 0, 0,
                                [Problem("A", "A", False, pending=True)])])

        store = Store(":memory:", "heartbeat-idle")
        with store.db:
            store.db.executemany("INSERT INTO outbox(text,created) VALUES (?,0)", [(str(i),) for i in range(80)])
        source, health = IdleSource(), MonitorHealth()
        tasks = []
        try:
            with capture_heartbeat() as logs:
                tasks = [asyncio.create_task(monitor(source, store,
                         {"poll_interval": .01, "event_min_interval": .01},
                         asyncio.Event(), asyncio.Event(), health=health)),
                         asyncio.create_task(heartbeat(health, store, .02))]
                await asyncio.wait_for(logs.two_heartbeats.wait(), 1)
                self.assertGreaterEqual(source.calls, 2)
                self.assertEqual(sum("Первый снимок успешно обработан" in line for line in logs.records), 1)
                beats = [line for line in logs.records if line.startswith("Бот работает:")]
                self.assertTrue(all("teams=1 solved=0 pending=1 queue=80" in line for line in beats))
                self.assertEqual(store.pending_count(), 80)
                self.assertIsNotNone(health.last_success)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()

    async def test_heartbeat_continues_while_first_fetch_is_waiting(self):
        entered, release = asyncio.Event(), asyncio.Event()

        class WaitingSource:
            async def fetch(self):
                entered.set()
                await release.wait()
                return Snapshot("1:00", [])

        store, health = Store(":memory:", "heartbeat-wait"), MonitorHealth()
        tasks = []
        try:
            with capture_heartbeat() as logs:
                tasks.append(asyncio.create_task(monitor(WaitingSource(), store, {},
                             asyncio.Event(), asyncio.Event(), health=health)))
                await asyncio.wait_for(entered.wait(), 1)
                tasks.append(asyncio.create_task(heartbeat(health, store, .01)))
                await asyncio.wait_for(logs.two_heartbeats.wait(), 1)
                beats = [line for line in logs.records if line.startswith("Бот работает:")]
                self.assertTrue(all("state=fetching" in line and "last_success=нет" in line for line in beats))
                self.assertEqual(health.polls, 1)
                self.assertFalse(release.is_set())
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()
