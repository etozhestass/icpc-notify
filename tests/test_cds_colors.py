import asyncio
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web

from bot import AlertOptions, ColorPalette, MonitorHealth, Snapshot, Store, publish_cds_colors
from test_bot import serve
from test_notifications import DATA, result


class CDSColorsTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_retries_only_unconfirmed_assignments(self):
        calls = []
        recovering = False

        async def put(request):
            pid = request.match_info["id"]
            body = await request.json()
            calls.append((pid, body, request.headers.get("Authorization"), request.content_length))
            if not recovering and pid == "A":
                return web.Response(status=503)
            rgb = "#000000" if not recovering and pid == "B" else body["color"]
            return web.json_response({"id": pid, "rgb": rgb})

        async def wait_for_confirmed(store, ids):
            async with asyncio.timeout(4):
                while set(json.loads(store.get("cds_confirmed_colors") or "{}")) != ids:
                    await asyncio.sleep(.01)

        app = web.Application()
        app.router.add_put("/api/problem-colors/{id}", put)
        health = MonitorHealth(state="ok", snapshot=Snapshot("0:01", []))
        palette = ColorPalette.load(DATA / "colors.json", {"C": "#8A4F12", "Z": "#FE0000"})
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            async with serve(app) as base:
                with patch("bot.CDS_COLORS_URL", base + "/api/problem-colors"):
                    with closing(Store(path, "test", AlertOptions(palette=palette))) as store:
                        # Colors are assigned even on a silent initial Telegram baseline.
                        self.assertEqual(store.observe(result(("A", 10), ("B", 20), ("C", 30)), {}), 0)
                        worker = asyncio.create_task(publish_cds_colors(store, "fixture-token", health))
                        try:
                            await wait_for_confirmed(store, {"C"})
                        finally:
                            worker.cancel()
                            await asyncio.gather(worker, return_exceptions=True)
                    recovering = True
                    with closing(Store(path, "test")) as store:
                        worker = asyncio.create_task(publish_cds_colors(store, "fixture-token", health))
                        try:
                            await wait_for_confirmed(store, {"A", "B", "C"})
                        finally:
                            worker.cancel()
                            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual([pid for pid, *_ in calls], ["A", "B", "C", "A", "B"])
        colors = {"A": "#1E00FE", "B": "#FEFF01", "C": "#8A4F12"}
        for pid, body, auth, length in calls:
            self.assertEqual(body, {"color": colors[pid]})
            self.assertEqual(auth, "Bearer fixture-token")
            self.assertTrue(0 < length <= 999)
