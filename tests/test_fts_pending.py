import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET

from bot import Problem, Snapshot, SourceError, Store, Team, parse_pcms, TeamDirectory


FIXTURE = (Path(__file__).parent / "fixtures" / "pcms-live-pending.xml").read_bytes()
PENDING_TEAM = "qf.2026.spb.prev.spb524"


class PendingTests(unittest.TestCase):
    def before_xml(self):
        root = ET.fromstring(FIXTURE)
        contest = root.find("contest")
        contest.set("status", "before")
        contest.set("time", "1794643257646")
        for p in list(contest.find("challenge")):
            contest.find("challenge").remove(p)
        for s in contest.findall("session"):
            s.set("solved", "0"); s.set("penalty", "0")
            for p in list(s):
                s.remove(p)
        return root

    def test_before_without_letters_creates_baseline_before_first_fts(self):
        before = parse_pcms(ET.tostring(self.before_xml()))
        self.assertIsNone(before.source_time_ms)
        self.assertEqual(before.phase, "before")
        store = Store(":memory:", "precontest")
        try:
            self.assertEqual(store.observe(before, {}), 0)
            self.assertIsNone(store.get("source_clock"))
            running = parse_pcms(FIXTURE)
            self.assertGreater(store.observe(running, {}), 0)
            self.assertEqual(set(json.loads(store.get("fts_seen"))), set("VWXYZ"))
            text = "\n".join(t for _, t in store.pending())
            for letter in "VWXYZ":
                self.assertEqual(text.count("Задача: " + letter + "\n"), 1)
            self.assertTrue(store.is_stale(before))
            self.assertEqual(store.observe(before, {}), 0)
            self.assertEqual(json.loads(store.get("source_clock"))["time_ms"], running.source_time_ms)
        finally:
            store.close()

    def test_roster_before_letters_preserves_first_alerts_without_before_status(self):
        live = ET.fromstring(FIXTURE)
        del live.find("contest").attrib["status"]
        running = parse_pcms(ET.tostring(live))
        for status in ("running", None):
            with self.subTest(status=status):
                root = self.before_xml()
                contest = root.find("contest")
                del contest.attrib["time"]
                if status is None:
                    del contest.attrib["status"]
                    contest.remove(contest.find("challenge"))
                    for session in contest.findall("session"):
                        del session.attrib["solved"]
                        del session.attrib["penalty"]
                else:
                    contest.set("status", status)
                roster = parse_pcms(ET.tostring(root))
                store = Store(":memory:", "roster")
                try:
                    self.assertEqual(store.observe(roster, {}), 0)
                    self.assertEqual(store.observe(running, {}), 5)
                    self.assertTrue(store.is_stale(roster))
                    self.assertEqual(store.observe(running, {}), 0)
                finally:
                    store.close()

    def test_table_without_letters_but_with_results_is_still_invalid(self):
        root = self.before_xml()
        root.find("contest").set("status", "running")
        session = root.find(".//session")
        for field in ("solved", "penalty"):
            with self.subTest(field=field):
                session.set(field, "1")
                with self.assertRaises(SourceError):
                    parse_pcms(ET.tostring(root))
                session.set(field, "0")
        ET.SubElement(session, "problem", alias="V")
        with self.assertRaises(SourceError):
            parse_pcms(ET.tostring(root))

    def test_real_pending_accepted_2_is_not_a_solve(self):
        s = parse_pcms(FIXTURE)
        pending_team = next(t for t in s.teams if t.id == PENDING_TEAM)
        p = next(p for p in pending_team.problems if p.label == "V")
        self.assertEqual(pending_team.solved, 0)
        self.assertTrue(p.pending)
        self.assertFalse(p.solved)
        self.assertFalse(p.first)
        self.assertEqual(p.pending_time_ms, 855835)
        self.assertEqual(sum(p.pending for t in s.teams for p in t.problems), 2)
        self.assertTrue(all(t.solved > 0 for t in s.teams for p in t.problems if p.first))

    def test_real_fts_are_global_and_do_not_change_due_to_later_pending(self):
        s = parse_pcms(FIXTURE)
        actual = {p.label: t.id for t in s.teams for p in t.problems if p.first}
        self.assertEqual(actual, {"V": "qf.2026.spb.prev.spb318", "W": "qf.2026.spb.prev.spb408",
                                 "X": "qf.2026.spb.prev.spb318", "Y": "qf.2026.spb.prev.spb410",
                                 "Z": "qf.2026.spb.prev.spb501"})

    def test_only_earlier_pending_delays_fts_and_other_letters_continue(self):
        root = ET.fromstring(FIXTURE)
        run = root.find(f".//session[@id='{PENDING_TEAM}']/problem[@alias='V']/run[@accepted='undefined']")
        run.set("time", "100000")
        s = parse_pcms(ET.tostring(root))
        self.assertFalse(any(p.first for t in s.teams for p in t.problems if p.label == "V"))
        self.assertEqual({p.label for t in s.teams for p in t.problems if p.first}, {"W", "X", "Y", "Z"})
        run.set("accepted", "no"); run.set("outcome", "wrong-answer")
        problem = root.find(f".//session[@id='{PENDING_TEAM}']/problem[@alias='V']")
        problem.set("accepted", "0")
        solved = parse_pcms(ET.tostring(root))
        self.assertEqual(sum(p.first for t in solved.teams for p in t.problems if p.label == "V"), 1)

    def test_pending_to_ac_can_become_true_first(self):
        root = ET.fromstring(FIXTURE)
        session = root.find(f".//session[@id='{PENDING_TEAM}']")
        p = session.find("problem[@alias='V']")
        p.set("accepted", "1"); p.set("time", "100000"); p.set("penalty", "21")
        session.set("solved", "1"); session.set("penalty", "21")
        run = p.find("run[@accepted='undefined']")
        run.set("accepted", "yes"); run.set("outcome", "accepted"); run.set("time", "100000")
        s = parse_pcms(ET.tostring(root))
        winner = next(t for t in s.teams if any(p.label == "V" and p.first for p in t.problems))
        self.assertEqual(winner.id, PENDING_TEAM)
        self.assertEqual(next(p for p in winner.problems if p.label == "V").wrong, 1)

    def test_unknown_pending_time_waits_without_rejecting_table(self):
        root = ET.fromstring(FIXTURE)
        p = root.find(f".//session[@id='{PENDING_TEAM}']/problem[@alias='V']")
        for run in list(p):
            p.remove(run)
        s = parse_pcms(ET.tostring(root))
        self.assertEqual(len(s.teams), 6)
        self.assertFalse(any(p.first for t in s.teams for p in t.problems if p.label == "V"))

    def test_real_snapshot_twice_produces_each_letter_once(self):
        s = parse_pcms(FIXTURE)
        TeamDirectory.load(Path(__file__).parent.parent / "data" / "teams-nwrrc-2026.json").apply(s)
        store = Store(":memory:", "real-pending")
        try:
            store.observe(Snapshot("0:00", []), {})
            store.observe(s, {})
            self.assertEqual(store.observe(s, {}), 0)
            text = "\n".join(t for _, t in store.pending())
            for letter in "VWXYZ":
                self.assertEqual(text.count("Задача: " + letter + "\n"), 1)
            self.assertNotIn("UPDATE", text)
            self.assertNotIn("REVOKED", text)
            self.assertNotIn("= 0 [0]", text)
        finally:
            store.close()

    def test_zero_solved_team_never_claims_first(self):
        store = Store(":memory:", "zero")
        try:
            store.observe(Snapshot("0:00", []), {})
            bad = Team("t", "Wrong", 1, 0, 0, [Problem("A", "A", True, first=True)])
            self.assertEqual(store.observe(Snapshot("1:00", [bad]), {}), 0)
            bad.solved = 1
            self.assertEqual(store.observe(Snapshot("2:00", [bad]), {}), 1)
        finally:
            store.close()

    def test_tied_winners_are_one_logical_alert(self):
        store = Store(":memory:", "ties")
        try:
            store.observe(Snapshot("0:00", []), {})
            teams = [Team(tid, tid, 1, 1, 1, [Problem("A", "A", True, first=True)]) for tid in ("a", "b")]
            self.assertEqual(store.observe(Snapshot("1:00", teams), {}), 1)
            text = store.pending()[0][1]
            self.assertEqual(text.count("Задача: A\n"), 1)
            self.assertIn("Команда: a; b\n", text)
            self.assertEqual(store.observe(Snapshot("2:00", teams[:1]), {}), 0)
        finally:
            store.close()

    def test_existing_state_keeps_seen_letters_and_pending_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "legacy.db")
            with sqlite3.connect(path) as db:
                db.executescript("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);"
                                 "CREATE TABLE outbox(id INTEGER PRIMARY KEY,text TEXT NOT NULL,created REAL NOT NULL);")
                db.execute("INSERT INTO meta VALUES('identity','legacy')")
                db.execute("INSERT INTO meta VALUES('fts_seen','[\"B\"]')")
                db.execute("INSERT INTO outbox(text,created) VALUES('previous FTS',0)")
            store = Store(path, "legacy")
            self.assertEqual([text for _, text in store.pending()], ["previous FTS"])
            store.observe(Snapshot("0:00", []), {})
            winner = Team("t", "True winner", 1, 1, 1, [Problem("A", "A", True, first=True)])
            store.observe(Snapshot("1:00", [winner]), {})
            store.close()
            store = Store(path, "legacy")
            try:
                self.assertEqual(len(store.pending()), 2)
                self.assertEqual(set(json.loads(store.get("fts_seen"))), {"A", "B"})
                self.assertEqual(store.observe(Snapshot("2:00", [winner]), {}), 0)
            finally:
                store.close()
