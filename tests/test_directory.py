import json
from pathlib import Path
import tempfile
import unittest

from bot import Problem, Snapshot, Store, Team, TeamDirectory, build_parser


def team(name, tid="spb408"):
    return Team(tid, name, 1, 1, 10, [Problem("A", "A", True, first=True)])


class DirectoryTests(unittest.TestCase):
    def test_active_directory_overrides_conflicting_saved_owner_even_if_absent(self):
        store = Store(":memory:", "owner-correction")
        try:
            old = Snapshot("1:00", [team("A", "a")])
            TeamDirectory({"408": {"name": "A"}}).apply(old)
            store.observe(old, {})
            directory = TeamDirectory({"408": {"name": "B", "pcms_id": "b"}})
            directory.restore(json.loads(store.get("team_locations")))
            absent = Snapshot("2:00", [team("A", "a")])
            directory.apply(absent); store.observe(absent, {})
            self.assertEqual(absent.teams[0].hall, "???")
            self.assertNotIn("a", json.loads(store.get("team_locations")))
            current = Snapshot("3:00", [team("A", "a"), team("B", "b")])
            directory.apply(current); store.observe(current, {})
            self.assertEqual([(t.id, t.number, t.hall) for t in current.teams],
                             [("a", "???", "???"), ("b", "408", "4")])
        finally:
            store.close()

    def test_saved_hall_is_restored_without_active_json(self):
        store = Store(":memory:", "no-directory")
        try:
            old = Snapshot("1:00", [team("A", "a")])
            TeamDirectory({"408": {"name": "A"}}).apply(old)
            store.observe(old, {})
            current = Snapshot("2:00", [team("Renamed", "a")])
            store.observe(current, {})
            self.assertEqual(current.teams[0].hall, "4")
        finally:
            store.close()

    def test_full_match_reserves_entry_before_short_match(self):
        for reverse in (False, True):
            directory = TeamDirectory({"408": {"name": "BSTU: Team (One, Two, Three)"}})
            members = [team("BSTU: Team", "remote"), team("BSTU: Team (One, Two, Three)", "local")]
            s = Snapshot("1:00", list(reversed(members)) if reverse else members)
            self.assertEqual(directory.apply(s), 1)
            self.assertEqual({t.id: t.hall for t in s.teams}, {"local": "4", "remote": "???"})

    def test_duplicate_xml_names_are_ambiguous(self):
        for name in ("BSTU: Team", "BSTU: Team (One, Two, Three)"):
            directory = TeamDirectory({"408": {"name": "BSTU: Team (One, Two, Three)"}})
            s = Snapshot("1:00", [team(name, "a"), team(name, "b")])
            self.assertEqual(directory.apply(s), 0)
            self.assertTrue(all(t.hall == "???" for t in s.teams))

    def test_explicit_id_is_reserved_when_owner_absent(self):
        directory = TeamDirectory({"408": {"name": "Local", "pcms_id": "spb408"}})
        s = Snapshot("1:00", [team("Local", "remote")])
        self.assertEqual(directory.apply(s), 0)

    def test_learned_id_survives_rename_restart_without_repeat_fts(self):
        data = {"408": {"name": "Original (One, Two, Three)"}}
        directory = TeamDirectory(data)
        store = Store(":memory:", "rename")
        try:
            store.observe(Snapshot("0:00", []), {})
            first = Snapshot("1:00", [team("Original (One, Two, Three)")])
            directory.apply(first); store.observe(first, {})
            renamed = Snapshot("2:00", [team("Renamed")])
            directory.apply(renamed)
            self.assertEqual(renamed.teams[0].hall, "4")
            store.observe(renamed, {})
            restarted = TeamDirectory(data)
            restarted.restore(json.loads(store.get("team_locations")))
            last = Snapshot("3:00", [team("Renamed again")])
            last.teams[0].problems[0].first = False
            restarted.apply(last); store.observe(last, {})
            self.assertEqual(last.teams[0].hall, "4")
            self.assertEqual(len(store.pending()), 1)
            self.assertTrue(store.pending()[-1][1].endswith("Номер: 408"))
        finally:
            store.close()

    def test_legacy_firsts_do_not_trigger_revoke_and_hall_is_preserved(self):
        store = Store(":memory:", "legacy")
        try:
            with store.db:
                store.set("firsts", json.dumps({"A": {"names": {"spb408": "Local"}, "label": "A"}}))
            s = Snapshot("1:00", [team("Local")])
            s.teams[0].problems[0].first = False
            TeamDirectory({"408": {"name": "Local"}}).apply(s)
            store.observe(s, {})
            self.assertEqual(store.pending(), [])
            self.assertEqual(json.loads(store.get("team_locations"))["spb408"]["hall"], "4")
        finally:
            store.close()

    def test_explicit_unknown_hall_overrides_saved_location(self):
        store = Store(":memory:", "unknown-override")
        try:
            known = Snapshot("1:00", [team("Local")])
            TeamDirectory({"408": {"name": "Local"}}).apply(known)
            store.observe(known, {})
            directory = TeamDirectory({"408": {"name": "Local", "hall": None}})
            directory.restore(json.loads(store.get("team_locations")))
            unknown = Snapshot("2:00", [team("Renamed")])
            directory.apply(unknown); store.observe(unknown, {})
            self.assertEqual(unknown.teams[0].hall, "???")
        finally:
            store.close()

    def test_hall_must_match_first_digit(self):
        for hall in (5, "5", 44):
            with self.subTest(hall=hall), self.assertRaises(ValueError):
                TeamDirectory({"408": {"name": "Local", "hall": hall}})

    def test_pdf_directory_all_119_teams_and_hall_digits(self):
        path = Path(__file__).parent.parent / "data" / "teams-nwrrc-2026.json"
        data = json.loads(path.read_text())
        self.assertEqual(len(data), 119)
        snapshot = Snapshot("1:00", [team(r["name"], "site-" + number) for number, r in data.items()])
        self.assertEqual(TeamDirectory.load(path).apply(snapshot), 119)
        for t, (number, record) in zip(snapshot.teams, data.items()):
            self.assertEqual(t.number, number)
            self.assertEqual(t.hall, number[0])
            self.assertEqual(record["hall"], int(number[0]))
        self.assertEqual(data["408"]["name"], "BSTU: B3ST_M1NDS (Svistunov, Yusufov, Smorodkin)")

    def test_matching_normalizes_spaces_and_case(self):
        directory = TeamDirectory({"408": {"name": "BSTU: B3ST (One, Two, Three)", "hall": 4}})
        snapshot = Snapshot("1:00", [team("  bstu:   B3ST\u00a0(One, Two, Three)  ")])
        self.assertEqual(directory.apply(snapshot), 1)
        self.assertEqual(snapshot.teams[0].hall, "4")

    def test_unknown_team_never_infers_hall_from_id(self):
        directory = TeamDirectory({"408": {"name": "Local (One, Two, Three)", "hall": 4}})
        snapshot = Snapshot("1:00", [team("Remote", "othercity408")])
        self.assertEqual(directory.apply(snapshot), 0)
        self.assertEqual(snapshot.teams[0].hall, "???")

    def test_unique_short_name_only_when_xml_omits_members(self):
        directory = TeamDirectory({"408": {"name": "ITMO: O(No!) (One, Two, Three)"}})
        s = Snapshot("1:00", [team("ITMO: O(No!)"), team("ITMO: O(No!) (Other, Members, Here)", "remote")])
        self.assertEqual(directory.apply(s), 1)
        self.assertEqual(s.teams[0].hall, "4")
        self.assertEqual(s.teams[1].hall, "???")

    def test_ambiguous_short_name_gives_question_marks(self):
        directory = TeamDirectory({"408": {"name": "ITMO: Team (One, Two, Three)"},
                                   "522": {"name": "ITMO: Team (Four, Five, Six)"}})
        s = Snapshot("1:00", [team("ITMO: Team")])
        self.assertEqual(directory.apply(s), 0)
        self.assertEqual(s.teams[0].hall, "???")

    def test_explicit_pcms_id_survives_team_rename(self):
        directory = TeamDirectory({"408": {"name": "Old", "pcms_id": "spb408", "hall": 4}})
        s = Snapshot("1:00", [team("Renamed")])
        self.assertEqual(directory.apply(s), 1)
        self.assertEqual(s.teams[0].number, "408")

    def test_explicit_unknown_hall_and_missing_hall(self):
        directory = TeamDirectory({"408": {"name": "Known number", "hall": None},
                                   "522": {"name": "Derived"}})
        s = Snapshot("1:00", [team("Known number"), team("Derived", "spb522")])
        self.assertEqual(directory.apply(s), 2)
        self.assertEqual(s.teams[0].number, "408")
        self.assertEqual(s.teams[0].hall, "???")
        self.assertEqual(s.teams[1].hall, "5")

    def test_invalid_file_rejected_instead_of_silently_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "teams.json"
            for raw in ('{"408": {}, "408": {}}', '[1, 2]', '{broken', '{"408": {"name": "X", "hall": true}}'):
                p.write_text(raw)
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    TeamDirectory.load(p)
            with self.assertRaises(OSError):
                TeamDirectory.load(Path(tmp) / "missing.json")

    def test_cli_accepts_json_path_including_spaces(self):
        args = build_parser().parse_args(["--config", "config.toml", "--teams-json", "team files/list.json", "--check"])
        self.assertEqual(args.teams_json, Path("team files/list.json"))

    def test_unknown_and_known_team_numbers_in_alert(self):
        with_store = Store(":memory:", "unknown")
        try:
            with_store.observe(Snapshot("0:00", []), {})
            with_store.observe(Snapshot("1:00", [team("Remote")]), {})
            self.assertTrue(with_store.pending()[0][1].endswith("Номер: ???"))
        finally:
            with_store.close()
        directory = TeamDirectory({"408": {"name": "Local", "hall": 4}})
        s = Snapshot("1:00", [team("Local")])
        directory.apply(s)
        store = Store(":memory:", "template")
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(s, {})
            self.assertTrue(store.pending()[0][1].endswith("Номер: 408"))
        finally:
            store.close()

    def test_printed_team_number_from_actual_directory(self):
        name = "SPb ITMO: algogoliki (Chepelin, Gubanov, Davydov)"
        directory = TeamDirectory.load(Path(__file__).parent.parent / "data" / "teams-nwrrc-2026.json")
        current = Snapshot("2:40", [Team("pcms-id-is-not-502", name, 1, 1, 2,
                           [Problem("N", "N", True, first=True, submission_time_ms=160000)])])
        directory.apply(current)
        store = Store(":memory:", "number-alert")
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(current, {})
            self.assertTrue(store.pending()[0][1].endswith(f"Команда: {name}\nНомер: 502"))
        finally:
            store.close()

    def test_shared_winner_also_has_printed_team_number(self):
        current = Snapshot("1:00", [team("A", "a"), team("B", "b")])
        TeamDirectory({"301": {"name": "A"}, "502": {"name": "B"}}).apply(current)
        store = Store(":memory:", "shared-number")
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(current, {})
            self.assertTrue(store.pending()[0][1].endswith("Команда: A; B\nНомер: 301; 502"))
        finally:
            store.close()

    def test_second_winner_same_letter_is_silent_and_location_saved(self):
        store = Store(":memory:", "correction")
        a, b = team("A", "a"), team("B", "b")
        a.hall, b.hall = "3", "5"
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(Snapshot("1:00", [a]), {})
            store.observe(Snapshot("2:00", [b]), {})
            store.observe(Snapshot("3:00", []), {})
            texts = [t for _, t in store.pending()]
            self.assertEqual(len(texts), 1)
            self.assertTrue(texts[0].endswith("Команда: A\nНомер: ???"))
            self.assertEqual(json.loads(store.get("team_locations"))["b"]["hall"], "5")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
