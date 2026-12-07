"""Store questions, optimistic turns and audience-specific handoff receipts."""
from dataclasses import dataclass
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import retrieval, sources


@dataclass(frozen=True)
class Thread:
    id: str
    collection: str
    actor: str
    channel: str
    turn: int

    def request(self, query):
        return {"collection": self.collection, "actor": self.actor, "channel": self.channel, "query": query}


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reader_threads (
        id TEXT PRIMARY KEY, collection TEXT NOT NULL REFERENCES collections(id),
        actor TEXT NOT NULL, channel TEXT NOT NULL, turn INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS reader_turns (
        thread TEXT NOT NULL REFERENCES reader_threads(id), turn INTEGER NOT NULL,
        query TEXT NOT NULL, proof TEXT NOT NULL, epoch INTEGER NOT NULL, clock INTEGER NOT NULL,
        PRIMARY KEY(thread,turn)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS handoff_receipts (
        id TEXT PRIMARY KEY, thread TEXT NOT NULL, turn INTEGER NOT NULL,
        proof TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('draft','sent','cancelled')),
        FOREIGN KEY(thread,turn) REFERENCES reader_turns(thread,turn)
    )""")


def _thread(db, data):
    thread = sources.ident(data["thread"])
    actor = sources.ident(data["actor"])
    row = db.execute("SELECT * FROM reader_threads WHERE id=? AND actor=?", (thread, actor)).fetchone()
    if row is None:
        raise ServiceError(404, "thread_unknown", "Conversation is unavailable")
    return Thread(**dict(row))


def _turn(db, thread, number):
    number = sources.number(number, 1)
    row = db.execute("SELECT * FROM reader_turns WHERE thread=? AND turn=?", (thread.id, number)).fetchone()
    if row is None:
        raise ServiceError(404, "turn_unknown", "Conversation turn is unavailable")
    return dict(row)


def _store(db, thread, number, value):
    db.execute("INSERT INTO reader_turns VALUES(?,?,?,?,?,?)", (thread.id, number, encode(value["query"]),
               value["proof"], value["authority_epoch"], value["clock"]))
    db.execute("UPDATE reader_threads SET turn=? WHERE id=?", (number, thread.id))
    return {"thread": thread.id, "turn": number} | value


def start(db, data):
    sources.object_(data, ("thread", "actor", "collection", "channel", "query"))
    request = retrieval.normalized_request({key: data[key] for key in ("actor", "collection", "channel", "query")})
    identity = sources.ident(data["thread"])
    result = retrieval.answer(db, request)
    known = db.execute("SELECT * FROM reader_threads WHERE id=?", (identity,)).fetchone()
    if known:
        thread = _thread(db, data)
        previous = _turn(db, thread, 1)
        if ((thread.collection, thread.channel) != (request["collection"], request["channel"])
                or previous["query"] != encode(result["query"])):
            raise ServiceError(409, "thread_conflict", "Conversation identifier already has another question")
        return {"thread": identity, "turn": 1, "changed": previous["proof"] != result["proof"]} | result
    db.execute("INSERT INTO reader_threads VALUES(?,?,?,?,0)",
               (identity, request["collection"], request["actor"], request["channel"]))
    return _store(db, _thread(db, data), 1, result)


def follow(db, data):
    sources.object_(data, ("thread", "actor", "expected_turn", "changes"))
    thread = _thread(db, data)
    number = sources.number(data["expected_turn"], 1)
    previous = _turn(db, thread, thread.turn)
    query = json.loads(previous["query"])
    changes = data["changes"]
    if not isinstance(changes, dict) or not changes or changes.keys() - query.keys():
        raise ValueError("Refine one or more existing question fields")
    if number != thread.turn:
        raise ServiceError(409, "turn_conflict", "Refresh the conversation before asking a follow-up")
    result = retrieval.answer(db, thread.request(query | changes))
    return _store(db, thread, number + 1, result)


def reread(db, data):
    sources.object_(data, ("thread", "actor", "turn"))
    thread = _thread(db, data)
    saved = _turn(db, thread, data["turn"])
    result = retrieval.answer(db, thread.request(json.loads(saved["query"])))
    return {"thread": thread.id, "turn": saved["turn"], "changed": result["proof"] != saved["proof"],
            "saved_epoch": saved["epoch"], "asked_at": saved["clock"]} | result


def prepare(db, data):
    sources.object_(data, ("thread", "actor", "turn", "receipt"))
    thread, receipt = _thread(db, data), sources.ident(data["receipt"])
    saved = _turn(db, thread, data["turn"])
    current = retrieval.answer(db, thread.request(json.loads(saved["query"])))
    if current["proof"] != saved["proof"] or not current["decision"]["handoff"]:
        raise ServiceError(409, "handoff_unavailable", "Refresh and resolve the evidence before handoff")
    known = db.execute("SELECT * FROM handoff_receipts WHERE id=?", (receipt,)).fetchone()
    if known:
        if (known["thread"], known["turn"], known["proof"]) != (thread.id, saved["turn"], saved["proof"]):
            raise ServiceError(409, "receipt_conflict", "Handoff identifier already reserved")
        status = known["state"]
    else:
        db.execute("INSERT INTO handoff_receipts VALUES(?,?,?,?,'draft')",
                   (receipt, thread.id, saved["turn"], saved["proof"]))
        status = "draft"
    return {"receipt": receipt, "state": status, "turn": saved["turn"]}


def issue(db, data):
    sources.object_(data, ("thread", "actor", "receipt"))
    thread, receipt = _thread(db, data), sources.ident(data["receipt"])
    row = db.execute("SELECT * FROM handoff_receipts WHERE id=? AND thread=?", (receipt, thread.id)).fetchone()
    if row is None:
        raise ServiceError(404, "handoff_unknown", "Handoff is unavailable")
    if row["state"] == "cancelled":
        raise ServiceError(410, "handoff_cancelled", "Handoff was cancelled")
    saved = _turn(db, thread, row["turn"])
    current = retrieval.answer(db, thread.request(json.loads(saved["query"])))
    if current["proof"] != row["proof"] or not current["decision"]["handoff"]:
        raise ServiceError(410, "handoff_stale", "The handoff evidence or its access has changed")
    db.execute("UPDATE handoff_receipts SET state='sent' WHERE id=?", (receipt,))
    return {"receipt": receipt, "state": "sent", "turn": saved["turn"], "decision": current["decision"],
            "citations": current["citations"], "token": payload_hash({"receipt": receipt, "proof": row["proof"]})}


def cancel(db, data):
    sources.object_(data, ("thread", "actor", "receipt"))
    thread, receipt = _thread(db, data), sources.ident(data["receipt"])
    row = db.execute("SELECT state FROM handoff_receipts WHERE id=? AND thread=?", (receipt, thread.id)).fetchone()
    if row is None:
        raise ServiceError(404, "handoff_unknown", "Handoff is unavailable")
    if row["state"] == "sent":
        raise ServiceError(409, "handoff_sent", "An issued handoff cannot be cancelled")
    db.execute("UPDATE handoff_receipts SET state='cancelled' WHERE id=?", (receipt,))
    return {"receipt": receipt, "state": "cancelled"}
