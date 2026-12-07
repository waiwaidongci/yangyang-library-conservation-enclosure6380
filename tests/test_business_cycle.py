"""Exercise the externally callable operations against real temporary stores."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.scenario import load_steps, play


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class EvidenceCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "reading.sqlite3"
        self.sample = json.loads((FIXTURES / "intake.json").read_text(encoding="utf-8"))
        self.steps = load_steps(FIXTURES / "demo.json")
        self.connect()

    def connect(self):
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def seed(self):
        play(self.app, self.steps[:3])

    def call(self, action, value):
        result, _ = self.app.dispatch(action, value)
        return result

    def search(self, **query_changes):
        request = self.sample["request"]
        return self.call(self.sample["search"], request | {"query": request["query"] | query_changes})

    def thread(self):
        return self.call(self.sample["open"], self.sample["request"] | self.sample["thread"])

    def advance(self, clock, expected=10):
        return self.call("advance-reading-clock", {"collection": self.sample["request"]["collection"],
                                                   "clock": clock, "expected": expected})

    def import_rows(self, name, rows):
        return self.call(self.sample["import_action"], {"collection": self.sample["request"]["collection"],
                                                         "import_id": name, "rows": rows})

    def import_correction(self):
        return self.call(self.sample["import_action"], self.sample["correction"])

    def add_record(self, key, changes, scope="reader", sample_index=0):
        basis = self.sample["import"]["rows"][sample_index]
        added = basis | {"source": key, "scope": scope, "record": basis["record"] | changes}
        result = self.import_rows(key, [added])
        self.assertEqual(result["accepted"], 1, result)
        return added


class BusinessCycle(EvidenceCase):
    def test_demo_closes_old_handoff_and_access(self):
        outcome = play(self.app, self.steps)
        self.assertEqual(outcome["passed"], 16)
        self.assertEqual(outcome["steps"][12]["result"]["error"]["code"], "handoff_stale")
        self.assertEqual(outcome["steps"][-1]["result"]["error"]["code"], "source_access_denied")
        self.assertTrue(self.app.storage.ready())

    def test_reading_snapshot_survives_reconnect(self):
        self.seed()
        before = self.thread()
        self.connect()
        after = self.call("reread-answer", self.sample["thread"] | {"turn": 1})
        self.assertEqual(before["proof"], after["proof"])
        self.assertEqual(before["citations"], after["citations"])
        self.assertFalse(after["changed"])

    def test_expected_action_names_are_registered(self):
        for key in ("search", "open", "import_action"):
            with self.subTest(action=key):
                self.assertIn(self.sample[key], self.app.actions)

    def test_request_id_cannot_keep_evidence_alive(self):
        self.seed()
        key = "first-result"
        request = self.sample["request"]
        first, replayed = self.app.dispatch(self.sample["search"], request, key)
        self.assertTrue(first["decision"]["handoff"])
        self.assertFalse(replayed)
        self.import_correction()
        self.advance(20)
        second, replayed = self.app.dispatch(self.sample["search"], request, key)
        self.assertNotEqual(first["proof"], second["proof"])
        self.assertFalse(second["decision"]["handoff"])
        self.assertFalse(replayed)

    def test_missing_collection_rejects_read_without_audit(self):
        with self.assertRaises(ServiceError) as context:
            self.call(self.sample["search"], self.sample["request"] | {"collection": "unknown"})
        self.assertEqual(context.exception.status, 404)
        self.assertEqual(self.app.recent_actions(), [])
