"""Allocate a single supplier inquiry across competing photo batches."""
import json

from service.domain import inquiries, synthesis
from service.errors import ServiceError
from tests import FIXTURE_DIRECTORY
from tests.test_business_cycle import EvidenceCase

FIXTURES = FIXTURE_DIRECTORY


class InquiryTests(EvidenceCase):
    def setUp(self):
        super().setUp()
        self.sample_inquiry = json.loads(
            (FIXTURES / "inquiry_allocation.json").read_text(encoding="utf-8"))

    def request(self, **changes):
        base = {"collection": self.sample["request"]["collection"],
                "actor": self.sample["request"]["actor"],
                "channel": self.sample["request"]["channel"],
                "allocation_id": self.sample_inquiry["allocation_id"],
                "batches": self.sample_inquiry["batches"]}
        return base | changes

    def lookup(self, action):
        return self.call(action, {key: self.request()[key]
                                  for key in ("collection", "actor", "allocation_id")})

    def allocate(self, **changes):
        return self.call("allocate-enclosure-inquiry", self.request(**changes))

    def test_irreplaceable_batch_wins_over_earlier_submission(self):
        self.seed()
        result = self.allocate()
        self.assertEqual(result["chosen"], "yi")

    def test_only_one_batch_receives_the_slot(self):
        self.seed()
        result = self.allocate()
        self.assertEqual([batch["batch"] for batch in result["batches"]], ["jia", "yi"])

    def test_each_candidate_carries_current_visible_spec_and_supplier_text(self):
        self.seed()
        result = self.allocate()
        for batch in result["batches"]:
            self.assertEqual(batch["decision"]["state"], "enclosure_matched")
            self.assertTrue(batch["candidates"])
            for option in batch["candidates"]:
                kinds = {cited["source"] for cited in option["citations"]}
                text = " ".join(cited["excerpt"] for cited in option["citations"])
                self.assertIn("相对湿度不可超过 55%", text)
                self.assertIn(option["sku"], " ".join(cited["title"] for cited in option["citations"]))
                self.assertGreaterEqual(len(kinds), 2)
                for cited in option["citations"]:
                    self.assertEqual(len(cited["fingerprint"]), 64)

    def test_specific_skus_differ_between_batches(self):
        self.seed()
        result = self.allocate()
        jia = {option["sku"] for option in result["batches"][0]["candidates"]}
        yi = {option["sku"] for option in result["batches"][1]["candidates"]}
        self.assertEqual(jia, {"CH-2524"})
        self.assertEqual(yi, {"CH-2420", "CH-2524"})

    def test_retry_reuses_the_same_slot_without_consuming_another(self):
        self.seed()
        first = self.allocate()
        retry = self.call("allocate-enclosure-inquiry", self.request())
        self.assertFalse(first["replayed"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["chosen"], first["chosen"])
        self.assertEqual(retry["batches"], first["batches"])

    def test_conflicting_reuse_of_slot_is_rejected(self):
        self.seed()
        self.allocate()
        changed = self.request()
        changed["batches"] = [changed["batches"][0]]
        with self.assertRaises(ServiceError) as caught:
            self.call("allocate-enclosure-inquiry", changed)
        self.assertEqual(caught.exception.code, "inquiry_conflict")

    def test_answer_freezes_the_original_batch_and_keeps_reading_it(self):
        self.seed()
        allocated = self.allocate()
        answered = self.lookup("answer-enclosure-inquiry")
        self.assertEqual((answered["chosen"], answered["state"]), (allocated["chosen"], "answered"))
        self.assertEqual(answered["batches"], allocated["batches"])
        reread = self.lookup("reread-enclosure-inquiry")
        self.assertEqual(reread["batches"], answered["batches"])
        self.assertEqual(reread["chosen"], answered["chosen"])
        self.assertFalse(reread["changed"])

    def test_new_rule_marks_old_answer_changed_but_keeps_original_excerpts(self):
        self.seed()
        self.allocate()
        self.lookup("answer-enclosure-inquiry")
        self.import_correction()
        self.advance(20)
        reread = self.lookup("reread-enclosure-inquiry")
        self.assertTrue(reread["changed"])
        self.assertIn("不可超过 55%", str(reread["batches"]))
        self.assertNotIn("不可超过 40%", str(reread["batches"]))

    def test_hidden_source_blocks_allocation(self):
        self.seed()
        self.add_record("private-reference", {"excerpt": "UNRELEASED"}, scope="private")
        result = self.allocate()
        for batch in result["batches"]:
            self.assertEqual(batch["decision"], {"state": "evidence_unavailable", "handoff": False})
            self.assertEqual(batch["candidates"], [])
        self.assertNotIn("UNRELEASED", str(result))

    def test_priority_ignores_submission_order(self):
        self.seed()
        swapped = self.request()
        swapped["batches"] = [dict(swapped["batches"][0], submitted=1),
                              dict(swapped["batches"][1], submitted=9)]
        self.assertEqual(self.allocate(batches=swapped["batches"])["chosen"], "yi")

    def test_humidity_limit_rejects_every_candidate(self):
        self.seed()
        tight = self.request()
        tight["batches"] = [dict(batch, query=batch["query"] | {"humidity": 56})
                            for batch in tight["batches"]]
        result = self.allocate(batches=tight["batches"])
        for batch in result["batches"]:
            self.assertEqual(batch["decision"]["state"], "no_documented_fit")
            self.assertEqual(batch["candidates"], [])
