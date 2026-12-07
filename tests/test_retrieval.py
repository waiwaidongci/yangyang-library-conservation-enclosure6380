"""Check lexical analysis and privacy-preserving citation refresh."""
from service.domain import retrieval
from service.errors import ServiceError
from tests.test_business_cycle import EvidenceCase


class RetrievalTests(EvidenceCase):
    def test_normalizes_accents_width_and_cjk(self):
        self.assertEqual(retrieval.tokens("RÉSERVATION Ｆ１９ 旧照片"), ["reservation", "f19", "旧", "照", "片"])

    def test_source_postings_weight_title_and_bound_repetition(self):
        record = self.sample["import"]["rows"][0]["record"] | {
            "title": "unique-token unique-token", "excerpt": "technicalword " * 14,
        }
        frequencies = retrieval.postings(record)
        self.assertEqual(frequencies["unique"], 6)
        self.assertEqual(frequencies["technicalword"], 6)
        self.assertEqual(frequencies["token"], 6)

    def test_citation_can_be_opened_only_with_current_matching_proof(self):
        self.seed()
        value = self.search()
        first = value["citations"][0]
        opened = self.call("check-citation", self.sample["request"] | {"fingerprint": first["fingerprint"]})
        self.assertTrue(opened["valid"])
        self.assertEqual(opened["citation"], first)
        fake = self.call("check-citation", self.sample["request"] | {"fingerprint": "invalid"})
        self.assertNotIn("citation", fake)
        self.assertFalse(fake["valid"])

    def test_new_epoch_invalidates_literal_fingerprints(self):
        self.seed()
        saved = self.search()["citations"][0]["fingerprint"]
        self.call("grant-reader-scope", self.sample["grant"] | {"epoch": 2})
        current = self.call("check-citation", self.sample["request"] | {"fingerprint": saved})
        self.assertEqual(current, {"authority_epoch": 2, "valid": False})

    def test_hidden_conflicting_source_leaks_no_reference(self):
        self.seed()
        self.add_record("private-reference", {"excerpt": "UNRELEASED"}, scope="private")
        current = self.search()
        self.assertEqual(current["decision"], {"state": "evidence_unavailable", "handoff": False})
        self.assertEqual(current["citations"], [])
        self.assertNotIn("UNRELEASED", str(current))
        coverage = self.call("citation-coverage", self.sample["request"])
        self.assertEqual(coverage["coverage"], [])

    def test_compare_questions_reuses_matching_revisions(self):
        self.seed()
        sample = self.sample["request"]
        result = self.call("compare-questions", sample | {"against": sample["query"]})
        self.assertEqual(result["before"], result["after"])
        self.assertEqual(result["before"], self.sample["first"])
        self.assertTrue(result["shared"])

    def test_posting_coverage_contains_only_cited_documents(self):
        self.seed()
        evidence = self.search()["citations"]
        coverage = self.call("citation-coverage", self.sample["request"])
        self.assertEqual([row["source"] for row in coverage["coverage"]], [row["source"] for row in evidence])
        for row in coverage["coverage"]:
            self.assertFalse(set(row["matched"]) & set(row["missing"]))
            self.assertGreaterEqual(row["weighted_matches"], len(row["matched"]))

    def test_multi_query_refresh_surfaces_same_epoch(self):
        self.seed()
        data = dict(self.sample["request"])
        query = data.pop("query")
        result = self.call("refresh-question-set", data | {"queries": [query, query | self.sample["changes"]]})
        self.assertEqual((result["authority_epoch"], result["clock"]), (1, 10))
        self.assertEqual([row["position"] for row in result["questions"]], [1, 2])
        self.assertNotEqual(result["questions"][0]["proof"], result["questions"][1]["proof"])
        with self.assertRaises(ServiceError) as caught:
            self.call("refresh-question-set", data | {"queries": []})
        self.assertEqual(caught.exception.status, 422)
