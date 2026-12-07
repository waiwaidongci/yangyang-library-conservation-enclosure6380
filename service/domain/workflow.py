"""Integrate live source ingestion, audience decisions and evidence handoffs."""
from . import audience, conversations, inquiries, retrieval, sources, synthesis


def configure(db):
    sources.configure(db)
    audience.configure(db)
    retrieval.configure(db)
    conversations.configure(db)
    inquiries.configure(db)


def import_sources(db, data):
    return sources.intake(db, data, synthesis.validate, retrieval.index)


def check_citation(db, data):
    request = {key: value for key, value in data.items() if key != "fingerprint"}
    return retrieval.verify_citation(db, request, data["fingerprint"])


ACTIONS = {
    "establish-collection": sources.establish,
    "advance-reading-clock": sources.advance,
    "register-enclosure-references": import_sources,
    "grant-reader-scope": audience.grant,
    "revoke-reader-scope": audience.revoke,
    "current-reader-scope": audience.view,
    "check-reader-scope": audience.check_scope,
    "upcoming-reader-scope": audience.upcoming,
    "find-documented-enclosure": retrieval.answer,
    "compare-questions": retrieval.compare_queries,
    "check-citation": check_citation,
    "citation-coverage": retrieval.query_coverage,
    "refresh-question-set": retrieval.question_digest,
    "open-enclosure-inquiry": conversations.start,
    "refine-question": conversations.follow,
    "reread-answer": conversations.reread,
    "prepare-handoff": conversations.prepare,
    "issue-handoff": conversations.issue,
    "cancel-handoff": conversations.cancel,
    "allocate-enclosure-inquiry": inquiries.allocate,
    "answer-enclosure-inquiry": inquiries.answer,
    "reread-enclosure-inquiry": inquiries.reread,
}

REPLAY_ACTIONS = set()
