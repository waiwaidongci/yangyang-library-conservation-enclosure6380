"""Allocate one scarce supplier inquiry across competing enclosure batches."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audience, retrieval, sources, synthesis


# Lost opportunity if the single supplier reply goes elsewhere. Higher is harder to reverse.
LOSS_RANKS = {"procurement_halt": 3, "event_slot": 2, "schedule_slip": 1, "rework": 0}


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS inquiry_allocations (
        collection TEXT NOT NULL REFERENCES collections(id), allocation_id TEXT NOT NULL,
        digest TEXT NOT NULL, chosen TEXT NOT NULL, state TEXT NOT NULL
        CHECK(state IN ('allocated','answered')),
        epoch INTEGER NOT NULL, clock INTEGER NOT NULL,
        payload TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(collection, allocation_id)
    )""")


def _batch_value(raw):
    sources.object_(raw, ("batch", "query", "loss_if_missed", "deadline", "submitted"))
    loss = raw["loss_if_missed"]
    if loss not in LOSS_RANKS:
        raise ValueError(f"Expected one of {', '.join(sorted(LOSS_RANKS))}")
    return {"batch": sources.ident(raw["batch"]), "query": synthesis.query(raw["query"]),
            "loss_if_missed": loss, "deadline": sources.number(raw["deadline"]),
            "submitted": sources.number(raw["submitted"])}


def _request(data):
    sources.object_(data, ("collection", "actor", "channel", "allocation_id", "batches"))
    batches = data["batches"]
    if not isinstance(batches, list) or not 1 <= len(batches) <= 12:
        raise ValueError("Supply between one and twelve batches")
    values = [_batch_value(raw) for raw in batches]
    if len({value["batch"] for value in values}) != len(values):
        raise ValueError("Batch identifiers must not be repeated")
    return {"collection": sources.ident(data["collection"]), "actor": sources.ident(data["actor"]),
            "channel": sources.ident(data["channel"]), "allocation_id": sources.ident(data["allocation_id"]),
            "batches": sorted(values, key=lambda value: value["batch"])}


def _priority(batch):
    # Irreplaceability first; earliest submission is only the final tie-break.
    return (-LOSS_RANKS[batch["loss_if_missed"]], batch["deadline"], batch["submitted"], batch["batch"])


def _candidates(db, state, permission, channel, query):
    visible, hidden = audience.classify(permission, retrieval.eligible(db, state, query))
    ranked = retrieval.score(db, visible, query["words"])
    outcome, fits = synthesis.candidate_decisions(query, ranked, channel, hidden, state["clock"])
    options = []
    if outcome["state"] == "enclosure_matched":
        for fit in fits:
            cited = [retrieval.citation(row, permission) for row in fit["documents"]]
            options.append({"sku": fit["sku"], "material": fit["material"],
                            "surplus_mm2": fit["surplus_mm2"], "rotate": fit["rotate"],
                            "citations": cited})
    return outcome, options


def _build(db, state, permission, request):
    channel = audience.channel(permission, request["channel"])
    entries = []
    for batch in request["batches"]:
        outcome, options = _candidates(db, state, permission, channel, batch["query"])
        entries.append({"batch": batch["batch"], "loss_if_missed": batch["loss_if_missed"],
                        "deadline": batch["deadline"], "submitted": batch["submitted"],
                        "query": batch["query"], "decision": outcome, "candidates": options})
    chosen = min(request["batches"], key=_priority)["batch"]
    return {"allocation_id": request["allocation_id"], "chosen": chosen,
            "state": "allocated", "batches": entries, "channel": channel,
            "authority_epoch": permission.epoch, "clock": state["clock"]}


def _replay(db, request):
    row = db.execute("SELECT digest,response FROM inquiry_allocations WHERE collection=? AND allocation_id=?",
                     (request["collection"], request["allocation_id"])) .fetchone()
    if row is None:
        return None
    if row["digest"] != payload_hash(request):
        raise ServiceError(409, "inquiry_conflict",
                           "This inquiry slot was already used for different batches")
    return json.loads(row["response"])


def allocate(db, data):
    """Allocate the single reply to exactly one batch; retries reuse the stored outcome."""
    request = _request(data)
    state = sources.state(db, request["collection"])
    permission = audience.require(db, state, request["actor"])
    stored = _replay(db, request)
    if stored is not None:
        return stored | {"replayed": True}
    result = _build(db, state, permission, request)
    frozen = {"allocation_id": result["allocation_id"], "chosen": result["chosen"],
              "state": "allocated", "batches": result["batches"],
              "channel": result["channel"], "authority_epoch": result["authority_epoch"],
              "clock": result["clock"]}
    db.execute("INSERT INTO inquiry_allocations VALUES(?,?,?,?,?,?,?,?,?)",
               (request["collection"], request["allocation_id"], payload_hash(request),
                result["chosen"], "allocated", permission.epoch, state["clock"],
                encode(frozen), encode(frozen | {"replayed": True})))
    return result | {"replayed": False}


def _lookup(db, data):
    sources.object_(data, ("collection", "actor", "allocation_id"))
    collection, allocation_id = sources.ident(data["collection"]), sources.ident(data["allocation_id"])
    state = sources.state(db, collection)
    permission = audience.require(db, state, sources.ident(data["actor"]))
    row = db.execute("SELECT * FROM inquiry_allocations WHERE collection=? AND allocation_id=?",
                     (collection, allocation_id)).fetchone()
    if row is None:
        raise ServiceError(404, "inquiry_unknown", "Inquiry slot is not allocated")
    return state, permission, row


def answer(db, data):
    """Record that the supplier replied; the chosen original batch stays frozen."""
    state, permission, row = _lookup(db, data)
    if row["state"] != "answered":
        db.execute("UPDATE inquiry_allocations SET state='answered' WHERE collection=? AND allocation_id=?",
                   (state["id"], row["allocation_id"]))
    stored = json.loads(row["response"])
    return {"allocation_id": row["allocation_id"], "chosen": row["chosen"], "state": "answered",
            "batches": stored["batches"], "authority_epoch": row["epoch"], "clock": row["clock"]}


def reread(db, data):
    """Re-read an allocated or answered slot from the excerpts recorded at allocation."""
    state, permission, row = _lookup(db, data)
    stored = json.loads(row["response"])
    return {"allocation_id": row["allocation_id"], "chosen": row["chosen"], "state": row["state"],
            "batches": stored["batches"], "authority_epoch": row["epoch"],
            "asked_at": row["clock"], "clock": state["clock"],
            "changed": _changed(stored["batches"], state, db)}


def _changed(batches, state, db):
    """Report whether any frozen excerpt would differ under the current catalog."""
    active = {row["source"]: (row["revision"], row["record"]["excerpt"])
              for row in sources.active(db, state["id"], state["clock"])}
    for entry in batches:
        for option in entry["candidates"]:
            for cited in option["citations"]:
                if active.get(cited["source"]) != (cited["revision"], cited["excerpt"]):
                    return True
    return False
