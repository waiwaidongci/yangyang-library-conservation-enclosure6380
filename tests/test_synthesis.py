"""Exercise extractive synthesis using persisted business records and explicit queries."""
from service.domain import synthesis
from tests.test_business_cycle import EvidenceCase


class SynthesisTests(EvidenceCase):
    def test_expected_citations_reference_exact_source_records(self):
        self.seed()
        result = self.search()
        published = {row["source"]: row for row in self.sample["import"]["rows"][:-1]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for reference in result["citations"]:
            source = published[reference["source"]]
            self.assertEqual(reference["revision"], source["revision"])
            self.assertEqual(reference["excerpt"], synthesis.validate(source["record"])["excerpt"])
            self.assertEqual(len(reference["fingerprint"]), 64)

    def test_domain_data_rejects_malformed_record(self):
        record = self.sample["import"]["rows"][-1]["record"]
        with self.assertRaises(ValueError):
            synthesis.validate(record)

    def test_pub_date_changes_proof_and_forces_domain_decision(self):
        self.seed()
        before = self.search()
        self.import_correction()
        staged = self.search()
        self.assertNotEqual(staged["catalog_generation"], before["catalog_generation"])
        self.assertEqual(staged["proof"], before["proof"])
        self.advance(20)
        corrected = self.search()
        self.assertEqual(corrected["decision"], self.sample["second"])
        self.assertNotEqual(corrected["proof"], before["proof"])

    def test_query_contract_rejects_unknown_context(self):
        data = self.sample["request"]["query"]
        with self.assertRaises(ValueError):
            synthesis.query(data | {"scope_override": "staff"})

    def test_corrections_trigger_decision_without_lexical_overlap(self):
        self.seed()
        values = self.search(words="anachronistic unmatched wording")
        self.assertEqual(values["decision"], self.sample["first"])
        self.import_correction()
        self.advance(20)
        self.assertEqual(self.search(words="anachronistic unmatched wording")["decision"], self.sample["second"])


class SleeveSizing(EvidenceCase):
    def test_unit_conversion_preserves_search_decision(self):
        self.seed()
        original = self.search()
        millimeters = self.search(object={"width": 180, "height": 230, "unit": "mm"})
        self.assertEqual(original["proof"], millimeters["proof"])
        self.assertEqual(original["decision"]["surplus_mm2"], 4944)

    def test_fixed_orientation_excludes_rotated_small_sku(self):
        self.seed()
        selection = self.search(fit="fixed")["decision"]
        self.assertEqual(selection["sku"], "CH-2524")
        self.assertFalse(selection["rotate"])

    def test_exact_four_side_clearance_allows_a_tight_fit(self):
        self.seed()
        self.add_record("new-fit", {"size": {"unit": "mm", "width": 184, "height": 234}, "sku": "CH-TIGHT"}, sample_index=1)
        selection = self.search()["decision"]
        self.assertEqual((selection["sku"], selection["surplus_mm2"]), ("CH-TIGHT", 0))

    def test_multiple_specs_share_only_agreed_orientation(self):
        self.seed()
        self.add_record("narrow-stand-standard", {"size": {"unit": "mm", "width": 260, "height": 220}})
        decision = self.search()["decision"]
        self.assertTrue(decision["rotate"])
        self.assertEqual(decision["sku"], "CH-2420")

    def test_humidity_above_documented_limit_rejects_every_fit(self):
        self.seed()
        self.assertEqual(self.search(humidity=56)["decision"]["state"], "no_documented_fit")
        self.assertTrue(self.search(humidity=55)["decision"]["handoff"])
