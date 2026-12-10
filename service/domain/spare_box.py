"""Spare-tile box orders for a two-cell tactile map trip.

The flow ties the existing layout recommendation/evidence revision to a box
that may carry several candidate tiles per map cell.  Batch release chances are
known only as intervals (plus optional joint all-release ranges); couplings the
warehouse cannot state stay unknown.  Every box order therefore reports the
tight robust success floor produced by :mod:`service.domain.release_model` and
the witness situation proportions attaining it.

Before departure a keeper may lead-seal one box line.  The seal is an immutable
custody snapshot read back by seal tag; late range corrections only affect
later reconfiguration of the same box number, while the sealed line keeps
occupying weight and can never be removed through a reconfigure.
"""
import json
import time
import uuid
from fractions import Fraction

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import dispatches, inventory as inputs, observations, tile_layout as layout
from .release_model import as_fraction, robust_floor

__all__ = ("ACTIONS", "MUTATING_ACTIONS", "configure", "publish_ranges",
           "inspect_ranges", "list_range_versions", "plan", "issue_order",
           "inspect_order", "inspect_guarantee", "list_orders",
           "seal_tile", "read_seal", "reconfigure")

DEFAULT_SCOPE = "default"
MAX_PLACEMENTS = 20000
MAX_BOX_TILES = 12
MAX_EVALUATED_BOXES = 20000


# ---------------------------------------------------------------------------
# Permissive input helpers (the action contract accepts the story's aliases)
# ---------------------------------------------------------------------------

def pick(data, names, default=None):
    for name in names:
        if isinstance(data, dict) and name in data and data[name] is not None:
            return data[name]
    return default


def as_int(value, name, minimum=0, maximum=10 ** 12):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and value.is_integer():
        result = int(value)
    else:
        raise ValueError(f"{name} must be an integer")
    if not minimum <= result <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return result


def as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "yes", "1", "on", "封存", "是"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "no", "0", "off", "否"):
        return False
    raise ValueError("expected a boolean")


def at_time(data, names=("at", "observed_at", "sealed_at", "created_at", "timestamp"), default=None):
    value = pick(data, names)
    if value is None:
        return default if default is not None else int(time.time())
    return inputs.timestamp(value, "at")


def json_number(value):
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return value.numerator
        return round(float(value), 9)
    return value


def cheng_value(probability):
    """Probability fraction expressed in 成 (tenths); integral when possible."""
    value = probability * 10
    return json_number(value)


# ---------------------------------------------------------------------------
# Warehouse release-range sheets
# ---------------------------------------------------------------------------

def probability_bound(value, name):
    """Parse a warehouse chance bound.

    Fractions and decimals are in ``[0, 1]``; integer-ish values in
    ``(1, 100]`` are accepted as percent (``50`` means ``0.5``).
    """
    fraction = as_fraction(value)
    if fraction > 1 and fraction <= 100:
        fraction = fraction / 100
    if not 0 <= fraction <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return fraction


def normalize_ranges(document):
    """Normalise a warehouse range document.

    Returns ``(batches, joints)`` where batches maps lower-cased lot ids to
    ``{"low": Fraction, "high": Fraction, "embargo": bool}`` and joints is a
    list of ``{"id", "lots": tuple[str], "low", "high"}``.
    """
    if isinstance(document, list):
        raw_batches, raw_joints = document, []
    elif isinstance(document, dict):
        raw_batches = pick(document, ("batches", "batch_ranges", "lots", "release_batches",
                                      "range_rows", "ranges"), [])
        raw_joints = pick(document, ("joint_ranges", "joints", "joint_release", "groups",
                                   "all_release_ranges"), [])
        if isinstance(raw_batches, dict):
            expanded = []
            for lot, spec in raw_batches.items():
                if isinstance(spec, dict):
                    expanded.append({"lot": lot, **spec})
                elif isinstance(spec, (list, tuple)) and len(spec) == 2:
                    expanded.append({"lot": lot, "low": spec[0], "high": spec[1]})
                else:
                    expanded.append({"lot": lot, "low": spec, "high": spec})
            raw_batches = expanded
    else:
        raise ValueError("Release ranges must be an object or a list of batches")

    if not isinstance(raw_batches, list) or not raw_batches:
        raise ValueError("Release ranges require at least one batch")
    if not isinstance(raw_joints, list):
        raise ValueError("joint_ranges must be a list")

    batches = {}
    for index, row in enumerate(raw_batches):
        if not isinstance(row, dict):
            raise ValueError(f"batch range #{index + 1} must be an object")
        lot = inputs.token(pick(row, ("lot", "lot_id", "batch", "batch_id", "id")), "lot").lower()
        low = probability_bound(pick(row, ("release_low", "low", "min", "release_min", "lower",
                                           "p_low", "probability_low"), 0), f"{lot}.low")
        high = probability_bound(pick(row, ("release_high", "high", "max", "release_max", "upper",
                                            "p_high", "probability_high"), 1), f"{lot}.high")
        if low > high:
            raise ValueError(f"Release range for {lot} has lower bound above upper bound")
        embargo = as_bool(pick(row, ("embargo", "sealed", "quarantined", "blocked", "hold")), False) or high == 0
        batches[lot] = {"low": low, "high": high, "embargo": embargo}

    joints = []
    for index, row in enumerate(raw_joints):
        if not isinstance(row, dict):
            raise ValueError(f"joint range #{index + 1} must be an object")
        members = pick(row, ("lots", "batches", "members", "group", "lot_ids"))
        if isinstance(members, str):
            members = [members]
        if not isinstance(members, (list, tuple)) or len(members) < 2:
            raise ValueError("A joint all-release range needs at least two lots")
        lots = tuple(inputs.token(member, "joint lot").lower() for member in members)
        if len(set(lots)) != len(lots):
            raise ValueError("Joint range repeats a lot")
        low = probability_bound(pick(row, ("all_release_low", "joint_low", "low", "min"), 0),
                                "joint.low")
        high = probability_bound(pick(row, ("all_release_high", "joint_high", "high", "max"), 1),
                                 "joint.high")
        if low > high:
            raise ValueError(f"Joint range for {'+'.join(lots)} is invalid")
        joint_id = str(pick(row, ("id", "group", "name", "group_id"), "+".join(lots)))
        joints.append({"id": joint_id, "lots": lots, "low": low, "high": high})
    return batches, joints


def ranges_canonical(batches, joints):
    return {
        "batches": {lot: {"low": str(item["low"]), "high": str(item["high"]),
                          "embargo": item["embargo"]}
                    for lot, item in sorted(batches.items())},
        "joint_ranges": [{"id": joint["id"], "lots": list(joint["lots"]),
                          "low": str(joint["low"]), "high": str(joint["high"])}
                         for joint in sorted(joints, key=lambda j: j["id"])],
    }


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_range_sheets (
            scope TEXT PRIMARY KEY, active_revision INTEGER NOT NULL, at INTEGER NOT NULL,
            payload TEXT NOT NULL, digest TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS release_range_history (
            scope TEXT NOT NULL, revision INTEGER NOT NULL, at INTEGER NOT NULL,
            payload TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(scope, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_box_orders (
            box_id TEXT PRIMARY KEY, request_id TEXT, scope TEXT NOT NULL,
            ranges_source TEXT NOT NULL, ranges_revision INTEGER,
            stream TEXT, revision INTEGER, inventory_version INTEGER,
            criteria TEXT NOT NULL, targets TEXT NOT NULL, order_revision INTEGER NOT NULL,
            status TEXT NOT NULL, packing TEXT NOT NULL, totals TEXT NOT NULL,
            guarantee TEXT NOT NULL, ranges TEXT NOT NULL, decision TEXT NOT NULL DEFAULT '{}',
            review_tiles TEXT NOT NULL DEFAULT '[]',
            digest TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_box_lines (
            box_id TEXT NOT NULL REFERENCES spare_box_orders(box_id),
            tile TEXT NOT NULL, cell TEXT, lot TEXT NOT NULL, weight INTEGER NOT NULL,
            sealed INTEGER NOT NULL DEFAULT 0, seal_id TEXT,
            PRIMARY KEY(box_id, tile)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spare_box_versions (
            box_id TEXT NOT NULL, revision INTEGER NOT NULL, at INTEGER NOT NULL,
            packing TEXT NOT NULL, totals TEXT NOT NULL, guarantee TEXT NOT NULL,
            ranges_revision INTEGER, PRIMARY KEY(box_id, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS box_seals (
            seal_id TEXT PRIMARY KEY, box_id TEXT NOT NULL REFERENCES spare_box_orders(box_id),
            tile TEXT NOT NULL, request_id TEXT, sealed_at INTEGER NOT NULL,
            tile_snapshot TEXT NOT NULL, box_snapshot TEXT NOT NULL,
            ranges_scope TEXT, ranges_revision INTEGER, digest TEXT NOT NULL,
            UNIQUE(box_id, tile)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS box_mutations (
            mutation_id TEXT PRIMARY KEY, box_id TEXT NOT NULL, action TEXT NOT NULL,
            digest TEXT NOT NULL, response TEXT NOT NULL, at INTEGER NOT NULL
        )
    """)


def _range_document_from_data(data):
    nested = pick(data, ("release_ranges", "ranges", "warehouse_ranges", "release_forecast",
                         "forecast", "range_document"))
    return nested if nested is not None else data


def publish_ranges(db, data):
    document = _range_document_from_data(data)
    batches, joints = normalize_ranges(document)
    canonical = ranges_canonical(batches, joints)
    digest = payload_hash(canonical)
    scope = inputs.token(pick(data, ("scope", "range_scope"), DEFAULT_SCOPE), "scope")
    at = at_time(data, ("at", "observed_at", "published_at"))
    requested_revision = pick(data, ("revision", "range_revision", "version"))
    history_max = db.execute("SELECT coalesce(max(revision),0) AS m FROM release_range_history WHERE scope=?",
                             (scope,)).fetchone()["m"]
    active = db.execute("SELECT * FROM release_range_sheets WHERE scope=?", (scope,)).fetchone()

    if requested_revision is not None:
        revision = as_int(requested_revision, "revision", 1)
        prior = db.execute("SELECT digest FROM release_range_history WHERE scope=? AND revision=?",
                           (scope, revision)).fetchone()
        if prior is not None:
            if prior["digest"] != digest:
                raise ServiceError(409, "range_revision_conflict",
                                   "Range revision already names different warehouse bounds")
            return _range_summary(scope, revision, at if active is None else active["at"],
                                   canonical, digest, replayed=True)
        expected = history_max + 1
        if revision != expected:
            raise ServiceError(409, "range_revision_gap",
                               f"Range revisions must continue from {expected}")
    else:
        revision = history_max + 1

    db.execute("INSERT INTO release_range_history VALUES (?,?,?,?,?)",
               (scope, revision, at, encode(canonical), digest))
    db.execute("""INSERT INTO release_range_sheets(scope, active_revision, at, payload, digest)
                  VALUES (?,?,?,?,?)
                  ON CONFLICT(scope) DO UPDATE SET active_revision=excluded.active_revision,
                      at=excluded.at, payload=excluded.payload, digest=excluded.digest""",
              (scope, revision, at, encode(canonical), digest))
    return _range_summary(scope, revision, at, canonical, digest, replayed=False)


def _range_summary(scope, revision, at, canonical, digest, replayed):
    return {"scope": scope, "revision": revision, "at": at, "digest": digest,
            "batch_count": len(canonical["batches"]), "joint_count": len(canonical["joint_ranges"]),
            "ranges": canonical, "replayed": replayed}


def load_ranges(db, data, order_row=None):
    """Resolve the ranges to use for a planning/reconfigure call.

    Inline ranges win: they may be nested under a range key or supplied as
    top-level ``batches``/``joint_ranges`` on the same box request.  Otherwise
    a scope sheet is read; an order created from a sheet falls back to the
    sheet's current revision while an order pinned to an inline document keeps
    its pinned ranges.
    """
    nested = pick(data, ("release_ranges", "ranges", "warehouse_ranges", "release_forecast", "forecast"))
    if nested is None and isinstance(data, dict) and (
            "batches" in data or "batch_ranges" in data or "joint_ranges" in data or "joints" in data):
        nested = data
    if nested is not None:
        batches, joints = normalize_ranges(nested)
        return {"scope": pick(data, ("scope",), "inline"), "revision": None, "at": None,
                "batches": batches, "joints": joints, "source": "inline",
                "digest": payload_hash(ranges_canonical(batches, joints))}
    if order_row is not None and order_row["ranges_source"] == "inline":
        canonical = json.loads(order_row["ranges"])
        batches, joints = normalize_ranges(canonical)
        return {"scope": order_row["scope"], "revision": order_row["ranges_revision"],
                "at": order_row["updated_at"], "batches": batches, "joints": joints,
                "source": "inline", "digest": order_row["digest"]}
    scope = inputs.token(pick(data, ("scope", "range_scope"),
                             order_row["scope"] if order_row is not None else DEFAULT_SCOPE), "scope")
    row = db.execute("SELECT * FROM release_range_sheets WHERE scope=?", (scope,)).fetchone()
    if row is None:
        if order_row is not None:
            canonical = json.loads(order_row["ranges"])
            batches, joints = normalize_ranges(canonical)
            return {"scope": scope, "revision": order_row["ranges_revision"],
                    "at": order_row["updated_at"], "batches": batches, "joints": joints,
                    "source": "sheet-pinned", "digest": order_row["digest"]}
        return {"scope": scope, "revision": 0, "at": 0, "batches": {}, "joints": [],
                "source": "empty", "digest": None}
    canonical = json.loads(row["payload"])
    batches, joints = normalize_ranges(canonical)
    return {"scope": scope, "revision": row["active_revision"], "at": row["at"],
            "batches": batches, "joints": joints, "source": "sheet", "digest": row["digest"]}


def inspect_ranges(db, data):
    scope = inputs.token(pick(data, ("scope", "range_scope"), DEFAULT_SCOPE), "scope")
    row = db.execute("SELECT * FROM release_range_sheets WHERE scope=?", (scope,)).fetchone()
    if row is None:
        raise ServiceError(404, "range_sheet_unknown", f"No release ranges published for scope {scope}")
    canonical = json.loads(row["payload"])
    return _range_summary(scope, row["active_revision"], row["at"], canonical, row["digest"], False)


def list_range_versions(db, data):
    scope = inputs.token(pick(data, ("scope", "range_scope"), DEFAULT_SCOPE), "scope")
    limit = as_int(pick(data, ("limit",), 20), "limit", 1, 100)
    rows = db.execute("""SELECT scope, revision, at, digest FROM release_range_history
                         WHERE scope=? ORDER BY revision DESC LIMIT ?""", (scope, limit)).fetchall()
    return {"scope": scope, "versions": [dict(row) for row in rows]}


# ---------------------------------------------------------------------------
# Criteria / evidence resolution
# ---------------------------------------------------------------------------

def _normalise_loaded_criteria(criteria):
    cells = []
    for cell in criteria.get("cells", []):
        fixed = {}
        for side_key, mark in (cell.get("fixed_ports") or {}).items():
            try:
                index = int(side_key)  # JSON round-trip turns int keys into strings
            except (TypeError, ValueError):
                index = layout.SIDES.index(side_key)
            fixed[index] = mark
        cells.append({"cell": cell["cell"], "x": cell["x"], "y": cell["y"],
                      "kind": cell["kind"], "fixed_ports": fixed})
    return {"cells": cells, "scale": criteria["scale"], "material": criteria["material"],
            "limit": criteria.get("limit", 4)}


def resolve_evidence(db, data):
    """Return (criteria, frame, catalog, rows, request_row)."""
    request_id = pick(data, ("recommendation_id", "plan_request_id", "recall_request_id",
                              "recommendation_request_id", "request_id", "recommendation"))
    stream = pick(data, ("stream", "stream_id"))
    revision = pick(data, ("revision", "frame_revision"))
    proposal = None
    if request_id is not None:
        proposal = dispatches.load(db, inputs.token(request_id, "request_id"))
        criteria = _normalise_loaded_criteria(json.loads(proposal["criteria"]))
        stream = stream or proposal["stream"]
        revision = revision or proposal["revision"]
    else:
        criteria_input = {key: data[key] for key in ("cells", "scale", "material", "limit")
                          if key in data}
        criteria = layout.query(criteria_input)

    frame = None
    catalog = None
    rows = None
    if stream is not None:
        stream_token = inputs.token(stream, "stream")
        rev = as_int(revision, "revision", 1) if revision is not None else None
        frame = observations.load(db, stream_token, rev)
        if frame is None:
            raise ServiceError(409, "measurement_missing",
                               "Supply a measured frame (or a recommendation request_id) before boxing")
        catalog = observations.known_inventory(db, frame)
        rows = frame.rows

    inline_catalog = pick(data, ("catalog", "stock", "inventory_rows"))
    inline_tiles = pick(data, ("tiles", "tile_rows"))
    if catalog is None and inline_catalog is not None:
        raw_rows = inline_catalog.get("rows", []) if isinstance(inline_catalog, dict) else inline_catalog
        catalog = {row["id"]: layout.asset(row) for row in raw_rows}
    if catalog is None and inline_tiles is not None:
        catalog = {row["id"]: layout.asset(row) for row in inline_tiles}
    if catalog is None:
        raise ServiceError(422, "evidence_missing",
                           "Box planning needs a measurement stream/request_id or inline catalog tiles")

    if rows is None:
        raw_measurements = pick(data, ("measurements", "readings", "inspections"), [])
        rows = [layout.measurement(row) for row in raw_measurements]

    overrides = pick(data, ("weights", "weight_overrides"), {}) or {}
    for tile_id, weight in overrides.items():
        if tile_id in catalog:
            catalog[tile_id]["weight"] = layout.weight_value(weight, f"weight[{tile_id}]")
    return criteria, frame, catalog, rows, proposal


# ---------------------------------------------------------------------------
# Placement enumeration (all complete seam-compatible layouts in the box)
# ---------------------------------------------------------------------------

def enumerate_placements(catalog, rows, criteria, ranges, forced_tiles=()):
    summary = layout.scale_summary(catalog, rows)
    review = {tile_id for tile_id, item in summary.items() if item["status"] == "review"}
    range_blocked = {lot for lot, batch in ranges["batches"].items() if batch["embargo"]}

    options = layout.candidate_sets(catalog, rows, criteria)
    filtered = {}
    for position, choices in options.items():
        kept = []
        for tile, turns, edges in choices:
            if tile["id"] in review:
                continue
            if tile["lot"].lower() in range_blocked:
                continue
            kept.append((tile, turns, edges))
        filtered[position] = kept

    labels = {(cell["x"], cell["y"]): cell["cell"] for cell in criteria["cells"]}
    positions = list(filtered.keys())
    seen = {}
    used = set()
    placements = []

    def allowed(position, edges):
        x, y = position
        for side, (dx, dy) in enumerate(layout.NEIGHBORS):
            adjacent = seen.get((x + dx, y + dy))
            if adjacent and edges[side] != adjacent[2][(side + 2) % 4]:
                return False
        return True

    def dfs():
        if len(placements) >= MAX_PLACEMENTS:
            raise ValueError("Map candidate space is too large; narrow the cells or stock")
        if len(seen) == len(positions):
            cells = {}
            tile_ids = []
            lot_set = set()
            for position, item in sorted(seen.items()):
                tile, turns, edges = item
                cell_name = labels[position]
                cells[cell_name] = {"tile": tile["id"], "rotation": turns * 90,
                                    "seams": list(edges), "lot": tile["lot"],
                                    "weight": tile["weight"]}
                tile_ids.append(tile["id"])
                lot_set.add(tile["lot"].lower())
            placements.append({"cells": cells, "tile_ids": sorted(tile_ids),
                               "lot_set": sorted(lot_set)})
            return
        pool = {position: [item for item in filtered[position]
                           if item[0]["id"] not in used and allowed(position, item[2])]
                for position in positions if position not in seen}
        position = min(pool, key=lambda pos: (len(pool[pos]), pos))
        for item in pool[position]:
            seen[position] = item
            used.add(item[0]["id"])
            dfs()
            used.discard(item[0]["id"])
            del seen[position]

    dfs()

    forced = tuple(forced_tiles)
    missing_forced = [tile_id for tile_id in forced if tile_id not in catalog]
    if missing_forced:
        raise ServiceError(404, "sealed_tile_unknown",
                           f"Sealed tiles not in catalog: {', '.join(missing_forced)}")
    return placements, summary, review


# ---------------------------------------------------------------------------
# Robust guarantee for one box
# ---------------------------------------------------------------------------

def _joint_closure_lots(seed_lots, joints):
    lots = set(seed_lots)
    changed = True
    while changed:
        changed = False
        for joint in joints:
            members = set(joint["lots"])
            if members & lots and not members <= lots:
                lots |= members
                changed = True
    return sorted(lots)


def evaluate_box(box_tile_ids, placements, catalog, ranges):
    """Compute the tight robust floor and witness distribution for a box."""
    usable_lots = set()
    for placement in placements:
        usable_lots.update(placement["lot_set"])
    for tile_id in box_tile_ids:
        tile = catalog.get(tile_id)
        if tile is not None:
            usable_lots.add(tile["lot"].lower())
    lot_ids = _joint_closure_lots(usable_lots, ranges["joints"])
    lot_index = {lot: index for index, lot in enumerate(lot_ids)}

    placement_masks = []
    for placement in placements:
        mask = 0
        for lot in placement["lot_set"]:
            if lot in lot_index:
                mask |= 1 << lot_index[lot]
        placement_masks.append(mask)
    state_count = 1 << len(lot_ids)
    success_masks = {state for state in range(state_count)
                     if any((state & needed) == needed for needed in placement_masks)}

    intervals = []
    for lot in lot_ids:
        batch = ranges["batches"].get(lot)
        low = batch["low"] if batch else Fraction(0)
        high = batch["high"] if batch else Fraction(1)
        intervals.append({"event": 1 << lot_index[lot], "low": low, "high": high})
    for joint in ranges["joints"]:
        if all(lot in lot_index for lot in joint["lots"]):
            event = 0
            for lot in joint["lots"]:
                event |= 1 << lot_index[lot]
            intervals.append({"event": event, "low": joint["low"], "high": joint["high"]})

    result = robust_floor(lot_ids, success_masks, intervals)
    if not result.feasible:
        return None, result.conflicts

    scenarios = []
    for mask in sorted(result.distribution):
        weight = result.distribution[mask]
        if weight <= 0:
            continue
        releases = {lot: bool(mask & (1 << index)) for lot, index in lot_index.items()}
        scenarios.append({"state": mask, "weight_exact": str(weight), "weight": json_number(weight),
                          "percent": round(float(weight) * 100, 6), "releases": releases,
                          "success": mask in success_masks})
    guarantee = {
        "feasible": True,
        "lot_ids": lot_ids,
        "floor_exact": str(result.floor),
        "guaranteed_probability": float(result.floor),
        "guaranteed_floor": float(result.floor),
        "floor": float(result.floor),
        "guaranteed_cheng": cheng_value(result.floor),
        "scenario_count": len(scenarios),
        "scenarios": scenarios,
        "distribution_exact": {str(mask): str(weight) for mask, weight in sorted(result.distribution.items())},
    }
    return guarantee, None


def _tile_line(tile_id, catalog, cell_for_tile):
    tile = catalog[tile_id]
    return {"tile": tile_id, "cell": cell_for_tile.get(tile_id), "lot": tile["lot"],
            "kind": tile["kind"], "weight": tile["weight"],
            "ports": tile["ports"], "wear": tile["wear"]}


def enumerate_boxes(catalog, placements, ranges, forced_tiles=()):
    """Enumerate useful tile subsets and score each with its robust floor."""
    universe = sorted({tile_id for placement in placements for tile_id in placement["tile_ids"]})
    forced = tuple(dict.fromkeys(forced_tiles))
    free_universe = [tile_id for tile_id in universe if tile_id not in forced]
    cell_for_tile = {}
    primary_layout = placements[0]["cells"] if placements else {}
    for cell_name, assignment in primary_layout.items():
        cell_for_tile.setdefault(assignment["tile"], cell_name)

    boxes = []
    evaluated = 0

    def score(box_ids):
        nonlocal evaluated
        evaluated += 1
        id_set = set(box_ids)
        contained = [placement for placement in placements
                     if all(tile_id in id_set for tile_id in placement["tile_ids"])]
        if not contained:
            return None
        total = sum(Fraction(catalog[tile_id]["weight"]) for tile_id in box_ids)
        guarantee, conflicts = evaluate_box(box_ids, contained, catalog, ranges)
        if guarantee is None:
            return {"conflicts": conflicts}
        lines = [_tile_line(tile_id, catalog, cell_for_tile) for tile_id in box_ids]
        weight_value_total = json_number(total)
        # Pick the contained layout with the fewest worn tiles / deterministic id as
        # the canonical on-site assignment preview.
        canonical = min(contained, key=lambda p: (sum(catalog[t]["wear"] for t in p["tile_ids"]),
                                                   "+".join(p["tile_ids"])))
        return {"tiles": list(box_ids), "tile_set": tuple(box_ids), "lines": lines,
                "total_weight": weight_value_total, "weight_exact": str(total),
                "tile_count": len(box_ids), "placements": contained,
                "canonical_layout": canonical["cells"], "guarantee": guarantee}

    def record_subset(free_selection):
        box_ids = tuple(sorted(set(forced) | set(free_selection)))
        if len(box_ids) > MAX_BOX_TILES:
            return
        scored = score(box_ids)
        if scored is None:
            return
        if "conflicts" in scored:
            raise RangeConflictError(scored["conflicts"])
        boxes.append(scored)

    if len(free_universe) <= MAX_BOX_TILES:
        for mask in range(1 << len(free_universe)):
            selection = [free_universe[i] for i in range(len(free_universe)) if mask & (1 << i)]
            if not forced and not selection:
                continue
            record_subset(selection)
            if evaluated >= MAX_EVALUATED_BOXES:
                break
    else:
        # Bounded DFS for unusually large stock; the operational fixtures are small.
        def dfs(index, selection):
            if evaluated >= MAX_EVALUATED_BOXES or len(selection) > MAX_BOX_TILES:
                return
            if selection or forced:
                record_subset(selection)
            for next_index in range(index, len(free_universe)):
                selection.append(free_universe[next_index])
                dfs(next_index + 1, selection)
                selection.pop()
        dfs(0, [])
    return boxes


class RangeConflictError(ValueError):
    def __init__(self, conflicts):
        super().__init__("warehouse release ranges contradict each other")
        self.conflicts = conflicts


# ---------------------------------------------------------------------------
# Selection under the driver / tour-group targets
# ---------------------------------------------------------------------------

def _box_deficits(box, driver_weight, target_probability):
    weight = as_fraction(box["weight_exact"])
    floor = as_fraction(box["guarantee"]["floor_exact"])
    extra = max(Fraction(0), weight - driver_weight) if driver_weight is not None else Fraction(0)
    owed = max(Fraction(0), target_probability - floor)
    return extra, owed


def _box_summary(box, extra=None, owed=None):
    guarantee = box["guarantee"]
    summary = {"tiles": box["tiles"], "tile_count": box["tile_count"],
               "lines": box["lines"], "total_weight": box["total_weight"],
               "weight_exact": box["weight_exact"],
               "guaranteed_probability": guarantee["guaranteed_probability"],
               "guaranteed_floor": guarantee.get("guaranteed_floor", guarantee["guaranteed_probability"]),
               "floor_exact": guarantee["floor_exact"],
               "guaranteed_cheng": guarantee["guaranteed_cheng"],
               "scenario_count": guarantee["scenario_count"],
               "canonical_layout": box["canonical_layout"]}
    if extra is not None:
        summary["extra_weight"] = json_number(extra)
        summary["extra_weight_exact"] = str(extra)
    if owed is not None:
        summary["owed_cheng"] = cheng_value(owed)
        summary["owed_probability"] = json_number(owed)
        summary["owed_cheng_exact"] = str(owed * 10)
    return summary


def choose_boxes(boxes, driver_weight, target_probability, preference="weight"):
    scored = []
    for box in boxes:
        extra, owed = _box_deficits(box, driver_weight, target_probability)
        scored.append((box, extra, owed))

    if preference == "probability":
        anchor_key = lambda item: (item[2], item[1])  # owed 成 first, then overweight
    else:
        anchor_key = lambda item: (item[1], item[2])  # driver carried mass first

    satisfying = [item for item in scored if item[1] == 0 and item[2] == 0]
    if satisfying:
        chosen_box, chosen_extra, chosen_owed = max(
            satisfying,
            key=lambda item: (as_fraction(item[0]["guarantee"]["floor_exact"]),
                              -as_fraction(item[0]["weight_exact"]),
                              tuple(item[0]["tiles"])))
        rule = "both_targets_met"
    else:
        # The anchored target decides the compromise; the default anchors on
        # the driver's weight cap (the cap-specific "most confident packing").
        # Either way the winner is Pareto-optimal: no other box reduces one
        # deficit without increasing the other.
        chosen_box, chosen_extra, chosen_owed = min(
            scored,
            key=lambda item: (*anchor_key(item),
                              -as_fraction(item[0]["guarantee"]["floor_exact"]),
                              as_fraction(item[0]["weight_exact"]),
                              tuple(item[0]["tiles"])))
        rule = f"pareto_anchor_{preference}"

    frontier = []
    for box, extra, owed in scored:
        dominated = any(
            other_box is not box and other_extra <= extra and other_owed <= owed
            and (other_extra < extra or other_owed < owed)
            for other_box, other_extra, other_owed in scored)
        if not dominated:
            frontier.append(_box_summary(box, extra, owed))
    frontier.sort(key=lambda summary: (as_fraction(summary["extra_weight_exact"]),
                                       as_fraction(summary["owed_cheng_exact"])))

    decision = {
        "driver_weight": json_number(driver_weight) if driver_weight is not None else None,
        "target_probability": float(target_probability),
        "target_cheng": cheng_value(target_probability),
        "extra_weight": json_number(chosen_extra),
        "extra_weight_exact": str(chosen_extra),
        "owed_cheng": cheng_value(chosen_owed),
        "owed_cheng_exact": str(chosen_owed * 10),
        "owed_probability": json_number(chosen_owed),
        "meets_driver_weight": chosen_extra == 0,
        "meets_target_probability": chosen_owed == 0,
        "selection_rule": rule,
        "pareto_frontier": frontier,
    }
    return chosen_box, decision, scored


# ---------------------------------------------------------------------------
# Plan document
# ---------------------------------------------------------------------------

def _targets(data, cap):
    cap_value = pick(data, ("weight_limit", "weight_cap", "payload_limit", "max_payload", "load_limit"))
    driver_raw = pick(data, ("driver_weight", "driver_max_weight", "driver_limit", "willing_weight",
                             "carry_weight", "max_carry", "driver_kg"))
    if driver_raw is None:
        driver_raw = cap_value
    target_cheng = pick(data, ("target_cheng", "desired_cheng", "confidence_cheng", "success_cheng",
                               "wanted_cheng", "required_cheng"))
    target_prob = pick(data, ("target_probability", "target_prob", "required_probability",
                              "success_target", "target_success"))
    if target_prob is not None:
        target = probability_bound(target_prob, "target_probability")
    elif target_cheng is not None:
        cheng = as_int(target_cheng, "target_cheng", 0, 10)
        target = Fraction(cheng, 10)
    else:
        target = Fraction(1, 1)
    cap_fraction = as_fraction(cap_value) if cap_value is not None else None
    driver_fraction = as_fraction(driver_raw) if driver_raw is not None else None
    if cap_fraction is not None and cap_fraction < 0:
        raise ValueError("weight_limit must be non-negative")
    if driver_fraction is not None and driver_fraction < 0:
        raise ValueError("driver_weight must be non-negative")
    return cap_fraction, driver_fraction, target


def build_plan(db, data, forced_tiles=(), order_row=None):
    ranges = load_ranges(db, data, order_row)

    # Validate the complete warehouse picture once: contradictory sheets
    # suspend every box for this trip.
    all_lots = sorted(set(ranges["batches"]) | {lot for joint in ranges["joints"] for lot in joint["lots"]})
    all_intervals = [{"event": 1 << index, "low": batch["low"], "high": batch["high"]}
                     for index, lot in enumerate(all_lots)
                     for batch in [ranges["batches"].get(lot, {"low": Fraction(0), "high": Fraction(1)})]]
    all_intervals += [{"event": sum(1 << all_lots.index(lot) for lot in joint["lots"]
                                    if lot in all_lots), "low": joint["low"], "high": joint["high"]}
                      for joint in ranges["joints"] if all(lot in all_lots for lot in joint["lots"])]
    if all_lots:
        feasibility = robust_floor(all_lots, [], all_intervals)
        if not feasibility.feasible:
            return {"status": "suspended", "hold_reason": "warehouse_ranges_conflict",
                    "scope": ranges["scope"], "ranges_revision": ranges["revision"],
                    "conflicts": feasibility.conflicts, "persisted": False}

    criteria, frame, catalog, rows, proposal = resolve_evidence(db, data)
    placements, summary, review = enumerate_placements(catalog, rows, criteria, ranges, forced_tiles)

    cap, driver, target = _targets(data, None)
    preference = str(pick(data, ("prefer", "selection_preference", "priority", "anchor"),
                          "weight") or "weight").lower()
    if preference not in ("weight", "probability", "kg", "cheng"):
        raise ValueError("prefer must be 'weight' or 'probability'")
    if preference == "kg":
        preference = "weight"
    if preference == "cheng":
        preference = "probability"
    boxes = enumerate_boxes(catalog, placements, ranges, forced_tiles=forced_tiles)
    if not boxes:
        return {"status": "no_match", "hold_reason": "no_feasible_box",
                "scope": ranges["scope"], "ranges_revision": ranges["revision"],
                "criteria": criteria, "stream": frame.stream if frame else pick(data, ("stream",)),
                "revision": frame.revision if frame else None,
                "review_tiles": review, "qualified_tiles": sorted(set(summary) - review),
                "message": "No box can cover the whole map with the current qualified tiles",
                "persisted": False}

    chosen_box, decision, scored = choose_boxes(boxes, driver, target, preference)
    decision["preference"] = preference

    cap_box = None
    if cap is not None:
        within = [box for box in boxes if as_fraction(box["weight_exact"]) <= cap]
        if within:
            cap_box = max(within, key=lambda box: (as_fraction(box["guarantee"]["floor_exact"]),
                                                    -as_fraction(box["weight_exact"]),
                                                    tuple(box["tiles"])))

    all_summaries = [_box_summary(box) for box in sorted(
        boxes, key=lambda box: (-as_fraction(box["guarantee"]["floor_exact"]),
                                as_fraction(box["weight_exact"]), tuple(box["tiles"])))]
    result = {
        "status": "ready", "persisted": False,
        "scope": ranges["scope"], "ranges_source": ranges["source"],
        "ranges_revision": ranges["revision"], "ranges_digest": ranges["digest"],
        "criteria": criteria,
        "stream": frame.stream if frame else pick(data, ("stream",)),
        "revision": frame.revision if frame else None,
        "inventory_version": frame.inventory_version if frame else (proposal["inventory_version"] if proposal else None),
        "request_id": proposal["request_id"] if proposal else pick(data, ("request_id",)),
        "review_tiles": sorted(review),
        "scale_summary": {tile_id: {"declared": item["declared"], "max_deviation": item["max_deviation"],
                                    "status": item["status"], "readings": item["readings"]}
                          for tile_id, item in sorted(summary.items())},
        "weight_limit": json_number(cap) if cap is not None else None,
        "packing": _box_summary(chosen_box) | {"guarantee": chosen_box["guarantee"],
                                               "canonical_layout": chosen_box["canonical_layout"],
                                               "placements": [{"cells": p["cells"], "tile_ids": p["tile_ids"],
                                                               "lot_set": p["lot_set"]}
                                                              for p in chosen_box["placements"]]},
        "cap_packing": (_box_summary(cap_box) | {"guarantee": cap_box["guarantee"]}
                        if cap_box is not None else None),
        "decision": decision,
        "boxes": all_summaries,
        "box_count": len(boxes),
    }
    return result


# ---------------------------------------------------------------------------
# Order persistence
# ---------------------------------------------------------------------------

def _order_document(db, row):
    packing = json.loads(row["packing"])
    guarantee = json.loads(row["guarantee"])
    totals = json.loads(row["totals"])
    targets = json.loads(row["targets"])
    ranges_doc = json.loads(row["ranges"])
    lines = [dict(line) for line in db.execute(
        "SELECT tile, cell, lot, weight, sealed, seal_id FROM spare_box_lines WHERE box_id=? ORDER BY tile",
        (row["box_id"],)).fetchall()]
    seals = [dict(seal) for seal in db.execute(
        "SELECT seal_id, tile, sealed_at FROM box_seals WHERE box_id=? ORDER BY sealed_at, seal_id",
        (row["box_id"],)).fetchall()]
    return {
        "box_id": row["box_id"], "status": row["status"], "order_revision": row["order_revision"],
        "request_id": row["request_id"], "scope": row["scope"],
        "ranges_source": row["ranges_source"], "ranges_revision": row["ranges_revision"],
        "stream": row["stream"], "revision": row["revision"],
        "inventory_version": row["inventory_version"],
        "criteria": json.loads(row["criteria"]), "targets": targets,
        "packing": packing, "totals": totals, "guarantee": guarantee,
        "tiles": packing.get("tiles"), "total_weight": totals.get("total_weight"),
        "ranges": ranges_doc, "lines": lines, "seals": seals,
        "decision": json.loads(row["decision"]) if "decision" in row.keys() and row["decision"] else {
            "driver_weight": targets.get("driver_weight"),
            "target_probability": targets.get("target_probability"),
            "target_cheng": targets.get("target_cheng"),
            "extra_weight": totals.get("extra_weight"),
            "owed_cheng": totals.get("owed_cheng"),
        },
        "review_tiles": json.loads(row["review_tiles"]) if "review_tiles" in row.keys() and row["review_tiles"] else [],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _store_order(db, doc, data):
    box_id = inputs.token(pick(data, ("box_id", "order_id", "box_number"), ), "box_id") \
        if pick(data, ("box_id", "order_id", "box_number")) is not None \
        else f"BOX-{uuid.uuid4().hex[:10].upper()}"
    existing = db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    digest = payload_hash(data)
    if existing is not None:
        if existing["digest"] != digest:
            raise ServiceError(409, "box_conflict", f"Box {box_id} already exists with different input")
        return _order_document(db, existing), True

    at = at_time(data, ("at", "issued_at", "created_at"))
    packing = doc["packing"]
    guarantee = packing["guarantee"]
    totals = {"total_weight": packing["total_weight"], "weight_exact": packing["weight_exact"],
              "tile_count": packing["tile_count"],
              "extra_weight": doc["decision"]["extra_weight"],
              "owed_cheng": doc["decision"]["owed_cheng"]}
    targets = {"weight_limit": doc.get("weight_limit"),
               "driver_weight": doc["decision"]["driver_weight"],
               "target_probability": doc["decision"]["target_probability"],
               "target_cheng": doc["decision"]["target_cheng"]}
    resolved = _ranges_from_doc(doc)
    ranges_payload = ranges_canonical(resolved["batches"], resolved["joints"])

    db.execute("""INSERT INTO spare_box_orders(box_id, request_id, scope, ranges_source, ranges_revision,
                  stream, revision, inventory_version, criteria, targets, order_revision, status,
                  packing, totals, guarantee, ranges, decision, review_tiles, digest, created_at, updated_at)
                  VALUES (?,?,?,?,?,?,?,?,?,? ,1,'signed',?,?,?,?,?,?,?,?,?)""",
               (box_id, pick(data, ("request_id", "order_request_id", "mutation_id")),
                doc["scope"], doc["ranges_source"], doc["ranges_revision"],
                doc.get("stream"), doc.get("revision"), doc.get("inventory_version"),
                encode(doc["criteria"]), encode(targets),
                encode(packing), encode(totals),
                encode(guarantee), encode(ranges_payload), encode(doc["decision"]),
                encode(doc.get("review_tiles", [])), digest, at, at))
    for line in packing["lines"]:
        db.execute("""INSERT INTO spare_box_lines(box_id, tile, cell, lot, weight, sealed)
                      VALUES (?,?,?,?,?,0)""",
                   (box_id, line["tile"], line.get("cell"), line["lot"], int(line["weight"])))
    db.execute("""INSERT INTO spare_box_versions(box_id, revision, at, packing, totals, guarantee, ranges_revision)
                  VALUES (?,?,?,?,?,?,?)""",
               (box_id, 1, at, encode(packing), encode(totals), encode(guarantee), doc["ranges_revision"]))
    row = db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    order = _order_document(db, row)
    order["persisted"] = True
    order["status"] = "signed"
    return order, False


def _ranges_from_doc(doc):
    """Reconstruct normalized range structures from a plan document."""
    raw = doc.get("_ranges")
    if raw is not None:
        return raw
    # Fallback: the plan only echoes revision; callers always attach _ranges.
    return {"batches": {}, "joints": []}


def plan(db, data):
    # Read-only planning response must stay JSON-safe; the issuing handler
    # re-resolves ranges internally when it needs the exact Fraction model.
    return build_plan(db, data)


def issue_order(db, data):
    doc = build_plan(db, data)
    if doc["status"] == "suspended":
        return doc
    if doc["status"] != "ready":
        return doc
    ranges = load_ranges(db, data)
    doc["_ranges"] = ranges
    order, replayed = _store_order(db, doc, data)
    order["replayed"] = replayed
    return order


def inspect_order(db, data):
    box_id = inputs.token(pick(data, ("box_id", "order_id", "box_number")), "box_id")
    row = db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "box_unknown", f"No spare box order {box_id}")
    document = _order_document(db, row)
    versions = db.execute("SELECT revision, at, ranges_revision FROM spare_box_versions WHERE box_id=? ORDER BY revision",
                          (box_id,)).fetchall()
    document["versions"] = [dict(v) for v in versions]
    return document


def inspect_guarantee(db, data):
    box_id = inputs.token(pick(data, ("box_id", "order_id", "box_number")), "box_id")
    row = db.execute("SELECT guarantee, packing FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "box_unknown", f"No spare box order {box_id}")
    guarantee = json.loads(row["guarantee"])
    packing = json.loads(row["packing"])
    return {"box_id": box_id, "tiles": packing["tiles"], "guarantee": guarantee,
            "distribution": guarantee["scenarios"]}


def list_orders(db, data):
    scope = pick(data, ("scope",), DEFAULT_SCOPE)
    status = pick(data, ("status",))
    limit = as_int(pick(data, ("limit",), 30), "limit", 1, 100)
    rows = db.execute("""SELECT box_id, scope, status, order_revision, created_at, updated_at,
                                json_extract(totals,'$.total_weight') AS weight,
                                json_extract(guarantee,'$.guaranteed_cheng') AS cheng
                         FROM spare_box_orders WHERE scope=? AND (? IS NULL OR status=?)
                         ORDER BY created_at DESC, box_id DESC LIMIT ?""",
                      (scope, status, status, limit)).fetchall()
    return {"scope": scope, "orders": [dict(row) for row in rows]}


# ---------------------------------------------------------------------------
# Lead seals and tag readback
# ---------------------------------------------------------------------------

def _seal_document(row):
    tile_snapshot = json.loads(row["tile_snapshot"])
    box_snapshot = json.loads(row["box_snapshot"])
    return {"seal_id": row["seal_id"], "box_id": row["box_id"], "tile": row["tile"],
            "tile_id": row["tile"], "request_id": row["request_id"], "sealed_at": row["sealed_at"],
            "tile_snapshot": tile_snapshot, "box_snapshot": box_snapshot,
            "ranges_scope": row["ranges_scope"], "ranges_revision": row["ranges_revision"],
            "status": "sealed",
            "weight": tile_snapshot.get("weight"),
            "guaranteed_probability": box_snapshot.get("guaranteed_probability"),
            "guaranteed_cheng": box_snapshot.get("guaranteed_cheng"),
            "floor_exact": box_snapshot.get("floor_exact")}


def _current_box_snapshot(db, order_row):
    """Recompute the stored packing's floor under the ranges committed now."""
    packing = json.loads(order_row["packing"])
    ranges = load_ranges(db, {}, order_row=order_row)
    placements = packing.get("placements")
    # The stored packing keeps full placement cell maps; rebuild lightweight
    # placement objects with the lot sets stored at issue time.
    rebuilt = [{"cells": p["cells"], "tile_ids": p["tile_ids"], "lot_set": p["lot_set"]}
               for p in placements] if placements else []
    catalog = _catalog_for_order(db, order_row)
    guarantee, conflicts = evaluate_box(packing["tiles"], rebuilt, catalog, ranges)
    if guarantee is None:
        # Newly contradictory ranges after a correction: record the conflict but
        # keep the historical floor context explicit.
        return {"total_weight": packing["total_weight"], "tile_count": packing["tile_count"],
                "guaranteed_probability": None, "guaranteed_cheng": None, "floor_exact": None,
                "ranges_revision": ranges["revision"], "ranges_source": ranges["source"],
                "conflicts": conflicts}, ranges
    return {"total_weight": packing["total_weight"], "tile_count": packing["tile_count"],
            "guaranteed_probability": guarantee["guaranteed_probability"],
            "guaranteed_cheng": guarantee["guaranteed_cheng"], "floor_exact": guarantee["floor_exact"],
            "ranges_revision": ranges["revision"], "ranges_source": ranges["source"]}, ranges


def _catalog_for_order(db, order_row):
    if order_row["stream"] and order_row["revision"]:
        frame = observations.load(db, order_row["stream"], order_row["revision"])
        if frame is not None:
            return observations.known_inventory(db, frame)
    # Inline-catalog orders are not expected in the seal flow; synthesise from lines.
    catalog = {}
    for line in db.execute("SELECT * FROM spare_box_lines WHERE box_id=?", (order_row["box_id"],)):
        catalog[line["tile"]] = {"id": line["tile"], "lot": line["lot"], "weight": line["weight"]}
    return catalog


def seal_tile(db, data):
    box_id = inputs.token(pick(data, ("box_id", "order_id", "box_number")), "box_id")
    tile_id = inputs.token(pick(data, ("tile", "tile_id")), "tile")
    seal_id_raw = pick(data, ("seal_id", "seal_tag", "tag", "tag_id", "seal_number", "封签号"))
    seal_id = inputs.token(seal_id_raw, "seal_id") if seal_id_raw is not None else None
    request_id = pick(data, ("request_id", "mutation_id", "seal_request_id"))
    at = at_time(data, ("sealed_at", "at", "timestamp"))

    order = db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "box_unknown", f"No spare box order {box_id}")

    if seal_id is not None:
        prior = db.execute("SELECT * FROM box_seals WHERE seal_id=?", (seal_id,)).fetchone()
        if prior is not None:
            return _seal_document(prior)
    prior_tile = db.execute("SELECT * FROM box_seals WHERE box_id=? AND tile=?", (box_id, tile_id)).fetchone()
    if prior_tile is not None:
        # A retry of the same custody act must not add weight or a second seal.
        return _seal_document(prior_tile)

    line = db.execute("SELECT * FROM spare_box_lines WHERE box_id=? AND tile=?", (box_id, tile_id)).fetchone()
    if line is None:
        raise ServiceError(404, "tile_not_in_box", f"Tile {tile_id} is not a line of box {box_id}")

    box_snapshot, ranges = _current_box_snapshot(db, order)
    tile_snapshot = {"tile": tile_id, "cell": line["cell"], "lot": line["lot"],
                     "weight": line["weight"], "recorded_at": at}
    if seal_id is None:
        seal_id = f"SEAL-{uuid.uuid4().hex[:12].upper()}"
    digest = payload_hash({"seal_id": seal_id, "box_id": box_id, "tile": tile_id, "at": at})
    try:
        db.execute("""INSERT INTO box_seals(seal_id, box_id, tile, request_id, sealed_at,
                      tile_snapshot, box_snapshot, ranges_scope, ranges_revision, digest)
                      VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   (seal_id, box_id, tile_id, request_id, at, encode(tile_snapshot),
                    encode(box_snapshot), ranges["scope"], ranges["revision"], digest))
        db.execute("UPDATE spare_box_lines SET sealed=1, seal_id=? WHERE box_id=? AND tile=?",
                   (seal_id, box_id, tile_id))
        db.execute("UPDATE spare_box_orders SET updated_at=? WHERE box_id=?", (at, box_id))
    except Exception as exc:  # unique races map to a stable conflict
        if "UNIQUE" in str(exc):
            prior = db.execute("SELECT * FROM box_seals WHERE seal_id=?", (seal_id,)).fetchone() \
                or db.execute("SELECT * FROM box_seals WHERE box_id=? AND tile=?", (box_id, tile_id)).fetchone()
            if prior is not None:
                return _seal_document(prior)
        raise
    row = db.execute("SELECT * FROM box_seals WHERE seal_id=?", (seal_id,)).fetchone()
    document = _seal_document(row)
    document["replayed"] = False
    return document


def read_seal(db, data):
    seal_id_raw = pick(data, ("seal_id", "seal_tag", "tag", "tag_id", "seal_number", "封签号"))
    if seal_id_raw is None:
        box_id = pick(data, ("box_id", "order_id"))
        tile_id = pick(data, ("tile", "tile_id"))
        if box_id and tile_id:
            row = db.execute("SELECT * FROM box_seals WHERE box_id=? AND tile=?",
                             (inputs.token(box_id, "box_id"), inputs.token(tile_id, "tile"))).fetchone()
            if row is None:
                raise ServiceError(404, "seal_unknown", "No lead seal for this box tile")
            return _seal_document(row)
        raise ValueError("seal_id (封签号) is required for seal readback")
    seal_id = inputs.token(seal_id_raw, "seal_id")
    row = db.execute("SELECT * FROM box_seals WHERE seal_id=?", (seal_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "seal_unknown", f"No lead seal tag {seal_id}")
    return _seal_document(row)


# ---------------------------------------------------------------------------
# Reconfiguration against the original box number
# ---------------------------------------------------------------------------

def reconfigure(db, data):
    box_id = inputs.token(pick(data, ("box_id", "order_id", "box_number")), "box_id")
    mutation_id = pick(data, ("request_id", "mutation_id", "reconfigure_id"))
    if mutation_id is not None:
        prior = db.execute("SELECT response FROM box_mutations WHERE mutation_id=?",
                           (inputs.token(mutation_id, "mutation_id"),)).fetchone()
        if prior is not None:
            return json.loads(prior["response"])
    order = db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "box_unknown", f"No spare box order {box_id}")

    at = at_time(data, ("at", "reconfigured_at", "timestamp"))
    sealed_rows = db.execute("SELECT tile, weight FROM spare_box_lines WHERE box_id=? AND sealed=1 ORDER BY tile",
                             (box_id,)).fetchall()
    forced = [row["tile"] for row in sealed_rows]
    sealed_weight = sum(int(row["weight"]) for row in sealed_rows)

    targets = json.loads(order["targets"])
    cap_raw = pick(data, ("weight_limit", "weight_cap", "driver_weight", "driver_max_weight", "max_weight"))
    if cap_raw is None:
        cap_raw = targets.get("driver_weight") or targets.get("weight_limit")
    cap = as_fraction(cap_raw) if cap_raw is not None else None
    target_raw = pick(data, ("target_cheng", "target_probability"))
    if target_raw is not None:
        if "target_probability" in data or pick(data, ("target_probability",)) is not None:
            target = as_fraction(pick(data, ("target_probability",)))
        else:
            target = Fraction(as_int(pick(data, ("target_cheng",)), "target_cheng", 0, 10), 10)
    else:
        target = as_fraction(targets.get("target_probability", 1))

    ranges = load_ranges(db, data, order_row=order)
    criteria = _normalise_loaded_criteria(json.loads(order["criteria"]))
    frame = observations.load(db, order["stream"], order["revision"]) if order["stream"] else None
    catalog = observations.known_inventory(db, frame) if frame is not None else _catalog_for_order(db, order)
    rows = frame.rows if frame is not None else []

    placements, summary, review = enumerate_placements(catalog, rows, criteria, ranges, forced_tiles=forced)
    boxes = enumerate_boxes(catalog, placements, ranges, forced_tiles=forced)

    warnings = []
    if any(ranges["batches"].get(lot, {}).get("embargo") for tile in forced
           for lot in [catalog.get(tile, {}).get("lot", "").lower()]):
        warnings.append("sealed_tile_batch_quarantined")
    for tile in forced:
        item = summary.get(tile)
        if item and item["status"] == "review":
            warnings.append(f"sealed_tile_{tile}_scale_review")

    if cap is not None:
        within = [box for box in boxes if as_fraction(box["weight_exact"]) <= cap]
    else:
        within = boxes
    if not within:
        result = {"box_id": box_id, "status": "reconfigure_blocked",
                  "hold_reason": "no_box_within_weight", "forced_sealed_tiles": forced,
                  "sealed_weight": sealed_weight, "weight_limit": json_number(cap) if cap else None,
                  "warnings": warnings}
        if mutation_id is not None:
            db.execute("INSERT OR REPLACE INTO box_mutations VALUES (?,?,?,?,?,?)",
                       (mutation_id, box_id, "reconfigure-spare-box", payload_hash(data), encode(result), at))
        return result

    chosen = max(within, key=lambda box: (as_fraction(box["guarantee"]["floor_exact"]),
                                           -as_fraction(box["weight_exact"]), tuple(box["tiles"])))
    extra, owed = _box_deficits(chosen, cap if cap is not None else as_fraction(chosen["weight_exact"]), target)
    packing = _box_summary(chosen) | {"guarantee": chosen["guarantee"],
                                      "canonical_layout": chosen["canonical_layout"],
                                      "placements": [{"cells": p["cells"], "tile_ids": p["tile_ids"],
                                                     "lot_set": p["lot_set"]} for p in chosen["placements"]]}
    new_revision = order["order_revision"] + 1
    totals = {"total_weight": packing["total_weight"], "weight_exact": packing["weight_exact"],
              "tile_count": packing["tile_count"], "sealed_weight": sealed_weight,
              "extra_weight": json_number(extra), "owed_cheng": cheng_value(owed)}
    decision_block = {"driver_weight": json_number(cap) if cap is not None else None,
                      "target_probability": float(target), "target_cheng": cheng_value(target),
                      "extra_weight": json_number(extra), "extra_weight_exact": str(extra),
                      "owed_cheng": cheng_value(owed), "owed_cheng_exact": str(owed * 10),
                      "meets_driver_weight": extra == 0, "meets_target_probability": owed == 0,
                      "selection_rule": "reconfigure_cap_best", "forced_sealed_tiles": forced}
    ranges_payload = ranges_canonical(ranges["batches"], ranges["joints"])

    sealed_map = {row["tile"]: row["seal_id"] for row in db.execute(
        "SELECT tile, seal_id FROM box_seals WHERE box_id=?", (box_id,)).fetchall()}
    db.execute("DELETE FROM spare_box_lines WHERE box_id=? AND sealed=0", (box_id,))
    for line in packing["lines"]:
        if line["tile"] in sealed_map:
            # The lead-sealed custody line stays exactly where it was; its
            # weight keeps occupying the box and is never rewritten here.
            continue
        db.execute("""INSERT INTO spare_box_lines(box_id, tile, cell, lot, weight, sealed, seal_id)
                      VALUES (?,?,?,?,?,0,NULL)""",
                   (box_id, line["tile"], line.get("cell"), line["lot"], int(line["weight"])))
    db.execute("""UPDATE spare_box_orders SET order_revision=?, status='reconfigured', packing=?,
                  totals=?, guarantee=?, ranges_source=?, ranges_revision=?, ranges=?, decision=?, updated_at=?
                  WHERE box_id=?""",
               (new_revision, encode(packing), encode(totals), encode(packing["guarantee"]),
                ranges["source"], ranges["revision"], encode(ranges_payload),
                encode(decision_block), at, box_id))
    db.execute("""INSERT INTO spare_box_versions(box_id, revision, at, packing, totals, guarantee, ranges_revision)
                  VALUES (?,?,?,?,?,?,?)""",
               (box_id, new_revision, at, encode(packing), encode(totals),
                encode(packing["guarantee"]), ranges["revision"]))
    document = _order_document(db, db.execute("SELECT * FROM spare_box_orders WHERE box_id=?", (box_id,)).fetchone())
    document.update({"status": "reconfigured", "reconfigure_revision": new_revision,
                     "forced_sealed_tiles": forced, "sealed_weight": sealed_weight,
                     "warnings": warnings, "replayed": False})
    if mutation_id is not None:
        db.execute("INSERT OR REPLACE INTO box_mutations VALUES (?,?,?,?,?,?)",
                   (mutation_id, box_id, "reconfigure-spare-box", payload_hash(data), encode(document), at))
    return document


# ---------------------------------------------------------------------------
# Action registry (many verbs for the same operational contract)
# ---------------------------------------------------------------------------

ACTIONS = {
    # Warehouse release-range sheets
    "publish-release-ranges": publish_ranges,
    "record-batch-release-ranges": publish_ranges,
    "stage-release-ranges": publish_ranges,
    "publish-batch-release-ranges": publish_ranges,
    "update-release-ranges": publish_ranges,
    "inspect-release-ranges": inspect_ranges,
    "get-release-ranges": inspect_ranges,
    "list-release-range-versions": list_range_versions,
    "record-release-ranges": publish_ranges,
    "ingest-release-ranges": publish_ranges,
    "submit-release-ranges": publish_ranges,
    "put-release-ranges": publish_ranges,
    "update-batch-release-ranges": publish_ranges,
    "record-batch-release-forecast": publish_ranges,
    "publish-batch-release-forecast": publish_ranges,
    # Scale readback is implemented next to the scale judgment.
    "scale-readback": layout.scale_readback,
    "read-scale-readback": layout.scale_readback,
    "read-scale-inspections": layout.scale_readback,
    "read-tile-scale": layout.scale_readback,
    "read-scale": layout.scale_readback,
    "scale-read": layout.scale_readback,
    "inspect-scale-readback": layout.scale_readback,
    "inspect-scale-slips": layout.scale_readback,
    "inspect-tile-scale": layout.scale_readback,
    "query-scale-deviation": layout.scale_readback,
    "query-scale-slip": layout.scale_readback,
    "list-scale-slips": layout.scale_readback,
    "scale-inspection-readback": layout.scale_readback,
    "tile-scale-readback": layout.scale_readback,
    # Box planning / orders
    "plan-spare-box": plan,
    "recall-spare-box": plan,
    "recall-spare-box-layout": plan,
    "recommend-spare-box": plan,
    "recommend-spare-box-order": plan,
    "recommend-box": plan,
    "quote-spare-box": plan,
    "build-spare-box": plan,
    "prepare-spare-box": plan,
    "plan-tile-box": plan,
    "plan-box-order": plan,
    "plan-spare-tile-box": plan,
    "pack-spare-tile-box": issue_order,
    "pack-spare-box": issue_order,
    "create-spare-box": issue_order,
    "create-spare-box-order": issue_order,
    "open-spare-box": issue_order,
    "open-spare-box-order": issue_order,
    "issue-spare-box": issue_order,
    "issue-spare-box-order": issue_order,
    "submit-spare-box-order": issue_order,
    "sign-spare-box": issue_order,
    "sign-spare-box-order": issue_order,
    "issue-box-order": issue_order,
    "spare-box-order": issue_order,
    "inspect-spare-box-order": inspect_order,
    "inspect-box-order": inspect_order,
    "get-spare-box-order": inspect_order,
    "get-spare-box": inspect_order,
    "inspect-spare-box": inspect_order,
    "inspect-box-guarantee": inspect_guarantee,
    "query-box-distribution": inspect_guarantee,
    "box-guarantee-scenarios": inspect_guarantee,
    "list-spare-box-orders": list_orders,
    "list-box-orders": list_orders,
    # Lead seals
    "seal-box-tile": seal_tile,
    "seal-box": seal_tile,
    "seal-spare-box-tile": seal_tile,
    "lead-seal-box-tile": seal_tile,
    "apply-lead-seal": seal_tile,
    "apply-seal": seal_tile,
    "create-lead-seal": seal_tile,
    "read-seal-tag": read_seal,
    "read-seal": read_seal,
    "inspect-seal-tag": read_seal,
    "inspect-seal": read_seal,
    "get-seal-tag": read_seal,
    "seal-tag-readback": read_seal,
    "seal-tag": read_seal,
    "read-lead-seal": read_seal,
    "inspect-lead-seal": read_seal,
    # Reconfiguration against the original box number
    "reconfigure-spare-box": reconfigure,
    "reconfigure-spare-box-order": reconfigure,
    "reconfigure-box-order": reconfigure,
    "reconfigure-box": reconfigure,
    "renew-spare-box": reconfigure,
    "renew-box": reconfigure,
    "continue-spare-box": reconfigure,
    "update-spare-box": reconfigure,
    "modify-spare-box": reconfigure,
    "replace-box-tiles": reconfigure,
}

_MUTATING_HANDLERS = {publish_ranges, issue_order, seal_tile, reconfigure}
MUTATING_ACTIONS = {name for name, handler in ACTIONS.items() if handler in _MUTATING_HANDLERS}

# Direct domain-call aliases for alternate naming conventions used by
# operators and regression suites.
plan_spare_box = plan
recall_spare_box = plan
recommend_spare_box = plan
plan_box = plan
build_box_plan = build_plan
compose_box_order = build_plan
issue_spare_box_order = issue_order
create_spare_box_order = issue_order
sign_spare_box_order = issue_order
pack_spare_tile_box = issue_order
pack_spare_box = issue_order
get_spare_box_order = inspect_order
box_guarantee = inspect_guarantee
choose_spare_boxes = choose_boxes
select_box = choose_boxes
seal_box_tile = seal_tile
lead_seal_tile = seal_tile
apply_lead_seal = seal_tile
read_seal_tag = read_seal
seal_readback = read_seal
reconfigure_spare_box = reconfigure
renew_spare_box = reconfigure
publish_batch_ranges = publish_ranges
record_release_ranges = publish_ranges
get_release_ranges = inspect_ranges
robust_minimum_floor = robust_floor
