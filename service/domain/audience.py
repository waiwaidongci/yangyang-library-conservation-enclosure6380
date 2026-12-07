"""Apply audience epochs and re-evaluate source scopes at the current clock."""
from dataclasses import dataclass
import json

from ..codec import encode
from ..errors import ServiceError
from . import sources


@dataclass(frozen=True)
class Permission:
    actor: str
    collection: str
    epoch: int
    scopes: frozenset[str]
    channels: frozenset[str]
    expires: int

    def permits(self, scope):
        return scope in self.scopes

    def permits_channel(self, channel):
        return channel in self.channels


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS authority (
        collection TEXT NOT NULL REFERENCES collections(id), actor TEXT NOT NULL,
        epoch INTEGER NOT NULL, starts INTEGER NOT NULL, expires INTEGER NOT NULL,
        scopes TEXT NOT NULL, channels TEXT NOT NULL, closed INTEGER NOT NULL CHECK(closed IN (0,1)),
        PRIMARY KEY(collection, actor, epoch)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS authority_window ON authority(collection,actor,starts,epoch)")


def _identifiers(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 24:
        raise ValueError("Supply between one and 24 scope or channel identifiers")
    result = sorted({sources.ident(item) for item in raw})
    if len(result) != len(raw):
        raise ValueError("Scope and channel identifiers must be unique")
    return result


def _row(db, collection, actor, clock=None):
    if clock is None:
        return db.execute("""SELECT * FROM authority WHERE collection=? AND actor=?
                             ORDER BY epoch DESC LIMIT 1""", (collection, actor)).fetchone()
    return db.execute("""SELECT * FROM authority WHERE collection=? AND actor=? AND starts<=?
                         ORDER BY epoch DESC LIMIT 1""", (collection, actor, clock)).fetchone()


def _apply(db, collection, actor, epoch, starts, expires, scopes, channels, closed):
    state = sources.state(db, collection)
    record = (collection, actor, epoch, starts, expires, encode(scopes), encode(channels), int(closed))
    known = db.execute("SELECT * FROM authority WHERE collection=? AND actor=? AND epoch=?",
                       (collection, actor, epoch)).fetchone()
    if known:
        if tuple(known) != record:
            raise ServiceError(409, "authority_conflict", "Permission epoch is immutable")
        return {"epoch": epoch, "changed": False}
    latest = _row(db, collection, actor)
    expected = latest["epoch"] + 1 if latest else 1
    if epoch != expected:
        raise ServiceError(409, "authority_gap", "Grant epochs must increase by one")
    if starts < state["clock"]:
        raise ServiceError(409, "authority_backdated", "Permission changes cannot be backdated")
    if closed and latest is None:
        raise ServiceError(404, "authority_missing", "No permission exists for this operator")
    db.execute("INSERT INTO authority VALUES(?,?,?,?,?,?,?,?)", record)
    return {"epoch": epoch, "changed": True}


def grant(db, data):
    sources.object_(data, ("collection", "actor", "epoch", "starts", "expires", "scopes", "channels"))
    start = sources.number(data["starts"])
    return _apply(db, sources.ident(data["collection"]), sources.ident(data["actor"]),
                  sources.number(data["epoch"], 1), start, sources.number(data["expires"], start + 1),
                  _identifiers(data["scopes"]), _identifiers(data["channels"]), False)


def revoke(db, data):
    sources.object_(data, ("collection", "actor", "epoch", "starts"))
    start = sources.number(data["starts"])
    return _apply(db, sources.ident(data["collection"]), sources.ident(data["actor"]),
                  sources.number(data["epoch"], 1), start, start, [], [], True)


def require(db, state, actor):
    actor = sources.ident(actor)
    row = _row(db, state["id"], actor, state["clock"])
    if row is None or row["closed"] or row["expires"] <= state["clock"]:
        raise ServiceError(403, "source_access_denied", "No current guide access is available")
    return Permission(actor, state["id"], row["epoch"], frozenset(json.loads(row["scopes"])),
                      frozenset(json.loads(row["channels"])), row["expires"])


def channel(permission, requested):
    requested = sources.ident(requested)
    if not permission.permits_channel(requested):
        raise ServiceError(403, "channel_access_denied", "Channel is outside the current grant")
    return requested


def view(db, data):
    sources.object_(data, ("collection", "actor"))
    state = sources.state(db, data["collection"])
    current = require(db, state, data["actor"])
    return {"epoch": current.epoch, "clock": state["clock"], "expires": current.expires,
            "scopes": sorted(current.scopes), "channels": sorted(current.channels)}


def classify(permission, ranked):
    """Discard hidden evidence before any score or quotation is computed."""
    visible, hidden = [], False
    for score, row in ranked:
        if permission.permits(row["scope"]):
            visible.append((score, row))
        else:
            hidden = True
    return visible, hidden


def check_scope(db, data):
    sources.object_(data, ("collection", "actor", "scope", "channel"))
    state = sources.state(db, data["collection"])
    permission = require(db, state, data["actor"])
    scope, requested_channel = sources.ident(data["scope"]), sources.ident(data["channel"])
    permitted_scope = permission.permits(scope)
    permitted_channel = permission.permits_channel(requested_channel)
    return {"scope": scope, "channel": requested_channel, "scope_allowed": permitted_scope,
            "channel_allowed": permitted_channel, "eligible": permitted_scope and permitted_channel,
            "epoch": permission.epoch, "expires": permission.expires}


def upcoming(db, data):
    """Show scheduled changes that can supersede the reader's current grant."""
    sources.object_(data, ("collection", "actor"), ("limit",))
    state = sources.state(db, data["collection"])
    current = require(db, state, data["actor"])
    limit = sources.number(data.get("limit", 10), 1, 30)
    rows = db.execute("""SELECT epoch, starts, expires, closed FROM authority
                         WHERE collection=? AND actor=? AND starts>? AND epoch>?
                         ORDER BY starts,epoch DESC LIMIT ?""",
                      (current.collection, current.actor, state["clock"], current.epoch, limit)).fetchall()
    effective = []
    highest = current.epoch
    for row in rows:
        if row["epoch"] > highest:
            highest = row["epoch"]
            effective.append({"epoch": highest, "starts": row["starts"], "expires": row["expires"],
                              "state": "closed" if row["closed"] else "active"})
    return {"epoch": current.epoch, "clock": state["clock"], "upcoming": effective}
