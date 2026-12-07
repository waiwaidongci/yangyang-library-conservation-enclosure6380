"""Persist a versioned source catalog and its effective reading clock."""
import json
import re
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError


def ident(raw):
    if not isinstance(raw, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', raw):
        raise ValueError("Expected an identifier of 1–64 characters")
    return raw


def number(raw, minimum=0, maximum=2**31 - 1):
    if type(raw) is not int or not minimum <= raw <= maximum:
        raise ValueError(f"Expected integer between {minimum} and {maximum}")
    return raw


def text(raw, maximum=360):
    if not isinstance(raw, str) or len(raw) > maximum:
        raise ValueError(f"Expected text up to {maximum} characters")
    value = unicodedata.normalize("NFKC", raw).strip()
    if not value or any(unicodedata.category(c) in {"Cc", "Cs"} for c in value):
        raise ValueError("Text is empty or contains control characters")
    return value


def object_(raw, required, optional=()):
    if not isinstance(raw, dict):
        raise ValueError("Expected an object")
    missing = set(required) - raw.keys()
    unexpected = raw.keys() - set(required) - set(optional)
    if missing or unexpected:
        raise ValueError(f"Missing fields {sorted(missing)}; unexpected fields {sorted(unexpected)}")
    return raw


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS collections (
        id TEXT PRIMARY KEY, clock INTEGER NOT NULL, generation INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_heads (
        source TEXT PRIMARY KEY, collection TEXT NOT NULL REFERENCES collections(id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_versions (
        source TEXT NOT NULL REFERENCES source_heads(source), revision INTEGER NOT NULL,
        known_at INTEGER NOT NULL, starts INTEGER NOT NULL, until INTEGER NOT NULL,
        scope TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
        withdrawn INTEGER NOT NULL CHECK(withdrawn IN (0,1)),
        PRIMARY KEY(source, revision)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS source_collections ON source_heads(collection,source)")
    db.execute("CREATE INDEX IF NOT EXISTS known_source_versions ON source_versions(source,known_at,revision)")
    db.execute("""CREATE TABLE IF NOT EXISTS intake_batches (
        collection TEXT NOT NULL REFERENCES collections(id), import_id TEXT NOT NULL,
        digest TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(collection, import_id)
    )""")


def state(db, collection):
    collection = ident(collection)
    row = db.execute("SELECT * FROM collections WHERE id=?", (collection,)).fetchone()
    if row is None:
        raise ServiceError(404, "collection_unknown", "Collection is not registered")
    return dict(row)


def establish(db, data):
    object_(data, ("collection", "clock"))
    collection, clock = ident(data["collection"]), number(data["clock"])
    row = db.execute("SELECT clock FROM collections WHERE id=?", (collection,)).fetchone()
    if row and row["clock"] != clock:
        raise ServiceError(409, "clock_exists", "Advance the existing collection clock")
    db.execute("INSERT OR IGNORE INTO collections VALUES(?,?,0)", (collection, clock))
    return {"collection": collection, "clock": clock}


def advance(db, data):
    object_(data, ("collection", "clock", "expected"))
    seen = state(db, data["collection"])
    target, expected = number(data["clock"]), number(data["expected"])
    if target == seen["clock"] and target >= expected:
        return {"clock": target, "generation": seen["generation"]}
    if seen["clock"] != expected or target < expected:
        raise ServiceError(409, "clock_conflict", "Refresh the current monotonic clock")
    db.execute("UPDATE collections SET clock=?, generation=generation+1 WHERE id=?", (target, seen["id"]))
    return {"clock": target, "generation": seen["generation"] + 1}


def _prepare(raw, validate):
    object_(raw, ("source", "revision", "known_at", "starts", "until", "scope"), ("record", "withdrawn"))
    withdrawn = raw.get("withdrawn", False)
    if type(withdrawn) is not bool or withdrawn == ("record" in raw):
        raise ValueError("Provide either a record or withdrawn=true")
    version = {"source": ident(raw["source"]), "revision": number(raw["revision"], 1),
               "known_at": number(raw["known_at"]), "starts": number(raw["starts"]),
               "scope": ident(raw["scope"]), "withdrawn": withdrawn}
    version["until"] = number(raw["until"], version["starts"] + 1)
    version["record"] = {} if withdrawn else validate(raw["record"])
    return version


def register(db, collection, raw, validate, index):
    version = _prepare(raw, validate)
    source, revision = version["source"], version["revision"]
    digest = payload_hash(version)
    clock = state(db, collection)["clock"]
    holder = db.execute("SELECT collection FROM source_heads WHERE source=?", (source,)).fetchone()
    if holder and holder["collection"] != collection:
        raise ServiceError(409, "source_owned", "Source belongs to another collection")
    known = db.execute("SELECT digest FROM source_versions WHERE source=? AND revision=?",
                       (source, revision)).fetchone()
    if known:
        if known["digest"] != digest:
            raise ServiceError(409, "revision_conflict", "This source revision already carries different contents")
        return {"source": source, "revision": revision, "changed": False}
    old = db.execute("SELECT revision, known_at FROM source_versions WHERE source=? ORDER BY revision DESC LIMIT 1",
                     (source,)).fetchone()
    if revision != (1 if old is None else old["revision"] + 1):
        raise ServiceError(409, "revision_gap", "Register revisions without gaps")
    if version["known_at"] < max(clock, 0 if old is None else old["known_at"]):
        raise ServiceError(409, "arrival_backdated", "Recorded arrivals cannot move backward")
    db.execute("INSERT OR IGNORE INTO source_heads VALUES(?,?)", (source, collection))
    db.execute("INSERT INTO source_versions VALUES(?,?,?,?,?,?,?,?,?)",
               (source, revision, version["known_at"], version["starts"], version["until"],
                version["scope"], encode(version["record"]), digest, int(version["withdrawn"])))
    if not version["withdrawn"]:
        index(db, source, revision, version["record"])
    db.execute("UPDATE collections SET generation=generation+1 WHERE id=?", (collection,))
    return {"source": source, "revision": revision, "changed": True}


def intake(db, data, validate, index):
    object_(data, ("collection", "import_id", "rows"))
    collection = state(db, data["collection"])["id"]
    import_id, rows = ident(data["import_id"]), data["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("Import contains between 1 and 100 rows")
    digest = payload_hash(rows)
    past = db.execute("SELECT digest,result FROM intake_batches WHERE collection=? AND import_id=?",
                      (collection, import_id)).fetchone()
    if past:
        if past["digest"] != digest:
            raise ServiceError(409, "import_conflict", "Import identifier was used for different rows")
        return json.loads(past["result"]) | {"replayed": True}
    accepted, rejected = [], []
    for line, raw in enumerate(rows, 1):
        db.execute("SAVEPOINT source_row")
        try:
            accepted.append(register(db, collection, raw, validate, index))
        except (KeyError, TypeError, ValueError, ServiceError) as exc:
            db.execute("ROLLBACK TO source_row")
            rejected.append({"row": line, "code": exc.code if isinstance(exc, ServiceError) else "invalid_source"})
        finally:
            db.execute("RELEASE source_row")
    result = {"accepted": len(accepted), "rejected": rejected, "sources": accepted}
    db.execute("INSERT INTO intake_batches VALUES(?,?,?,?)", (collection, import_id, digest, encode(result)))
    return result | {"replayed": False}


def active(db, collection, clock):
    query = """SELECT s.* FROM source_heads h JOIN source_versions s ON s.source=h.source
               WHERE h.collection=? AND s.revision=(SELECT max(v.revision)
               FROM source_versions v WHERE v.source=s.source AND v.known_at<=?)
               AND s.withdrawn=0 AND s.starts<=? AND s.until>? ORDER BY s.source"""
    return [dict(row) | {"record": json.loads(row["payload"])}
            for row in db.execute(query, (collection, clock, clock, clock))]
