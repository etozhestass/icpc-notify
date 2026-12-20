import copy
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from bot import Snapshot, Store, parse_api, parse_pcms


NAME = "St. Petersburg SU: Log'N'Roll (Khisamutdinov, Savinov, Mishukov)"
XML = f'''<standings>
  <contest name="Submission time" status="running" time="9319000">
    <challenge><problem alias="I"/></challenge>
    <session id="pcms109" party="{NAME}" solved="1" penalty="195">
      <problem alias="I" accepted="1" attempts="3" time="9300000">
        <run accepted="no" time="9200000"/>
        <run accepted="no" time="9250000"/>
        <run accepted="yes" time="9300000"/>
      </problem>
    </session>
  </contest>
</standings>'''


class SubmissionTimeTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", "submission-time")
        self.store.observe(Snapshot("0:00", []), {})

    def tearDown(self):
        self.store.close()

    def test_pcms_keeps_submission_time_separate_from_snapshot_time(self):
        current = parse_pcms(XML)
        self.assertEqual(current.contest_time, "155:19")
        self.assertEqual(current.teams[0].problems[0].submission_time_ms, 9300000)
        self.assertEqual(current.teams[0].problems[0].submission_time, "155:00")

    def test_source_seconds_are_preserved_and_zero_is_valid(self):
        for milliseconds, expected in ((9307987, "155:07"), (0, "0:00")):
            with self.subTest(milliseconds=milliseconds):
                root = ET.fromstring(XML)
                root.find(".//problem[@accepted='1']").set("time", str(milliseconds))
                current = parse_pcms(ET.tostring(root))
                self.assertEqual(current.teams[0].problems[0].submission_time, expected)

    def test_delayed_judging_does_not_replace_submission_time(self):
        root = ET.fromstring(XML)
        contest = root.find("contest")
        pending = ET.SubElement(contest, "session", id="pending", party="Pending", solved="0", penalty="0")
        problem = ET.SubElement(pending, "problem", alias="I", accepted="2", attempts="1", time="0")
        run = ET.SubElement(problem, "run", accepted="undefined", time="9290000")
        self.assertEqual(self.store.observe(parse_pcms(ET.tostring(root)), {}), 0)
        contest.set("time", "9500000")
        problem.set("accepted", "0")
        run.set("accepted", "no")
        current = parse_pcms(ET.tostring(root))
        self.assertEqual(self.store.observe(current, {}), 1)
        winner = next(t for t in current.teams if t.id == "pcms109")
        self.assertEqual(winner.problems[0].submission_time, "155:00")
        self.assertIn("Задача: I\n", self.store.pending()[0][1])

    def test_different_submission_times_in_one_poll_have_separate_lines(self):
        root = ET.fromstring(XML)
        contest = root.find("contest")
        ET.SubElement(contest.find("challenge"), "problem", alias="J")
        session = contest.find("session")
        session.set("solved", "2")
        ET.SubElement(session, "problem", alias="J", accepted="1", attempts="1", time="9000000")
        current = parse_pcms(ET.tostring(root))
        self.assertEqual(self.store.observe(current, {}), 2)
        messages = [text for _, text in self.store.pending()]
        self.assertIn("Задача: J\n", messages[0])
        self.assertIn("Задача: I\n", messages[1])
        self.assertEqual(self.store.observe(current, {}), 0)

    def test_same_submission_time_still_has_one_alert_per_letter(self):
        current = parse_pcms(XML)
        second = copy.deepcopy(current.teams[0].problems[0])
        second.id = second.label = "J"
        current.teams[0].problems.append(second)
        current.teams[0].solved = 2
        self.assertEqual(self.store.observe(current, {}), 2)
        messages = [message for _, message in self.store.pending()]
        self.assertIn("Задача: I\n", messages[0])
        self.assertIn("Задача: J\n", messages[1])

    def test_events_in_same_second_use_exact_milliseconds_for_order(self):
        root = ET.fromstring(XML)
        contest = root.find("contest")
        contest.find("session/problem").set("time", "9300100")
        ET.SubElement(contest.find("challenge"), "problem", alias="A")
        session = contest.find("session")
        session.set("solved", "2")
        ET.SubElement(session, "problem", alias="A", accepted="1", attempts="1", time="9300900")
        self.store.observe(parse_pcms(ET.tostring(root)), {})
        messages = [message for _, message in self.store.pending()]
        self.assertIn("Задача: I\n", messages[0])
        self.assertIn("Задача: A\n", messages[1])

    def test_submission_time_survives_queue_and_restart_without_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.sqlite3")
            store = Store(path, "persist-time")
            try:
                store.observe(Snapshot("0:00", []), {})
                store.observe(parse_pcms(XML), {})
                original = store.pending()[0][1]
            finally:
                store.close()
            store = Store(path, "persist-time")
            try:
                root = ET.fromstring(XML)
                root.find("contest").set("time", "9900000")
                self.assertEqual(store.observe(parse_pcms(ET.tostring(root)), {}), 0)
                self.assertEqual(store.pending()[0][1], original)
            finally:
                store.close()

    def test_api_submission_clock_uses_problem_time_and_never_board_clock(self):
        for raw_time, expected in ((155, "155:00"), (0, "0:00"), ("2:35:07.9", "155:07"), (None, "?")):
            with self.subTest(raw_time=raw_time):
                board = {"contest_time": "2:35:19", "rows": [{"team_id": "t", "rank": 1,
                         "score": {"num_solved": 1, "total_time": 195},
                         "problems": [{"problem_id": "I", "solved": True, "num_judged": 3,
                                       "first_to_solve": True}]}]}
                if raw_time is not None:
                    board["rows"][0]["problems"][0]["time"] = raw_time
                current = parse_api(board, {"t": {"name": NAME}}, {"I": {"label": "I"}}, [])
                self.assertEqual(current.teams[0].problems[0].submission_time or "?", expected)
                store = Store(":memory:", "api-clock")
                try:
                    store.observe(Snapshot("0:00", []), {})
                    store.observe(current, {})
                    self.assertIn("Задача: I\n", store.pending()[0][1])
                finally:
                    store.close()


if __name__ == "__main__":
    unittest.main()
