import asyncio
from contextlib import closing, redirect_stdout
import copy
import io
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web

from bot import (AlertOptions, ColorPalette, Problem, Snapshot, Store, Team,
                 TeamDirectory, build_parser, load_config, load_rooms, main,
                 monitor, sender, Source, HTTP)
from test_bot import serve
from test_submission_time import XML, NAME


DATA = Path(__file__).parent.parent / "data"


def result(*letters):
    # Время засылки отличается от времени снимка и порядка букв в XML.
    problems = [Problem(letter, letter, True, first=True, submission_time_ms=timestamp)
                for letter, timestamp in letters]
    return Snapshot("155:19", [Team("local", "Team", 1, len(problems), 10, problems,
                                  number="201", hall="2")])


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.palette = ColorPalette.load(DATA / "colors.json")
        self.options = AlertOptions(load_rooms(DATA / "rooms.json"), self.palette, ("@one", "@two"))
        self.store = Store(":memory:", "notifications", self.options)
        self.store.observe(Snapshot("0:00", []), {})

    def tearDown(self):
        self.store.close()

    def test_exact_message_with_color_and_tags(self):
        self.store.observe(result(("I", 9300000)), {})
        self.assertEqual(self.store.pending()[0][1],
            "🔴 Обнаружен новый FTS\n\n"
            "Задача: I\nЦвет: синий\nHex: #1E00FE\n"
            "Команда: Team\nНомер: 201\n\n"
            "👀 @one @two")

    def test_disabled_features_and_empty_tags(self):
        store = Store(":memory:", "disabled")
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(result(("A", 1)), {})
            self.assertEqual(store.pending()[0][1],
                "🔴 Обнаружен новый FTS\n\n"
                "Задача: A\nЦвет: —\nHex: —\n"
                "Команда: Team\nНомер: 201")
            self.assertIsNone(store.get("fts_colors"))
        finally:
            store.close()

    def test_hall_is_omitted_with_any_room_mapping(self):
        for hall in ("1", "2", "4", "5", "???"):
            with self.subTest(hall=hall):
                snapshot = result((hall, 1000))
                snapshot.teams[0].hall = hall
                self.store.observe(snapshot, {})
                message = self.store.pending()[-1][1]
                self.assertNotIn("Холл:", message)
                self.assertIn("Номер: 201\n\n👀", message)

    def test_first_three_follow_submission_order_then_random_without_reuse(self):
        letters = [(chr(65 + i), (15 - i) * 1000) for i in range(15)]
        self.assertEqual(self.store.observe(result(*letters), {}), 15)
        assignments = json.loads(self.store.get("fts_colors"))
        self.assertEqual([assignments[letter] for letter in ("O", "N", "M")], [
            {"name": "синий", "hex": "#1E00FE"},
            {"name": "желтый", "hex": "#FEFF01"},
            {"name": "красный", "hex": "#FE0000"},
        ])
        self.assertEqual(len({entry["hex"] for entry in assignments.values()}), 15)
        self.assertEqual({entry["hex"] for entry in assignments.values()}, {c.hex for c in self.palette.colors})
        self.assertEqual(self.store.observe(result(*letters), {}), 0)

    def test_fixed_colors_stay_reserved_before_their_tasks_are_solved(self):
        priority = {"X": "#1E00FE", "Y": "#FEFF01", "Z": "#FE0000"}
        for priority_pins in ({}, {"X": priority["X"]}, priority):
            with self.subTest(priority_pins=priority_pins):
                fixed = {"P": "#EBD1DC", **priority_pins}
                palette = ColorPalette.load(DATA / "colors.json", fixed)
                with closing(Store(":memory:", "fixed", AlertOptions(palette=palette))) as store:
                    early_solves = result(*[(letter, i) for i, letter in enumerate("ABCD", 1)])
                    with patch("bot.random.choice", side_effect=lambda colors: colors[0]) as choose:
                        store.observe(early_solves, {})
                    assigned = json.loads(store.get("fts_colors"))
                    self.assertEqual(set(assigned), set("ABCD"))
                    automatic = [assigned[pid]["hex"] for pid in "ABCD"]
                    remaining_priority = [code for pid, code in priority.items() if pid not in priority_pins]
                    self.assertEqual(automatic[:len(remaining_priority)], remaining_priority)
                    self.assertEqual(choose.call_count, 4 - len(remaining_priority))
                    for call in choose.call_args_list:
                        self.assertTrue(set(fixed.values()).isdisjoint(color.hex for color in call.args[0]))
                    store.observe(result(*[(pid, i) for i, pid in enumerate(fixed, 10)]), {})
                    assigned = json.loads(store.get("fts_colors"))
                    self.assertEqual({pid: assigned[pid]["hex"] for pid in fixed}, fixed)
                    self.assertEqual(len({color["hex"] for color in assigned.values()}), len(assigned))

    def test_exact_milliseconds_determine_priority_even_in_same_second(self):
        self.store.observe(result(("A", 1999), ("Z", 1001), ("B", 1500)), {})
        assignments = json.loads(self.store.get("fts_colors"))
        self.assertEqual([assignments[letter]["name"] for letter in ("Z", "B", "A")],
                         ["синий", "желтый", "красный"])

    def test_initial_history_gets_colors_without_alerts_and_filter_keeps_global_order(self):
        store = Store(":memory:", "history", self.options)
        try:
            self.assertEqual(store.observe(result(("C", 300), ("A", 100), ("B", 200)), {}), 0)
            self.assertEqual(store.pending(), [])
            assignments = json.loads(store.get("fts_colors"))
            self.assertEqual([assignments[x]["name"] for x in "ABC"], ["синий", "желтый", "красный"])
            self.assertEqual(store.observe(result(("D", 400)), {"team_regex": "Other"}), 0)
            self.assertEqual(len(json.loads(store.get("fts_colors"))), 4)
            self.assertEqual(store.observe(result(("D", 400)), {}), 0)
        finally:
            store.close()

    def test_restart_preserves_random_colors_seen_letters_and_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            store = Store(path, "restart", self.options)
            store.observe(Snapshot("0:00", []), {})
            store.observe(result(*[(letter, i * 1000) for i, letter in enumerate("ABCDE")]), {})
            original, queued = store.get("fts_colors"), store.pending()
            store.close()
            with patch("bot.random.choice", side_effect=AssertionError("must not reroll")):
                store = Store(path, "restart", self.options)
                try:
                    self.assertEqual(store.observe(result(("E", 4000)), {}), 0)
                    self.assertEqual(store.get("fts_colors"), original)
                    self.assertEqual(store.pending(), queued)
                finally:
                    store.close()

    def test_restart_rejects_fixed_color_conflicts_and_preserves_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            with closing(Store(path, "fixed-conflicts", self.options)) as store:
                store.observe(Snapshot("0:00", []), {})
                store.observe(result(("A", 100)), {})
                with store.db:
                    assignments = json.loads(store.get("fts_colors"))
                    assignments["B"] = {"name": "РОЗОВЫЙ", "hex": "#123456"}
                    store.set("fts_colors", json.dumps(assignments))
                original, queued = store.get("fts_colors"), store.pending()

            cases = (({"A": "#FEFF01"}, r"A.*#FEFF01.*#1E00FE"),
                     ({"C": "#1E00FE"}, r"C.*#1E00FE.*A"),
                     ({"C": "#EBD1DC"}, r"C.*#EBD1DC.*B.*#123456"))
            for fixed, error in cases:
                with self.subTest(fixed=fixed):
                    palette = ColorPalette.load(DATA / "colors.json", fixed)
                    with self.assertRaisesRegex(ValueError, error):
                        with closing(Store(path, "fixed-conflicts", AlertOptions(palette=palette))):
                            pass

            palette = ColorPalette.load(DATA / "colors.json", {"A": "#1E00FE"})
            with closing(Store(path, "fixed-conflicts", AlertOptions(palette=palette))) as store:
                self.assertEqual(store.get("fts_colors"), original)
                self.assertEqual(store.observe(result(("A", 100)), {}), 0)
                self.assertEqual(json.loads(store.get("fts_colors")), json.loads(original))
                self.assertEqual(store.pending(), queued)

    def test_fixed_color_fills_previous_empty_assignment_without_resending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            with closing(Store(path, "fixed-empty", self.options)) as store:
                store.observe(result(*[(str(i), i) for i in range(len(self.palette.colors))]), {})
                with self.assertLogs("icpc-notify", level="WARNING"):
                    store.observe(result(("Z", 20)), {})
                self.assertIsNone(json.loads(store.get("fts_colors"))["Z"])
                queued = store.pending()

            palette = ColorPalette.load(DATA / "colors.json", {"Z": "#8A4F12"})
            with closing(Store(path, "fixed-empty", AlertOptions(palette=palette))) as store:
                self.assertEqual(store.observe(result(("Z", 20)), {}), 0)
                self.assertEqual(store.pending(), queued)
                self.assertEqual(json.loads(store.get("fts_colors"))["Z"], {"name": None, "hex": "#8A4F12"})

    def test_enabling_colors_for_existing_contest_does_not_resend_fts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            store = Store(path, "enable-later")
            store.observe(result(("B", 200), ("A", 100)), {})
            store.close()
            store = Store(path, "enable-later", self.options)
            try:
                self.assertEqual(store.observe(result(("B", 200), ("A", 100)), {}), 0)
                self.assertEqual(store.pending(), [])
                store.observe(result(("C", 300)), {})
                self.assertIn("Цвет: красный\nHex: #FE0000", store.pending()[0][1])
            finally:
                store.close()

    def test_palette_exhaustion_never_reuses_color_or_loses_alert(self):
        self.store.observe(result(*[(str(i), i) for i in range(15)]), {})
        with self.assertLogs("icpc-notify", level="WARNING") as logs:
            self.assertEqual(self.store.observe(result(("overflow", 20)), {}), 1)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Цвет: —\nHex: —", self.store.pending()[-1][1])
        self.assertIsNone(json.loads(self.store.get("fts_colors"))["overflow"])
        self.assertEqual(self.store.observe(result(("overflow", 20)), {}), 0)

    def test_failure_rolls_back_colors_seen_and_outbox_together(self):
        before = (self.store.get("fts_seen"), self.store.get("fts_colors"), self.store.pending())
        with patch("bot.format_alert", side_effect=ValueError("failed")):
            with self.assertRaises(ValueError):
                self.store.observe(result(("A", 100)), {})
        self.assertEqual((self.store.get("fts_seen"), self.store.get("fts_colors"), self.store.pending()), before)
        self.store.observe(result(("A", 100)), {})
        self.assertIn("Цвет: синий\n", self.store.pending()[0][1])

    def test_database_failure_rolls_back_inserted_queue_and_seen_before_color_write(self):
        before = (self.store.get("fts_seen"), self.store.get("fts_colors"), self.store.pending())
        original_set = self.store.set
        def fail_on_colors(key, value):
            if key == "fts_colors":
                raise sqlite3.OperationalError("test write failure")
            original_set(key, value)
        with patch.object(self.store, "set", side_effect=fail_on_colors):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.observe(result(("A", 100)), {})
        self.assertEqual((self.store.get("fts_seen"), self.store.get("fts_colors"), self.store.pending()), before)
        self.store.observe(result(("A", 100)), {})
        self.assertIn("Цвет: синий\n", self.store.pending()[0][1])

    def test_exact_tie_has_one_color_and_aligned_team_numbers(self):
        current = result(("A", 100))
        second = copy.deepcopy(current.teams[0])
        second.id, second.name, second.number, second.hall = "other", "Other", "501", "5"
        current.teams.append(second)
        self.assertEqual(self.store.observe(current, {}), 1)
        self.assertIn("Команда: Team; Other\nНомер: 201; 501\n\n👀",
                      self.store.pending()[0][1])
        self.assertEqual(len(json.loads(self.store.get("fts_colors"))), 1)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.path = self.root / "config.toml"

    def config(self, extra=""):
        self.path.write_text('[source]\nurl="https://example.org/standings.xml"\n' + extra)
        return load_config(self.path)

    def test_optional_features_default_false_without_any_files(self):
        settings = self.config()
        self.assertIsNone(settings.alerts.rooms)
        self.assertIsNone(settings.alerts.palette)
        self.assertEqual(settings.alerts.tags, ())
        self.assertIsNone(settings.teams_json)

    def test_expected_pcms_problem_ids_are_unique_nonempty_letters(self):
        settings = self.config('expected_problem_ids=["B", "A"]\n')
        self.assertEqual(settings.source["expected_problem_ids"], frozenset({"A", "B"}))
        for value in ('[]', '["A", "A"]', '[1]', '[""]', '"A"'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, r"source\.expected_problem_ids"):
                self.config(f'expected_problem_ids={value}\n')
        with self.assertRaisesRegex(ValueError, r"source\.expected_problem_ids"):
            self.config('kind="icpc-api"\nexpected_problem_ids=["A"]\n')

    def test_pcms_number_prefixes_match_exact_directory_numbers(self):
        settings = self.config('[teams]\npcms_number_prefixes=["contest.main.spb", "contest.prev.spb"]\n')
        directory = TeamDirectory({"100": {"name": "Published name"}, "101": {"name": "Other"}},
                                  settings.pcms_number_prefixes)
        for phase in ("prev", "main"):
            with self.subTest(phase=phase):
                local = Team(f"contest.{phase}.spb100", "Abbreviated name", 2, 0, 0, [])
                remote = Team(f"contest.{phase}.nsk100", "Published name", 1, 0, 0, [])
                unknown = Team(f"contest.{phase}.spb999", "Unknown team", 3, 0, 0, [])
                self.assertEqual(directory.apply(Snapshot("0:00", [remote, local, unknown])), 1)
                self.assertEqual((local.number, local.hall), ("100", "1"))
                self.assertEqual([remote.number, unknown.number], ["???", "???"])

    def test_pcms_number_prefixes_do_not_assign_duplicate_seats(self):
        directory = TeamDirectory({"100": {"name": "One"}, "101": {"name": "Two"}},
                                  ("contest.main.spb", "contest.prev.spb"))
        a = Team("contest.main.spb100", "One", 1, 0, 0, [])
        b = Team("contest.prev.spb100", "Two", 2, 0, 0, [])
        self.assertEqual(directory.apply(Snapshot("0:00", [a, b])), 0)
        self.assertEqual([a.number, b.number], ["???", "???"])

    def test_each_enabled_feature_requires_file_and_rejects_missing_file(self):
        for feature in ("rooms", "colors"):
            with self.subTest(feature=feature):
                with self.assertRaisesRegex(ValueError, feature + r"\.file"):
                    self.config(f'[{feature}]\nenabled=true\n')
                with self.assertRaises(FileNotFoundError):
                    self.config(f'[{feature}]\nenabled=true\nfile="missing.json"\n')

    def test_disabled_feature_does_not_read_its_optional_file(self):
        settings = self.config('[rooms]\nfile="missing.json"\n[colors]\nfile="missing.json"\n')
        self.assertIsNone(settings.alerts.rooms)
        self.assertIsNone(settings.alerts.palette)

    def test_relative_paths_are_resolved_from_config_directory(self):
        (self.root / "rooms.json").write_bytes((DATA / "rooms.json").read_bytes())
        (self.root / "colors.json").write_bytes((DATA / "colors.json").read_bytes())
        settings = self.config('[rooms]\nenabled=true\nfile="rooms.json"\n'
                               '[colors]\nenabled=true\nfile="colors.json"\n'
                               '[teams]\nfile="teams.json"\n[monitor]\nstate_db="state/test.db"\n')
        self.assertEqual(settings.alerts.rooms["2"], "2403 (альфа)")
        self.assertEqual(len(settings.alerts.palette.colors), 15)
        self.assertEqual(settings.teams_json, self.root / "teams.json")
        self.assertEqual(Path(settings.monitor["state_db"]), self.root / "state/test.db")

    def test_fixed_colors_from_config_set_alert_hex_and_palette_name(self):
        (self.root / "colors.json").write_bytes((DATA / "colors.json").read_bytes())
        settings = self.config('[colors]\nenabled=true\nfile="colors.json"\n'
                               '[colors.fixed]\n"problem-1"="#8a4f12"\nD="#1e00fe"\n')
        with closing(Store(":memory:", "fixed-config", settings.alerts)) as store:
            store.observe(Snapshot("0:00", []), {})
            snapshot = result(("problem-1", 100), ("A", 200), ("D", 300))
            snapshot.teams[0].problems[0].label = "F"
            self.assertEqual(store.observe(snapshot, {}), 3)
            messages = [row[1] for row in store.pending()]
            self.assertIn("Задача: F\nЦвет: —\nHex: #8A4F12", messages[0])
            self.assertIn("Задача: A\nЦвет: желтый\nHex: #FEFF01", messages[1])
            self.assertIn("Задача: D\nЦвет: синий\nHex: #1E00FE", messages[2])

    def test_invalid_fixed_color_config_is_rejected(self):
        for extra in ('[colors]\nfixed=[]', '[colors.fixed]\nA=123',
                      '[colors.fixed]\nA="#123"', '[colors.fixed]\n""="#123ABC"',
                      '[colors.fixed]\nA="#123abc"\nB="#123ABC"'):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, r"colors\.fixed"):
                self.config(extra)

    def test_tags_have_no_separate_flag_and_keep_order_without_duplicates(self):
        settings = self.config('[notifications]\ntags=["@one", "@two", "@one"]\n')
        self.assertEqual(settings.alerts.tags, ("@one", "@two"))
        for bad in ('tags="@one"', 'tags=["one"]', 'tags=[1]', 'tags=["@a b"]', 'enabled=true'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.config('[notifications]\n' + bad)

    def test_unknown_keys_legacy_templates_and_wrong_types_fail_fast(self):
        cases = ('[monitor]\nmessage_template="old"', '[rooms]\nenabled="false"',
                 '[colors]\nenabled=1', '[monitor]\nnotify_existing="false"',
                 '[monitor]\npoll_interval=true', '[monitor]\nheartbeat_interval=nan',
                 '[monitor]\nteam_regex="["', '[telegram]\nmessage_thread_id=0',
                 '[telegram]\nmin_send_interval=-1', '[room]\nenabled=true')
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.config(case)

    def test_supplied_example_loads_with_defaults_and_both_options_enabled(self):
        source = (DATA.parent / "config.example.toml").read_text()
        for enabled in (False, True):
            text = source.replace('file = "data/', f'file = "{DATA}/')
            if enabled:
                text = text.replace("enabled = false", "enabled = true")
            self.path.write_text(text)
            settings = load_config(self.path)
            self.assertEqual(settings.alerts.rooms is not None, enabled)
            self.assertEqual(settings.alerts.palette is not None, enabled)

    def test_bad_palette_rejected_and_hexes_normalized(self):
        good = json.loads((DATA / "colors.json").read_text())
        cases = []
        for change in ("bad_hex", "duplicate_name", "duplicate_hex", "unknown_priority", "duplicate_priority", "empty"):
            bad = copy.deepcopy(good)
            if change == "bad_hex": bad["colors"][0]["hex"] = "blue"
            if change == "duplicate_name": bad["colors"][1]["name"] = "СИНИЙ"
            if change == "duplicate_hex": bad["colors"][1]["hex"] = bad["colors"][0]["hex"].lower()
            if change == "unknown_priority": bad["priority"] = ["unknown"]
            if change == "duplicate_priority": bad["priority"] = ["синий", "синий"]
            if change == "empty": bad["colors"] = []
            cases.append(bad)
        filename = self.root / "palette.json"
        for bad in cases:
            filename.write_text(json.dumps(bad))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ColorPalette.load(filename)
        good["colors"][1]["hex"] = "#ebd1dc"
        filename.write_text(json.dumps(good))
        self.assertEqual(ColorPalette.load(filename).colors[1].hex, "#EBD1DC")

    def test_duplicate_json_keys_and_invalid_room_mapping_fail(self):
        filename = self.root / "rooms.json"
        for bad in ('{"2":"A","2":"B"}', '{"x":"2403"}', '{"2":2403}', '{"2":""}', '[]', '{broken'):
            filename.write_text(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_rooms(filename)


class NotificationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_adding_a_chat_keeps_separate_delivery_progress_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.db")
            primary = Store(path, "primary")
            try:
                primary.observe(Snapshot("0:00", []), {})
                primary.observe(result(("A", 1000)), {})
            finally:
                primary.close()

            extra = "-1002"
            store = Store(path, "primary", extra_chat_ids=[extra])
            try:
                self.assertFalse(store.pending(destination=extra))
                self.assertEqual(store.observe(result(("A", 1000), ("B", 2000)), {}), 1)
                self.assertEqual(store.pending()[1][1], store.pending(destination=extra)[0][1])
                delivered = asyncio.Event()
                class Sink:
                    async def send(self, text):
                        delivered.set()
                task = asyncio.create_task(sender(store, Sink(), {}, asyncio.Event(), destination=extra))
                try:
                    await asyncio.wait_for(delivered.wait(), 1)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            finally:
                store.close()
            reopened = Store(path, "primary", extra_chat_ids=[extra])
            try:
                self.assertEqual(len(reopened.pending()), 2)
                self.assertFalse(reopened.pending(destination=extra))
                self.assertEqual(reopened.pending_count(), 2)
            finally:
                reopened.close()

    async def test_check_connects_to_configured_ip_with_original_host(self):
        hosts = []

        async def standings(request):
            hosts.append(request.host)
            return web.Response(text=XML, content_type="application/xml")

        app = web.Application()
        app.router.add_get("/standings.xml", standings)
        with tempfile.TemporaryDirectory() as tmp:
            async with serve(app) as base:
                source_url = base.replace("127.0.0.1", "standings.invalid")
                path = Path(tmp) / "config.toml"
                path.write_text(f'[source]\nurl="{source_url}/standings.xml"\nconnect_ip="127.0.0.1"\n')
                with redirect_stdout(io.StringIO()):
                    await main(build_parser().parse_args(["--config", str(path), "--check"]))
                self.assertEqual(hosts, [source_url.removeprefix("http://")])

    async def test_new_config_xml_directory_room_color_and_delivery(self):
        app = web.Application()
        async def standings(request):
            return web.Response(text=XML, content_type="application/xml")
        app.router.add_get("/standings.xml", standings)
        delivered = asyncio.Event()
        messages = []

        class Sink:
            async def send(self, text):
                messages.append(text)
                delivered.set()

        with tempfile.TemporaryDirectory() as tmp, self.subTest():
            root = Path(tmp)
            (root / "teams.json").write_text(json.dumps({"201": {"name": NAME}}))
            async with serve(app) as base, aiohttp.ClientSession() as session:
                path = root / "config.toml"
                path.write_text(f'[source]\nurl="{base}/standings.xml"\n'
                                '[teams]\nfile="teams.json"\n'
                                f'[rooms]\nenabled=true\nfile="{DATA / "rooms.json"}"\n'
                                f'[colors]\nenabled=true\nfile="{DATA / "colors.json"}"\n'
                                '[notifications]\ntags=["@helper"]\n')
                config = load_config(path)
                output = io.StringIO()
                with redirect_stdout(output):
                    await main(build_parser().parse_args(["--config", str(path), "--check"]))
                checked = json.loads(output.getvalue())
                self.assertEqual(checked["version"], "2.0.1")
                self.assertTrue(checked["rooms_enabled"])
                self.assertTrue(checked["colors_enabled"])
                self.assertEqual(checked["sample"]["number"], "201")
                self.assertFalse((root / "state").exists())
                store = Store(":memory:", "integration", config.alerts)
                store.observe(Snapshot("0:00", []), config.monitor)
                outgoing = asyncio.Event()
                directory = TeamDirectory.load(config.teams_json)
                tasks = [asyncio.create_task(monitor(Source(config.source, HTTP(session)), store,
                         config.monitor, asyncio.Event(), outgoing, directory)),
                         asyncio.create_task(sender(store, Sink(), {"min_send_interval": 0}, outgoing))]
                try:
                    await asyncio.wait_for(delivered.wait(), 2)
                    self.assertIn("Задача: I\nЦвет: синий\nHex: #1E00FE", messages[0])
                    self.assertIn("Номер: 201\n\n👀 @helper", messages[0])
                    self.assertEqual(store.pending(), [])
                finally:
                    for task in tasks: task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    store.close()


if __name__ == "__main__":
    unittest.main()
