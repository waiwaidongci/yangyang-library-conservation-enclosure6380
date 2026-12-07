"""Exercise time-bounded reader identity, channel checks and explicit revocation."""
from service.domain import audience
from service.errors import ServiceError
from tests.test_business_cycle import EvidenceCase


class AudienceTests(EvidenceCase):
    def request(self):
        return {key: self.sample["request"][key] for key in ("collection", "actor")}

    def test_scope_output_is_current_and_actor_bound(self):
        self.seed()
        visible = self.call("current-reader-scope", self.request())
        self.assertEqual((visible["clock"], visible["epoch"], visible["scopes"]), (10, 1, ["reader"]))
        with self.assertRaises(ServiceError) as caught:
            self.call("current-reader-scope", self.request() | {"actor": "visitor"})
        self.assertEqual(caught.exception.status, 403)

    def test_expiry_is_exclusive_at_clock(self):
        self.seed()
        self.advance(84)
        self.assertEqual(self.call("current-reader-scope", self.request())["expires"], 85)
        self.advance(85, expected=84)
        with self.assertRaises(ServiceError) as caught:
            self.search()
        self.assertEqual(caught.exception.code, "source_access_denied")

    def test_channel_is_checked_independently_of_source_scope(self):
        self.seed()
        current = self.call("check-reader-scope", self.request() | {"scope": "reader", "channel": "restricted"})
        self.assertTrue(current["scope_allowed"])
        self.assertFalse(current["channel_allowed"])
        self.assertFalse(current["eligible"])
        with self.assertRaises(ServiceError) as caught:
            self.call(self.sample["search"], self.sample["request"] | {"channel": "restricted"})
        self.assertEqual(caught.exception.code, "channel_access_denied")

    def test_emergency_close_supersedes_future_grant(self):
        self.seed()
        pending = self.sample["grant"] | {"epoch": 2, "starts": 30}
        self.call("grant-reader-scope", pending)
        self.assertEqual(self.call("upcoming-reader-scope", self.request())["upcoming"],
                         [{"epoch": 2, "starts": 30, "expires": 85, "state": "active"}])
        self.call("revoke-reader-scope", self.request() | {"epoch": 3, "starts": 10})
        self.advance(31)
        with self.assertRaises(ServiceError) as caught:
            self.call("current-reader-scope", self.request())
        self.assertEqual(caught.exception.status, 403)

    def test_duplicate_and_gap_epochs_are_distinct_failures(self):
        self.seed()
        self.assertEqual(self.call("grant-reader-scope", self.sample["grant"]), {"epoch": 1, "changed": False})
        for patch, code in [({"scopes": ["other"]}, "authority_conflict"), ({"epoch": 4}, "authority_gap")]:
            with self.subTest(code=code), self.assertRaises(ServiceError) as caught:
                self.call("grant-reader-scope", self.sample["grant"] | patch)
            self.assertEqual(caught.exception.code, code)

    def test_classification_excludes_all_private_payloads(self):
        allowed = audience.Permission("reader", "desk", 4, frozenset({"public"}), frozenset(), 20)
        candidate_rows = [(9, {"scope": "private", "record": {"excerpt": "Never export"}}),
                          (2, {"scope": "public", "record": {"excerpt": "Public note"}})]
        visible, blocked = audience.classify(allowed, candidate_rows)
        self.assertTrue(blocked)
        self.assertEqual(visible, candidate_rows[1:])
