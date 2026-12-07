"""Build Unicode postings and produce versioned citations from eligible sources."""
from collections import Counter
import math
import re
import unicodedata

from ..codec import payload_hash
from . import audience, sources, synthesis


TOKEN = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+", re.UNICODE)


def tokens(value):
    folded = unicodedata.normalize("NFKD", value).casefold()
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return TOKEN.findall(plain)


def postings(record):
    frequency = Counter()
    for value, weight in [(record["title"], 3), (record["excerpt"], 1), *synthesis.subject_tokens(record)]:
        for term, count in Counter(tokens(value)).items():
            frequency[term] += min(count, 6) * weight
    return frequency


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS postings (
        source TEXT NOT NULL, revision INTEGER NOT NULL, term TEXT NOT NULL,
        frequency INTEGER NOT NULL CHECK(frequency>0), PRIMARY KEY(source,revision,term),
        FOREIGN KEY(source,revision) REFERENCES source_versions(source,revision)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS postings_token ON postings(term,source,revision)")


def index(db, source, revision, record):
    db.executemany("INSERT INTO postings VALUES(?,?,?,?)",
                   ((source, revision, term, frequency) for term, frequency in sorted(postings(record).items())))


def score(db, rows, query_text):
    terms = sorted(set(tokens(query_text)))
    if not terms:
        return sorted(rows, key=lambda pair: (-pair[0], pair[1]["source"]))
    keys = {(row["source"], row["revision"]) for _, row in rows}
    frequencies = {}
    totals = Counter()
    marks = ",".join("?" for _ in terms)
    for hit in db.execute(f"SELECT * FROM postings WHERE term IN ({marks})", terms):
        key = hit["source"], hit["revision"]
        if key in keys:
            frequencies.setdefault(key, {})[hit["term"]] = hit["frequency"]
            totals[hit["term"]] += 1
    n_docs = len(rows)
    result = []
    for specificity, row in rows:
        key = row["source"], row["revision"]
        lexical = sum((1 + math.log(frequency)) * math.log1p(n_docs / totals[term])
                      for term, frequency in frequencies.get(key, {}).items())
        result.append((specificity, round(lexical, 8), row))
    result.sort(key=lambda item: (-item[0], -item[1], item[2]["source"]))
    return [(specificity, row) for specificity, _, row in result]


def eligible(db, state, query):
    rows = []
    for row in sources.active(db, state["id"], state["clock"]):
        match = synthesis.match(query, row["record"], state["clock"])
        if match is not None:
            rows.append((match, row))
    return rows


def citation(row, permission):
    return {"source": row["source"], "revision": row["revision"],
            "title": row["record"]["title"], "excerpt": row["record"]["excerpt"],
            "fingerprint": payload_hash({"collection": permission.collection, "epoch": permission.epoch,
                                         "actor": permission.actor, "digest": row["digest"]})}


def normalized_request(data):
    sources.object_(data, ("collection", "actor", "channel", "query"))
    return {"collection": sources.ident(data["collection"]), "actor": sources.ident(data["actor"]),
            "channel": sources.ident(data["channel"]), "query": synthesis.query(data["query"])}


def answer(db, data):
    request = normalized_request(data)
    state = sources.state(db, request["collection"])
    permission = audience.require(db, state, request["actor"])
    channel = audience.channel(permission, request["channel"])
    query = request["query"]
    visible, hidden = audience.classify(permission, eligible(db, state, query))
    ranked = score(db, visible, query["words"])
    outcome, cited = synthesis.adjudicate(query, ranked, channel, hidden, state["clock"])
    citations = [citation(row, permission) for row in cited]
    stable = {"authority_epoch": permission.epoch, "channel": channel, "query": query,
              "decision": outcome, "citations": citations}
    return stable | {"clock": state["clock"], "catalog_generation": state["generation"],
                     "proof": payload_hash(stable)}


def verify_citation(db, request, fingerprint):
    fingerprint = sources.text(fingerprint, 64)
    inline = answer(db, request)
    for current in inline["citations"]:
        if current["fingerprint"] == fingerprint:
            return {"valid": True, "citation": current, "authority_epoch": inline["authority_epoch"]}
    return {"valid": False, "authority_epoch": inline["authority_epoch"]}


def compare_queries(db, data):
    sources.object_(data, ("collection", "actor", "channel", "query", "against"))
    standard = {key: data[key] for key in ("collection", "actor", "channel", "query")}
    first = answer(db, standard)
    second = answer(db, standard | {"query": data["against"]})
    first_sources = {(item["source"], item["revision"]) for item in first["citations"]}
    second_sources = {(item["source"], item["revision"]) for item in second["citations"]}
    return {"before": first["decision"], "after": second["decision"],
            "shared": [{"source": source, "revision": revision} for source, revision in
                       sorted(first_sources & second_sources)],
            "epoch": first["authority_epoch"], "clock": first["clock"]}


def query_coverage(db, data):
    """Expose lexical diagnostics for cited visible records only."""
    inline = answer(db, data)
    terms = set(tokens(inline["query"]["words"]))
    coverage = []
    for current in inline["citations"]:
        counts = {row["term"]: row["frequency"] for row in db.execute(
            "SELECT term,frequency FROM postings WHERE source=? AND revision=?",
            (current["source"], current["revision"]),
        ) if row["term"] in terms}
        coverage.append({"source": current["source"], "revision": current["revision"],
                         "matched": sorted(counts), "missing": sorted(terms - counts.keys()),
                         "weighted_matches": sum(counts.values())})
    return {"coverage": coverage, "catalog_generation": inline["catalog_generation"],
            "authority_epoch": inline["authority_epoch"]}


def question_digest(db, data):
    """Refresh several open operator questions against one committed snapshot."""
    sources.object_(data, ("collection", "actor", "channel", "queries"))
    queries = data["queries"]
    if not isinstance(queries, list) or not 1 <= len(queries) <= 12:
        raise ValueError("Supply between one and twelve questions")
    common = {key: data[key] for key in ("collection", "actor", "channel")}
    entries = []
    for position, query in enumerate(queries, 1):
        result = answer(db, common | {"query": query})
        entries.append({"position": position, "state": result["decision"]["state"],
                        "handoff": result["decision"]["handoff"], "proof": result["proof"]})
    return {"authority_epoch": result["authority_epoch"], "clock": result["clock"], "questions": entries}
