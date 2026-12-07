"""Verify source epochs, temporal filtering and transactional intake."""
from service.domain import sources
from service.errors import ServiceError
from tests.test_business_cycle import EvidenceCase


class SourceTests(EvidenceCase):
    def test_ident_and_number_reject_ambiguous_keys(self):
        for key in ["-start", "a/b", "a b", "", None, "á"]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                sources.ident(key)
        for value in [True, -1, "9", 3.0]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                sources.number(value)

    def test_text_normalizes_without_admitting_controls(self):
        self.assertEqual(sources.text(" ＰＡＰＥＲ "), "PAPER")
        for value in ["   ", "line\nbreak", "control\u0000text"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                sources.text(value)

    def test_partial_import_excludes_dirty_source_and_its_postings(self):
        self.seed()
        with self.app.storage.connection() as db:
            bad = db.execute("SELECT 1 FROM source_heads WHERE source='intake-damaged'").fetchone()
            bad_index = db.execute("SELECT 1 FROM postings WHERE source='intake-damaged'").fetchone()
            self.assertIsNone(bad)
            self.assertIsNone(bad_index)
            known = sources.active(db, self.sample["request"]["collection"], 10)
        self.assertEqual(len(known), len(self.sample["import"]["rows"]) - 1)

    def test_replay_keeps_result_and_checks_import_digest(self):
        self.seed()
        replay = self.call(self.sample["import_action"], self.sample["import"])
        self.assertTrue(replay["replayed"])
        with self.assertRaises(ServiceError) as caught:
            self.call(self.sample["import_action"], self.sample["import"] | {"rows": self.sample["import"]["rows"][:1]})
        self.assertEqual(caught.exception.code, "import_conflict")

    def test_withdrawal_never_restores_previous_active_entry(self):
        self.seed()
        first = self.sample["import"]["rows"][0]
        update = {key: value for key, value in first.items() if key != "record"}
        update |= {"revision": 2, "withdrawn": True, "known_at": 17, "starts": 17}
        self.assertEqual(self.import_rows("withdraw", [update])["accepted"], 1)
        with self.app.storage.connection() as db:
            name = self.sample["request"]["collection"]
            self.assertIn(first["source"], [row["source"] for row in sources.active(db, name, 16)])
            self.assertNotIn(first["source"], [row["source"] for row in sources.active(db, name, 17)])

    def test_catalog_clock_uses_compare_and_swap(self):
        self.seed()
        first = self.advance(15)
        self.assertEqual(self.advance(15), first)
        with self.assertRaises(ServiceError) as caught:
            self.advance(14, expected=15)
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(ServiceError) as caught:
            self.advance(16, expected=10)
        self.assertEqual(caught.exception.code, "clock_conflict")

    def test_revision_gap_rejects_only_affected_row(self):
        self.seed()
        proof = self.sample["import"]["rows"][0]
        result = self.import_rows("missing-version", [proof | {"revision": 3}, proof])
        self.assertEqual(result["rejected"], [{"row": 1, "code": "revision_gap"}])
        self.assertEqual(result["sources"], [{"source": proof["source"], "revision": 1, "changed": False}])

    def test_receipt_redates_cannot_replace_earlier_snapshot(self):
        self.seed()
        first = self.sample["import"]["rows"][0]
        self.advance(15)
        new = self.import_rows("backdated", [first | {"revision": 2, "known_at": 12}])
        self.assertEqual(new["rejected"], [{"row": 1, "code": "arrival_backdated"}])
