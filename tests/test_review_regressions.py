import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bot import (AlertOptions, ColorPalette, HTTPFailure, MonitorHealth, Problem,
                 Snapshot, Source, SourceError, Store, Team, TeamDirectory, Telegram,
                 event_feed, heartbeat, load_config, monitor, ndjson_events, parse_api, retry_delay)
from test_health import capture_heartbeat


DATA = Path(__file__).parent.parent / "data"


def snapshot(start="1000", timestamp=100000, first=False, contest="Real", name="Remote"):
    return Snapshot("1:40", [Team("t", name, 1, int(first), 1,
                    [Problem("A", "A", first, first=first, submission_time_ms=80000 if first else None)])],
                    contest, timestamp, start)


class ReviewStateTests(unittest.TestCase):
    def test_old_epoch_after_start_correction_is_stale_even_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            filename = str(Path(tmp) / "state.db")
            store = Store(filename, "epochs")
            store.observe(snapshot(), {})
            store.observe(snapshot("2000", 99000), {})
            store.close()
            store = Store(filename, "epochs")
            try:
                stale = snapshot("1000", 90000, first=True)
                self.assertTrue(store.is_stale(stale))
                self.assertEqual(store.observe(stale, {}), 0)
                self.assertEqual(store.pending(), [])
                self.assertEqual(json.loads(store.get("source_clock")), {"start": "2000", "time_ms": 99000})
                same_publication = snapshot("1000", 100000, first=True)
                self.assertTrue(store.is_stale(same_publication))
                self.assertEqual(store.observe(same_publication, {}), 0)
                # A genuine fresh correction back to the original start is still allowed.
                fresh = snapshot("1000", 100001, first=True)
                self.assertFalse(store.is_stale(fresh))
                self.assertEqual(store.observe(fresh, {}), 1)
            finally:
                store.close()

    def test_iso_start_correction_uses_publication_time(self):
        store = Store(":memory:", "iso")
        try:
            store.observe(snapshot("2026-11-14T10:00:00+03:00", 120000), {})
            store.observe(snapshot("2026-11-14T10:01:00+03:00", 60000), {})
            self.assertTrue(store.is_stale(snapshot("2026-11-14T10:00:00+03:00", 100000, first=True)))
        finally:
            store.close()

    def test_equivalent_closed_epoch_spellings_cannot_bypass_guard(self):
        pairs = (("2026-11-14T10:00:00Z", "2026-11-14T10:01:00Z", "2026-11-14T12:00:00+02:00"),
                 ("0001000", "61000", "1000"))
        for old, new, equivalent_old in pairs:
            with self.subTest(old=old):
                store = Store(":memory:", "equivalent")
                try:
                    store.observe(snapshot(old, 120000), {})
                    store.observe(snapshot(new, 60000), {})
                    cached = snapshot(equivalent_old, 120000, first=True)
                    self.assertTrue(store.is_stale(cached))
                    self.assertEqual(store.observe(cached, {}), 0)
                    self.assertEqual(store.pending(), [])
                finally:
                    store.close()

    def test_equivalent_current_epoch_allows_same_clock_updates(self):
        store = Store(":memory:", "same-epoch")
        try:
            store.observe(snapshot("2026-11-14T10:00:00Z", 120000), {})
            self.assertEqual(store.observe(snapshot("2026-11-14T10:00:00+00:00", 120000, first=True), {}), 1)
            self.assertEqual(json.loads(store.get("source_closed_epochs")), [])
        finally:
            store.close()

    def test_closed_uncomparable_epochs_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            filename = str(Path(tmp) / "state.db")
            store = Store(filename, "opaque")
            store.observe(snapshot("old", 200000), {})
            store.observe(snapshot("new", 190000), {})
            store.close()
            store = Store(filename, "opaque")
            try:
                self.assertTrue(store.is_stale(snapshot("old", 195000, first=True)))
            finally:
                store.close()

    def test_missing_priority_gets_required_first_three(self):
        data = json.loads((DATA / "colors.json").read_text())
        data.pop("priority")
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "colors.json"
            filename.write_text(json.dumps(data))
            palette = ColorPalette.load(filename)
        assignments = {}
        with patch("bot.random.choice", side_effect=AssertionError("priority must not be random")):
            for expected in ("#1E00FE", "#FEFF01", "#FE0000"):
                color = palette.next_color(assignments)
                self.assertEqual(color.hex, expected)
                assignments[str(len(assignments))] = {"name": color.name, "hex": color.hex}

    def test_incomplete_palette_and_conflicting_priority_are_rejected(self):
        original = json.loads((DATA / "colors.json").read_text())
        incomplete = {"colors": [{"name": "розовый", "hex": "#EBD1DC"}]}
        wrong_order = copy.deepcopy(original)
        wrong_order["priority"] = ["красный", "желтый", "синий"]
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "colors.json"
            for data in (incomplete, wrong_order):
                filename.write_text(json.dumps(data))
                with self.subTest(data=data), self.assertRaises(ValueError):
                    ColorPalette.load(filename)

    def test_palette_edit_cannot_reuse_assigned_name_with_new_hex(self):
        data = json.loads((DATA / "colors.json").read_text())
        for color in data["colors"]:
            if color["name"] == "розовый":
                color["hex"] = "#E78EA6"
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / "colors.json"
            filename.write_text(json.dumps(data))
            palette = ColorPalette.load(filename)
        assignments = {str(i): {"name": name, "hex": code} for i, (name, code) in enumerate([
            ("синий", "#1F51C6"), ("желтый", "#F2DF3C"), ("красный", "#94161B"), ("РОЗОВЫЙ", "#E78EA5")])}
        def prefer_pink(colors):
            return next((color for color in colors if color.name == "розовый"), colors[0])
        with patch("bot.random.choice", side_effect=prefer_pink):
            self.assertNotEqual(palette.next_color(assignments).name, "розовый")

    def test_invalid_url_ports_are_configuration_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            for port in ("abc", "99999", "0"):
                path.write_text(f'[source]\nurl="https://example.org:{port}/standings.xml"\n')
                with self.subTest(port=port), self.assertRaises(ValueError):
                    load_config(path)

    def test_conflicting_official_winners_defer_api_snapshot(self):
        def row(tid, when, first):
            return {"team_id": tid, "rank": 1, "score": {"num_solved": 1, "total_time": when},
                    "problems": [{"problem_id": "A", "solved": True, "time": when,
                                  "num_judged": 1, "first_to_solve": first}]}
        board = {"rows": [row("old", 20, False), row("new", 10, True)]}
        teams = {tid: {"name": tid} for tid in ("old", "new")}
        with self.assertRaisesRegex(SourceError, "противоречат"):
            parse_api(board, teams, {"A": {"label": "A"}},
                      [{"id": "first-to-solve-A", "team_ids": ["old"]}])
        board["rows"][0]["problems"][0]["first_to_solve"] = True
        with self.assertRaisesRegex(SourceError, "разные времена"):
            parse_api(board, teams, {"A": {"label": "A"}}, [])
        board["rows"][0]["problems"][0]["time"] = 10
        agreed = parse_api(board, teams, {"A": {"label": "A"}},
                           [{"id": "first-to-solve-A", "team_ids": ["old", "new"]}])
        self.assertEqual(sum(p.first for team in agreed.teams for p in team.problems), 2)

    def test_partial_extensions_do_not_hide_explicit_award_conflicts(self):
        rows = []
        for tid, flag in (("old", False), ("new", True), ("third", None)):
            problem = {"problem_id": "A", "solved": True, "time": 10, "num_judged": 1}
            if flag is not None:
                problem["first_to_solve"] = flag
            rows.append({"team_id": tid, "rank": 1, "score": {"num_solved": 1, "total_time": 10}, "problems": [problem]})
        teams = {row["team_id"]: {"name": row["team_id"]} for row in rows}
        with self.assertRaisesRegex(SourceError, "противоречат"):
            parse_api({"rows": rows}, teams, {"A": {"label": "A"}},
                      [{"id": "first-to-solve-A", "team_ids": ["old"]}])

    def test_nonfinite_api_clock_is_source_error(self):
        for value in ("0:inf", "0:nan", "0:1e999"):
            with self.subTest(value=value), self.assertRaises(SourceError):
                parse_api({"contest_time": value, "rows": []}, {}, {}, [])

    def test_nonfinite_retry_after_never_creates_infinite_backoff(self):
        for value in ("Infinity", "inf", "1e999", "NaN", "-Infinity"):
            with self.subTest(value=value):
                self.assertEqual(retry_delay(value), 0)
        self.assertEqual(retry_delay("15"), 15)


class Chunks:
    def __init__(self, data): self.data = data
    async def iter_chunked(self, size):
        yield self.data


class ReviewAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_other_contest_never_mutates_directory_bindings(self):
        returned = asyncio.Event()
        wait = asyncio.Event()
        class Sequence:
            count = 0
            async def fetch(self):
                self.count += 1
                if self.count == 1:
                    return snapshot(contest="Foreign", name="Known")
                if self.count == 2:
                    returned.set()
                    return snapshot(timestamp=100001)
                await wait.wait()
                return snapshot(timestamp=100002)
        store = Store(":memory:", "directory")
        store.observe(snapshot(), {})
        directory = TeamDirectory({"501": {"name": "Known"}})
        health = MonitorHealth()
        task = asyncio.create_task(monitor(Sequence(), store, {"poll_interval": .01, "event_min_interval": .01},
                                   asyncio.Event(), asyncio.Event(), directory, health))
        try:
            await asyncio.wait_for(returned.wait(), 3)
            self.assertEqual(health.snapshot.teams[0].number, "???")
            self.assertEqual(health.snapshot.teams[0].hall, "???")
            self.assertEqual(directory.bindings, {})
            self.assertEqual(json.loads(store.get("team_locations")), {})
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            store.close()

    async def test_bad_scoreboard_shapes_raise_source_error(self):
        for bad in ([], {"rows": [None]}, {"rows": [{"problems": None, "score": {}}]},
                    {"rows": [{"team_id": "t", "rank": 1, "score": {"num_solved": 0, "total_time": 0}, "problems": [[]]}]}):
            class FakeHTTP:
                async def json(self, url):
                    if url.endswith("teams"): return [{"id": "t", "name": "T"}]
                    if url.endswith("problems"): return [{"id": "A", "label": "A"}]
                    if url.endswith("awards"): return []
                    return bad
            with self.subTest(bad=bad), self.assertRaises(SourceError):
                await Source({"kind": "icpc-api", "url": "https://example.org/contest"}, FakeHTTP()).fetch()

    async def test_bad_event_types_and_tokens_are_source_errors(self):
        for bad in (b'{"type":[],"token":"a"}\n', b'{"type":{},"token":"a"}\n', b'{"type":"state","token":[]}\n'):
            with self.subTest(bad=bad), self.assertRaises(SourceError):
                async for _ in ndjson_events(Chunks(bad)): pass

    async def test_malformed_feed_does_not_stop_polling_or_heartbeat(self):
        class Response:
            status, headers = 200, {}
            content = Chunks(b'{"type":[],"token":"a"}\n')
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        class Session:
            def get(self, *args, **kwargs): return Response()
        class HTTP:
            session = Session()
        class Idle:
            async def fetch(self): return snapshot()
        store = Store(":memory:", "feed-survival")
        health = MonitorHealth()
        async def group():
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(event_feed(HTTP(), "https://example.org/feed", asyncio.Event(), store))
                tasks.create_task(monitor(Idle(), store, {"poll_interval": .01, "event_min_interval": .01},
                                  asyncio.Event(), asyncio.Event(), health=health))
                tasks.create_task(heartbeat(health, store, .02))
        with capture_heartbeat() as logs:
            task = asyncio.create_task(group())
            try:
                await asyncio.wait_for(logs.two_heartbeats.wait(), 1)
                self.assertFalse(task.done())
                self.assertGreater(health.polls, 1)
                self.assertTrue(any("Event feed: SourceError" in line for line in logs.records))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                store.close()

    async def test_telegram_non_object_json_preserves_http_status(self):
        class Response:
            headers = {}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def json(self, **kwargs): return []
        class Session:
            def __init__(self, status):
                self.response = Response()
                self.response.status = status
            def post(self, *args, **kwargs): return self.response
        for status in (502, 429, 403):
            telegram = Telegram(Session(status), "FAKE", {"chat_id": "1"})
            with self.subTest(status=status), self.assertRaises(HTTPFailure) as caught:
                await telegram.send("message")
            self.assertEqual(caught.exception.status, status)
        with self.assertRaises(SourceError):
            await Telegram(Session(200), "FAKE", {"chat_id": "1"}).send("message")


if __name__ == "__main__":
    unittest.main()
