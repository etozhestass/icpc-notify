import asyncio
from contextlib import asynccontextmanager
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import aiohttp
from aiohttp import web

from bot import (HTTP, HTTPFailure, Problem, Snapshot, Source, SourceError, Store,
                 Team, Telegram, clock, event_feed, monitor, pack, parse_api,
                 parse_pcms, sender, ndjson_events, pcms_url, TeamDirectory)


XML = (Path(__file__).parent / "fixtures" / "pcms.xml").read_bytes()


def board(solved=False, first=False):
    return {"contest_time": "4:39:58", "rows": [{"rank": 1, "team_id": "t",
            "score": {"num_solved": int(solved), "total_time": 1274 if solved else 0},
            "problems": [{"problem_id": "p", "solved": solved, "num_judged": 2,
                          "first_to_solve": first}]}]}


def snapshot(solved=False, first=False, rank=1):
    return Snapshot("279:58", [Team("t", "Team <&>", rank, int(solved), 1274,
                    [Problem("p", "E", solved, 1, first)])])


@asynccontextmanager
async def serve(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


class ParserTests(unittest.TestCase):
    def test_api_pending_counts_cells_with_unjudged_submissions(self):
        b = board()
        b["rows"][0]["problems"][0]["num_pending"] = 2
        s = parse_api(b, {"t": {"name": "Team"}}, {"p": {"label": "A"}}, [])
        self.assertTrue(s.teams[0].problems[0].pending)
        self.assertEqual(sum(p.pending for t in s.teams for p in t.problems), 1)

    def test_pcms_first_per_letter_and_attempt_count(self):
        result = parse_pcms(XML)
        self.assertEqual(result.contest_time, "279:58")
        self.assertEqual(result.teams[0].id, "hse")
        self.assertEqual(result.teams[0].name, "ВШЭ: A & B")
        self.assertEqual([(p.solved, p.wrong, p.first) for p in result.teams[0].problems],
                         [(True, 0, False), (True, 2, False)])
        self.assertEqual([t.id for t in result.teams], ["hse", "itmo", "beta"])
        self.assertTrue(result.teams[1].problems[0].first)
        self.assertTrue(result.teams[2].problems[1].first)

    def test_pcms_expected_letters_select_main_contest_and_reject_practice(self):
        main = ET.fromstring(XML)
        practice = copy.deepcopy(main)
        contest = practice.find("contest")
        contest.set("name", "Practice session")
        for problem in contest.findall(".//problem"):
            problem.set("alias", {"A": "X", "B": "Y"}[problem.get("alias")])
        expected = frozenset({"A", "B"})

        with self.assertRaisesRegex(SourceError, "ожидается табло с задачами A, B"):
            parse_pcms(ET.tostring(practice), expected_problem_ids=expected)
        main.append(contest)
        parsed = parse_pcms(ET.tostring(main), expected_problem_ids=expected)
        self.assertEqual({p.id for p in parsed.teams[0].problems}, expected)

    def test_pcms_tied_firsts_and_stable_ids_after_rename(self):
        root = ET.fromstring(XML)
        root.find(".//session[@id='hse']/problem[@alias='A']").set("time", "30000")
        root.find(".//session[@id='hse']").set("party", "Renamed")
        result = parse_pcms(ET.tostring(root))
        hse = next(t for t in result.teams if t.id == "hse")
        self.assertEqual(hse.name, "Renamed")
        self.assertEqual(sum(t.problems[0].first for t in result.teams), 2)

    def test_pcms_incomplete_or_malformed_snapshot_is_rejected(self):
        root = ET.fromstring(XML)
        session = root.find(".//session")
        session.remove(session.find("problem"))
        for invalid in (ET.tostring(root), XML[:-100], b"<standings/>"):
            with self.subTest(invalid=invalid[:30]), self.assertRaises(SourceError):
                parse_pcms(invalid)

    def test_pcms_uses_visible_aggregate_during_freeze(self):
        root = ET.fromstring(XML)
        root.find("contest").set("frozen", "yes")
        run = root.find(".//session[@id='itmo']/problem[@alias='B']/run")
        run.set("accepted", "yes")
        run.set("outcome", "accepted")
        result = parse_pcms(ET.tostring(root))
        itmo = next(t for t in result.teams if t.id == "itmo")
        self.assertFalse(itmo.problems[1].solved)

    def test_html_url_is_converted_without_losing_query(self):
        self.assertEqual(pcms_url("https://host/a/standings.html?view=public"),
                         "https://host/a/standings.xml?view=public")
        self.assertEqual(pcms_url("https://host/standings.xml"), "https://host/standings.xml")

    def test_login_page_does_not_become_empty_snapshot(self):
        with self.assertRaises(SourceError):
            parse_pcms("<html><h1>Login</h1></html>")

    def test_bad_xml_encoding_is_a_source_error(self):
        with self.assertRaises(SourceError):
            parse_pcms(b'<?xml version="1.0" encoding="nonexistent-encoding"?><standings/>')

    def test_api_awards_and_new_reltime_penalty(self):
        b = board(True)
        del b["rows"][0]["problems"][0]["first_to_solve"]
        b["rows"][0]["score"]["total_time"] = "21:14:00"
        result = parse_api(b, {"t": {"name": "ITMO"}}, {"p": {"label": "E"}},
                           [{"id": "first-to-solve-p", "team_ids": ["t"]}])
        self.assertEqual(result.teams[0].penalty, 1274)
        self.assertEqual(result.teams[0].problems[0].wrong, 1)
        self.assertTrue(result.teams[0].problems[0].first)
        self.assertEqual(clock("-0:10:00"), "-10:00")

    def test_pack_accounts_for_utf16(self):
        ids, text = pack([(1, "x" * 2000), (2, "x" * 2000)])
        self.assertEqual(ids, [1])
        with self.assertRaises(ValueError):
            pack([(1, "\U0001f600" * 2000)])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", "test")

    def tearDown(self):
        self.store.close()

    def test_missing_optional_start_does_not_reset_freshness_guard(self):
        a = snapshot()
        a.source_time_ms, a.start_time = 50000, "1000"
        self.store.observe(a, {})
        b = copy.deepcopy(a)
        b.source_time_ms, b.start_time = 55000, None
        self.store.observe(b, {})
        old = snapshot(True, True)
        old.source_time_ms, old.start_time = 47000, "1000"
        self.assertTrue(self.store.is_stale(old))
        self.assertEqual(self.store.observe(old, {}), 0)
        self.assertEqual(json.loads(self.store.get("source_clock")), {"time_ms": 55000, "start": "1000"})

    def test_stale_snapshot_does_not_revoke_or_repeat_accept(self):
        initial = Snapshot("0:50", [Team("t", "Local", 1, 0, 0, [Problem("A", "A", False)])],
                           "Contest", 50000, "1000")
        accepted = copy.deepcopy(initial)
        accepted.contest_time, accepted.source_time_ms = "1:30", 90001
        accepted.teams[0].problems[0].solved = accepted.teams[0].problems[0].first = True
        accepted.teams[0].solved = 1
        self.store.observe(initial, {})
        self.assertEqual(self.store.observe(accepted, {}), 1)
        self.assertEqual(self.store.observe(initial, {}), 0)
        self.assertEqual(self.store.observe(accepted, {}), 0)
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(json.loads(self.store.get("source_clock"))["time_ms"], 90001)

    def test_display_clock_is_not_a_source_version(self):
        initial = snapshot(True, True)
        self.store.observe(initial, {})
        rejudged = snapshot(True, False)
        rejudged.contest_time = "0:50"
        self.assertFalse(self.store.is_stale(rejudged))
        self.assertEqual(self.store.observe(rejudged, {}), 0)

    def test_millisecond_high_water_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            store = Store(path, "clock")
            newer = snapshot(True, True)
            newer.source_time_ms = 90009
            store.observe(newer, {})
            store.close()
            store = Store(path, "clock")
            try:
                old = snapshot()
                old.source_time_ms = 90008
                self.assertTrue(store.is_stale(old))
                self.assertEqual(store.observe(old, {}), 0)
                self.assertEqual(store.pending(), [])
            finally:
                store.close()

    def test_rejudge_at_equal_time_and_explicit_start_correction(self):
        initial = snapshot(True, True)
        initial.source_time_ms, initial.start_time = 100000, "1000"
        self.store.observe(initial, {})
        revoked = copy.deepcopy(initial)
        revoked.teams[0].problems[0].first = False
        self.assertEqual(self.store.observe(revoked, {}), 0)
        corrected = copy.deepcopy(revoked)
        corrected.start_time, corrected.source_time_ms = "2000", 99000
        self.assertFalse(self.store.is_stale(corrected))
        self.store.observe(corrected, {})
        self.assertEqual(json.loads(self.store.get("source_clock"))["start"], "2000")

    def test_firsts_per_letter_and_same_snapshot_dedup(self):
        self.assertEqual(self.store.observe(snapshot(), {}), 0)
        s = snapshot(True, True)
        s.teams[0].problems.append(Problem("q", "I", True, 2, True))
        s.teams[0].solved = 2
        self.assertEqual(self.store.observe(s, {}), 2)
        text = "\n".join(text for _, text in self.store.pending())
        self.assertEqual(text.count("Задача: E\n"), 1)
        self.assertEqual(text.count("Задача: I\n"), 1)
        self.assertEqual(self.store.observe(s, {}), 0)

    def test_regular_accept_is_ignored_but_late_first_flag_not_lost(self):
        self.store.observe(snapshot(), {})
        self.assertEqual(self.store.observe(snapshot(True, False), {}), 0)
        self.assertEqual(self.store.observe(snapshot(True, True), {}), 1)

    def test_initial_history_is_silent(self):
        self.assertEqual(self.store.observe(snapshot(True, True), {}), 0)
        self.assertEqual(self.store.observe(snapshot(True, True), {}), 0)

    def test_team_name_is_plain_text(self):
        self.store.observe(snapshot(rank=4), {})
        self.store.observe(snapshot(True, True), {})
        self.assertIn("Команда: Team <&>\n", self.store.pending()[0][1])

    def test_fts_is_emitted_once_globally_despite_rejudging(self):
        def result(winner):
            return Snapshot("10:00", [Team(tid, tid, 1, 1, 10,
                   [Problem("A", "A", True, first=(tid == winner))]) for tid in ("a", "b")])
        self.store.observe(result(None), {})
        self.assertEqual(self.store.observe(result("a"), {}), 1)
        for winner in ("b", "a", None, "a"):
            self.assertEqual(self.store.observe(result(winner), {}), 0)
        messages = [text for _, text in self.store.pending()]
        self.assertEqual(len(messages), 1)
        self.assertNotIn("UPDATE", messages[0])
        self.assertNotIn("REVOKED", messages[0])
        self.assertEqual(self.store.observe(result("a"), {}), 0)

    def test_rename_does_not_repeat_first_notification(self):
        self.store.observe(snapshot(), {})
        self.store.observe(snapshot(True, True), {})
        renamed = snapshot(True, True)
        renamed.teams[0].name = "New name"
        self.assertEqual(self.store.observe(renamed, {}), 0)

    def test_long_message_does_not_block_other_letters(self):
        self.store.observe(snapshot(), {})
        s = snapshot(True, True)
        s.teams[0].name = "x" * 5000
        s.teams.append(Team("short", "Short team", 2, 1, 5, [Problem("I", "I", True, first=True)]))
        self.assertGreaterEqual(self.store.observe(s, {}), 3)
        rows = self.store.pending()
        self.assertTrue(any("Short team" in text for _, text in rows))
        self.assertTrue(all(len(text.encode("utf-16-le")) // 2 <= 3900 for _, text in rows))

    def test_contest_change_does_not_reset_state(self):
        initial = parse_pcms(XML)
        self.store.observe(initial, {})
        changed = copy.deepcopy(initial)
        changed.contest_id = "Other contest"
        with self.assertRaises(SourceError):
            self.store.observe(changed, {})
        self.assertEqual(self.store.observe(initial, {}), 0)

    def test_formatting_failure_does_not_commit_seen_keys(self):
        self.store.observe(snapshot(), {})
        with patch("bot.format_alert", side_effect=ValueError("format failed")):
            with self.assertRaises(ValueError):
                self.store.observe(snapshot(True, True), {})
        self.assertEqual(self.store.observe(snapshot(True, True), {}), 1)

    def test_restart_keeps_pending_delivery_and_current_firsts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.sqlite3")
            first = Store(path, "source1")
            first.observe(snapshot(), {})
            first.observe(snapshot(True, True), {})
            first.close()
            restarted = Store(path, "source1")
            try:
                self.assertEqual(len(restarted.pending()), 1)
                self.assertEqual(restarted.observe(snapshot(True, True), {}), 0)
                restarted.ack([restarted.pending()[0][0]])
                self.assertEqual(restarted.pending(), [])
            finally:
                restarted.close()
            with self.assertRaises(ValueError):
                Store(path, "another-contest")


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_monitor_adds_number_from_cli_directory_to_notification(self):
        delivered = asyncio.Event()
        texts = []

        class FakeSource:
            async def fetch(self):
                result = snapshot(True, True)
                result.teams[0].name = "BSTU: B3ST_M1NDS (Svistunov, Yusufov, Smorodkin)"
                return result

        class Sink:
            async def send(self, text):
                texts.append(text)
                delivered.set()

        directory = TeamDirectory.load(Path(__file__).parent.parent / "data" / "teams-nwrrc-2026.json")
        store = Store(":memory:", "directory-monitor")
        store.observe(snapshot(), {})
        outgoing = asyncio.Event()
        tasks = [asyncio.create_task(monitor(FakeSource(), store,
                 {"poll_interval": .1, "event_min_interval": .1}, asyncio.Event(), outgoing, directory)),
                 asyncio.create_task(sender(store, Sink(), {"min_send_interval": 0}, outgoing))]
        try:
            await asyncio.wait_for(delivered.wait(), 1)
            self.assertTrue(texts[0].endswith("Номер: 408"))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()

    async def test_pcms_source_fetches_xml_and_reuses_unchanged_snapshot(self):
        requests = []

        async def xml(request):
            requests.append(request.path)
            if request.headers.get("If-None-Match"):
                return web.Response(status=304)
            return web.Response(body=XML, content_type="application/xml", headers={"ETag": '"xml1"'})

        app = web.Application()
        app.router.add_get("/standings.xml", xml)
        async with serve(app) as base, aiohttp.ClientSession() as session:
            source = Source({"kind": "pcms", "url": base + "/standings.html"}, HTTP(session))
            first = await source.fetch()
            second = await source.fetch()
            self.assertIs(first, second)
            self.assertEqual(first.teams[0].id, "hse")
            self.assertEqual(requests, ["/standings.xml", "/standings.xml"])

    async def test_conditional_get_and_retry_after(self):
        received = []

        async def cached(request):
            received.append(dict(request.headers))
            if request.headers.get("If-None-Match") == '"v1"':
                return web.Response(status=304)
            return web.json_response({"ok": True}, headers={"Etag": '"v1"'})

        async def limited(request):
            return web.Response(status=429, headers={"Retry-After": "7"})

        app = web.Application()
        app.router.add_get("/cached", cached)
        app.router.add_get("/limited", limited)
        async with serve(app) as base, aiohttp.ClientSession() as session:
            http = HTTP(session)
            self.assertEqual(await http.json(base + "/cached"), {"ok": True})
            self.assertEqual(await http.json(base + "/cached"), {"ok": True})
            self.assertEqual(received[1]["If-None-Match"], '"v1"')
            with self.assertRaises(HTTPFailure) as error:
                await http.get(base + "/limited")
            self.assertEqual(error.exception.retry_after, 7)

    async def test_api_first_extension_without_awards(self):
        async def data(request):
            if request.path == "/teams":
                return web.json_response([{"id": "t", "name": "Team"}])
            if request.path == "/problems":
                return web.json_response([{"id": "p", "label": "E"}])
            if request.path == "/scoreboard":
                return web.json_response(board(True, True))
            return web.Response(status=404)

        app = web.Application()
        app.router.add_get("/{name}", data)
        async with serve(app) as base, aiohttp.ClientSession() as session:
            source = Source({"kind": "icpc-api", "url": base}, HTTP(session))
            self.assertTrue((await source.fetch()).teams[0].problems[0].first)
            self.assertTrue((await source.fetch()).teams[0].problems[0].first)

    async def test_awards_503_does_not_block_scoreboard_first_flag(self):
        class FakeHTTP:
            async def json(self, url):
                if url.endswith("/teams"):
                    return [{"id": "t", "name": "HSE"}]
                if url.endswith("/problems"):
                    return [{"id": "p", "label": "E"}]
                if url.endswith("/scoreboard"):
                    return board(True, True)
                raise HTTPFailure(503)

        source = Source({"kind": "icpc-api", "url": "https://host/contest"}, FakeHTTP())
        self.assertTrue((await source.fetch()).teams[0].problems[0].first)

    async def test_awards_recovers_after_initial_404(self):
        class FakeHTTP:
            calls = 0

            async def json(self, url):
                if url.endswith("/teams"):
                    return [{"id": "t", "name": "HSE"}]
                if url.endswith("/problems"):
                    return [{"id": "p", "label": "E"}]
                if url.endswith("/scoreboard"):
                    result = board(True)
                    del result["rows"][0]["problems"][0]["first_to_solve"]
                    return result
                self.calls += 1
                if self.calls == 1:
                    raise HTTPFailure(404)
                return [{"id": "first-to-solve-p", "team_ids": ["t"]}]

        http = FakeHTTP()
        source = Source({"kind": "icpc-api", "url": "https://host/contest"}, http)
        with self.assertRaises(HTTPFailure):
            await source.fetch()
        await asyncio.sleep(1.01)
        self.assertTrue((await source.fetch()).teams[0].problems[0].first)
        self.assertEqual(http.calls, 2)

    async def test_new_api_ids_refresh_metadata_before_team_filter(self):
        class FakeHTTP:
            teams_calls = 0

            async def json(self, url):
                if url.endswith("/teams"):
                    self.teams_calls += 1
                    return [] if self.teams_calls == 1 else [{"id": "t", "name": "HSE: Red"}]
                if url.endswith("/problems"):
                    return [{"id": "p", "label": "E"}]
                if url.endswith("/scoreboard"):
                    return board(True, True)
                return []

        http = FakeHTTP()
        source = Source({"kind": "icpc-api", "url": "https://host/contest"}, http)
        store = Store(":memory:", "metadata")
        try:
            store.observe(snapshot(), {})
            parsed = await source.fetch()
            self.assertEqual(http.teams_calls, 2)
            self.assertEqual(store.observe(parsed, {"team_regex": "HSE"}), 1)
            self.assertIn("Задача: E\n", store.pending()[0][1])
            self.assertIn("HSE: Red", store.pending()[0][1])
        finally:
            store.close()

    async def test_large_feed_collection_does_not_kill_polling_fallback(self):
        payload = json.dumps({"type": "teams", "id": None, "token": "big",
                              "data": [{"id": str(i), "name": "x" * 200} for i in range(11000)]}).encode() + b"\n"

        async def feed(request):
            return web.Response(body=payload, content_type="application/x-ndjson")

        app = web.Application()
        app.router.add_get("/feed", feed)
        store = Store(":memory:", "large-feed")
        task = None
        try:
            async with serve(app) as base, aiohttp.ClientSession() as session:
                wake = asyncio.Event()
                task = asyncio.create_task(event_feed(HTTP(session), base + "/feed", wake, store))
                await asyncio.wait_for(wake.wait(), 2)
                self.assertFalse(task.done())
                self.assertEqual(store.get("feed_token"), "big")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            store.close()

    async def test_malformed_or_oversized_feed_event_becomes_source_error(self):
        class Content:
            def __init__(self, data):
                self.data = data

            async def iter_chunked(self, size):
                yield self.data

        for data in (b"null\n", b"[1, 2]\n", b"x" * 1025):
            with self.subTest(data=data[:20]), self.assertRaises(SourceError):
                async for _ in ndjson_events(Content(data), max_event_bytes=1024):
                    pass

    async def test_feed_wakes_polling_without_waiting_for_interval(self):
        state = {"solved": False, "first": False}
        initial_read, publish, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        received = []

        async def data(request):
            if request.path == "/teams":
                return web.json_response([{"id": "t", "name": "Team"}])
            if request.path == "/problems":
                return web.json_response([{"id": "p", "label": "E"}])
            if request.path == "/awards":
                return web.json_response([])
            initial_read.set()
            return web.json_response(board(**state))

        async def feed(request):
            response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await response.prepare(request)
            await publish.wait()
            # One NDJSON record split across TCP writes, plus a heartbeat.
            await response.write(b'\n{"type":"judgements","token":')
            await response.write(b'"new-token","data":{}}\n')
            await delivered.wait()
            return response

        class Sink:
            async def send(self, text):
                received.append(text)
                delivered.set()

        app = web.Application()
        app.router.add_get("/feed", feed)
        app.router.add_get("/{name}", data)
        store = Store(":memory:", "integration")
        tasks = []
        try:
            async with serve(app) as base, aiohttp.ClientSession() as session:
                http = HTTP(session)
                source = Source({"kind": "icpc-api", "url": base}, http)
                # Explicit baseline to ensure the update is newer than initialization.
                store.observe(await source.fetch(), {})
                changed, outgoing = asyncio.Event(), asyncio.Event()
                tasks = [asyncio.create_task(monitor(source, store,
                         {"poll_interval": 30, "event_min_interval": .01}, changed, outgoing)),
                         asyncio.create_task(sender(store, Sink(), {"min_send_interval": 0}, outgoing)),
                         asyncio.create_task(event_feed(http, base + "/feed", changed, store))]
                initial_read.clear()
                await asyncio.wait_for(initial_read.wait(), 1)
                await asyncio.sleep(.02)
                state.update(solved=True, first=True)
                publish.set()
                await asyncio.wait_for(delivered.wait(), 1)
                self.assertEqual(len(received), 1)
                self.assertIn("Задача: E\n", received[0])
                self.assertEqual(store.get("feed_token"), "new-token")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            delivered.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()

    async def test_slow_delivery_does_not_stop_monitor(self):
        started, release, third_fetch = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class ChangingSource:
            calls = 0

            async def fetch(self):
                self.calls += 1
                if self.calls >= 3:
                    third_fetch.set()
                return snapshot(True, True)

        class SlowTelegram:
            async def send(self, text):
                started.set()
                await release.wait()

        store = Store(":memory:", "nonblocking")
        store.observe(snapshot(), {})
        outgoing = asyncio.Event()
        tasks = [asyncio.create_task(monitor(ChangingSource(), store,
                 {"poll_interval": .01, "event_min_interval": .01}, asyncio.Event(), outgoing)),
                 asyncio.create_task(sender(store, SlowTelegram(), {}, outgoing))]
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(third_fetch.wait(), 1)
            self.assertFalse(release.is_set())
            self.assertEqual(len(store.pending()), 1)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            store.close()

    async def test_telegram_retryable_errors(self):
        class Response:
            status = 429
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, **kwargs):
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 8}}

        class Session:
            response = Response

            def post(self, *args, **kwargs):
                return self.response()

        session = Session()
        telegram = Telegram(session, "SECRET_TOKEN", {"chat_id": "-1001"})
        with self.assertRaises(HTTPFailure) as error:
            await telegram.send("text")
        self.assertEqual(error.exception.retry_after, 8)
        self.assertNotIn("SECRET_TOKEN", str(error.exception))

        class GatewayError(Response):
            status = 502

            async def json(self, **kwargs):
                raise ValueError("HTML proxy error")

        session.response = GatewayError
        with self.assertRaises(HTTPFailure) as error:
            await telegram.send("text")
        self.assertEqual(error.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
