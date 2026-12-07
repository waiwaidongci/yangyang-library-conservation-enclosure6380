"""Verify saved turns against current grants and the live source catalog."""
from service.domain import conversations
from service.errors import ServiceError
from tests.test_business_cycle import EvidenceCase


class ConversationTests(EvidenceCase):
    def test_thread_ownership_hides_saved_question(self):
        self.seed()
        self.thread()
        with self.assertRaises(ServiceError) as caught:
            self.call("reread-answer", self.sample["thread"] | {"turn": 1, "actor": "another-reader"})
        self.assertEqual(caught.exception.status, 404)

    def test_follow_up_requires_a_compare_and_swap_token(self):
        self.seed()
        self.thread()
        change = self.sample["thread"] | {"changes": self.sample["changes"], "expected_turn": 1}
        self.assertEqual(self.call("refine-question", change)["turn"], 2)
        with self.assertRaises(ServiceError) as caught:
            self.call("refine-question", change)
        self.assertEqual(caught.exception.code, "turn_conflict")

    def test_thread_snapshot_builds_original_caller_context(self):
        self.seed()
        self.thread()
        request = self.sample["request"]
        with self.app.storage.connection() as db:
            snapshot = conversations._thread(db, self.sample["thread"])
        self.assertEqual(snapshot.request(request["query"]), request)
        self.assertEqual(snapshot.turn, 1)

    def test_refine_rejects_unrecognized_query_field(self):
        self.seed()
        self.thread()
        with self.assertRaises(ServiceError) as caught:
            self.call("refine-question", self.sample["thread"] | {"expected_turn": 1, "changes": {"actor": "peer"}})
        self.assertEqual(caught.exception.status, 422)

    def test_cancelled_handoff_rejects_delivery(self):
        self.seed()
        self.thread()
        request = self.sample["receipt"]
        self.call("prepare-handoff", request | {"turn": 1})
        self.assertEqual(self.call("cancel-handoff", request)["state"], "cancelled")
        with self.assertRaises(ServiceError) as caught:
            self.call("issue-handoff", request)
        self.assertEqual(caught.exception.code, "handoff_cancelled")

    def test_unpublished_revision_does_not_stale_existing_handoff(self):
        self.seed()
        self.thread()
        request = self.sample["receipt"]
        self.call("prepare-handoff", request | {"turn": 1})
        self.import_correction()
        handoff = self.call("issue-handoff", request)
        self.assertEqual(handoff["state"], "sent")
        self.assertEqual(handoff["decision"], self.sample["first"])
        self.assertEqual(handoff["token"], self.call("issue-handoff", request)["token"])

    def test_stale_prepared_handoff_does_not_return_prior_quotes(self):
        self.seed()
        self.thread()
        request = self.sample["receipt"]
        self.call("prepare-handoff", request | {"turn": 1})
        self.import_correction()
        self.advance(20)
        with self.assertRaises(ServiceError) as caught:
            self.call("issue-handoff", request)
        self.assertEqual(caught.exception.code, "handoff_stale")
        self.assertNotIn("citations", caught.exception.response())

    def test_same_thread_identifier_cannot_change_initial_query(self):
        self.seed()
        first = self.thread()
        identical = self.thread()
        self.assertEqual(identical["proof"], first["proof"])
        self.assertFalse(identical["changed"])
        data = self.sample["request"] | self.sample["thread"]
        data["query"] = data["query"] | self.sample["changes"]
        with self.assertRaises(ServiceError) as caught:
            self.call(self.sample["open"], data)
        self.assertEqual(caught.exception.code, "thread_conflict")
