"""Apply source-backed business rules and produce an extractive decision."""
from . import sources


def _base_record(raw, required, optional=()):
    sources.object_(raw, ("title", "excerpt", *required), optional)
    return {"title": sources.text(raw["title"], 180), "excerpt": sources.text(raw["excerpt"], 1800)}


def _query(raw, required, optional=()):
    sources.object_(raw, ("words", *required), optional)
    if not isinstance(raw["words"], str):
        raise ValueError("words must be a string")
    words = sources.text(raw["words"], 160) if raw["words"].strip() else ""
    return {"words": words}


def _choice(value, choices):
    if value not in choices:
        raise ValueError(f"Expected one of {', '.join(choices)}")
    return value


def _list(raw, parser, minimum=1, maximum=24):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Supply between {minimum} and {maximum} list values")
    values = [parser(value) for value in raw]
    if len(set(values)) != len(values):
        raise ValueError("List entries must not be repeated")
    return sorted(values)


def _result(state, handoff, **fields):
    return {"state": state, "handoff": handoff} | fields


def _unavailable():
    return _result("evidence_unavailable", False), []


def _sorted_unique(rows):
    return list({row["source"]: row for row in rows}.values())


def adjudicate(question, candidates, channel, hidden, clock):
    """Reject oversized proofs and enforce provenance for all selected excerpts."""
    outcome, references = decide(question, candidates, channel, hidden, clock)
    if not isinstance(outcome["state"], str) or type(outcome["handoff"]) is not bool:
        raise RuntimeError("Decision state is invalid")
    selected = _sorted_unique(references)
    available = {item["source"]: item for _, item in candidates}
    if any(available.get(item["source"]) != item for item in selected):
        raise RuntimeError("Decision returned a citation outside the eligible sources")
    if len(selected) > 64:
        return _result("proof_too_broad", False, requested_refinement=True), []
    if outcome["handoff"] and not selected:
        raise RuntimeError("An issuable decision requires a source excerpt")
    return outcome, selected


def subject_tokens(record):
    """Return ranked fields with zero-length optional values omitted."""
    return [(value, weight) for value, weight in index_terms(record) if value]

CHANNELS = ("archive-desk", "supplier-inquiry")
SUBSTRATES = ("photograph", "paper", "parchment", "textile")
KINDS = ("archive-spec", "supplier-sheet")


def _dimension(raw):
    sources.object_(raw, ("width", "height", "unit"))
    unit = _choice(raw["unit"], ("mm", "cm"))
    scale = 10 if unit == "cm" else 1
    return {"width": sources.number(raw["width"], 1, 4000 // scale) * scale,
            "height": sources.number(raw["height"], 1, 4000 // scale) * scale, "unit": "mm"}


def validate(raw):
    value = _base_record(raw, ("material", "kind", "substrates", "humidity", "size", "sku", "orientation"))
    kind = _choice(raw["kind"], KINDS)
    if kind == "archive-spec" and raw["sku"] != "none":
        raise ValueError("An archive specification must not override the supplier SKU")
    return value | {"material": sources.ident(raw["material"]), "kind": kind,
                    "substrates": _list(raw["substrates"], lambda item: _choice(item, SUBSTRATES)),
                    "humidity": sources.number(raw["humidity"], 1, 100), "size": _dimension(raw["size"]),
                    "sku": sources.ident(raw["sku"]), "orientation": _choice(raw["orientation"], ("fixed", "rotate"))}


def query(raw):
    value = _query(raw, ("substrate", "humidity", "object", "clearance", "fit"))
    return value | {"substrate": _choice(raw["substrate"], SUBSTRATES), "humidity": sources.number(raw["humidity"], 1, 100),
                    "object": _dimension(raw["object"]), "clearance": sources.number(raw["clearance"], 0, 150),
                    "fit": _choice(raw["fit"], ("fixed", "rotate"))}


def index_terms(record):
    return [(record["material"], 5), (record["sku"], 4), (" ".join(record["substrates"]), 3),
            (record["kind"], 2), (record["orientation"], 1)]


def match(question, record, clock):
    if question["substrate"] not in record["substrates"]:
        return None
    return 8 - len(record["substrates"])


def _placement(question, spec, sheet):
    size = sheet["size"]
    obj = question["object"]
    gap = 2 * question["clearance"]
    widths = [(obj["width"] + gap, obj["height"] + gap, False)]
    if (spec["orientation"], sheet["orientation"], question["fit"]) == ("rotate",) * 3:
        widths.append((obj["height"] + gap, obj["width"] + gap, True))
    fits = {}
    for needed_width, needed_height, rotated in widths:
        max_width, max_height = min(size["width"], spec["size"]["width"]), min(size["height"], spec["size"]["height"])
        if max_width >= needed_width and max_height >= needed_height:
            fits[rotated] = size["width"] * size["height"] - needed_width * needed_height
    return fits


def _common_placement(question, guidance, sheet):
    choices = [_placement(question, spec["record"], sheet) for spec in guidance]
    orientations = {False, True}
    for allowed in choices:
        orientations.intersection_update(allowed)
    if not orientations:
        return None
    rotated = min(orientations)
    surplus = max(allowed[rotated] for allowed in choices)
    return surplus, rotated


def _documented_fits(question, candidates, channel, hidden):
    """Collect every fit and the documents that were actually examined."""
    if channel not in CHANNELS or hidden or not candidates:
        return "evidence_unavailable", [], [], []
    group = {}
    for _, item in candidates:
        record = item["record"]
        group.setdefault(record["material"], {name: [] for name in KINDS})[record["kind"]].append(item)
    fit, incomplete, considered = [], [], []
    for material, documents in sorted(group.items()):
        guidance, sheets = documents["archive-spec"], documents["supplier-sheet"]
        if not guidance or not sheets:
            incomplete.extend(guidance + sheets)
            continue
        for sheet in sheets:
            record = sheet["record"]
            if any(question["humidity"] > obj["record"]["humidity"] for obj in guidance + [sheet]):
                considered.extend(guidance + [sheet])
                continue
            placement = _common_placement(question, guidance, record)
            if placement is not None:
                extra, rotated = placement
                fit.append({"surplus_mm2": extra, "material": material, "sku": record["sku"],
                            "source": sheet["source"], "rotate": rotated,
                            "documents": _sorted_unique(guidance + [sheet])})
            else:
                considered.extend(guidance + [sheet])
    if fit:
        return "enclosure_matched", fit, incomplete, considered
    if incomplete and not considered:
        return "specification_chain_incomplete", [], incomplete, considered
    return "no_documented_fit", [], incomplete, considered


def decide(question, candidates, channel, hidden, clock):
    state, fit, incomplete, considered = _documented_fits(question, candidates, channel, hidden)
    if state == "enclosure_matched":
        extra, material, sku, _, rotated, docs = min(
            ((item["surplus_mm2"], item["material"], item["sku"], item["source"],
              item["rotate"], item["documents"]) for item in fit), key=lambda item: item[:4])
        return _result(state, True, material=material, sku=sku, rotate=rotated,
                       surplus_mm2=extra, substrate=question["substrate"]), _sorted_unique(docs)
    if state == "evidence_unavailable":
        return _unavailable()
    docs = incomplete if state == "specification_chain_incomplete" else considered
    return _result(state, False), _sorted_unique(docs)


def candidate_decisions(question, candidates, channel, hidden, clock):
    """Return every documented fit using the same stable rule as ``decide``."""
    state, fit, incomplete, considered = _documented_fits(question, candidates, channel, hidden)
    ordered = sorted(fit, key=lambda item: (item["surplus_mm2"], item["material"],
                                            item["sku"], item["source"]))
    if state == "enclosure_matched":
        return _result(state, True, substrate=question["substrate"]), ordered
    if state == "evidence_unavailable":
        return _unavailable()
    docs = incomplete if state == "specification_chain_incomplete" else considered
    return _result(state, False), _sorted_unique(docs)
