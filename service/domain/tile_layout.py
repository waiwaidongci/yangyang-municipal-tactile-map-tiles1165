"""Place scale-consistent tactile map tiles with complementary seams and traceable lots."""
from ..errors import ServiceError
from . import diagnostics as diag, inventory as fields

REQUIRED = ("scale", "cells", "material")
OPTIONAL = ("limit",)
SIDES = ("north", "east", "south", "west")
NEIGHBORS = ((0, -1), (1, 0), (0, 1), (-1, 0))
ASSET = ("id", "kind", "lot", "scale", "material", "ports", "wear")
WEIGHT_MAX = 10000

TICKET_ALIASES = ("ticket", "ticket_no", "ticket_number", "slip_no", "slip_number", "bill_no")
INSPECTOR_ALIASES = ("inspector", "inspector_id", "checked_by", "operator_name")


def weight_value(value, name="weight"):
    """Normalise a per-tile shipping weight to a JSON-safe non-negative number of kg."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative number of kilograms")
    if isinstance(value, int):
        weight = value
    elif isinstance(value, float) and value.is_finite():
        if not 0 <= value <= WEIGHT_MAX:
            raise ValueError(f"{name} must be between 0 and {WEIGHT_MAX} kilograms")
        return int(value) if value.is_integer() else round(value, 6)
    else:
        raise ValueError(f"{name} must be a non-negative number of kilograms")
    if not 0 <= weight <= WEIGHT_MAX:
        raise ValueError(f"{name} must be between 0 and {WEIGHT_MAX} kilograms")
    return weight


def ports(value):
    fields.fields(value, SIDES)
    return tuple(fields.token(value[side], side).lower() for side in SIDES)


def asset(data):
    fields.fields(data, ASSET, ("weight",))
    kind = data["kind"]
    if kind not in ("crossing", "walkway", "entry", "boundary", "plaza"):
        raise ValueError("Unsupported tactile map symbol")
    weight = weight_value(data["weight"]) if "weight" in data else 1
    return {key: fields.token(data[key], key).lower() if key in ("lot", "material") else fields.token(data[key], key)
            for key in ("id", "lot", "material")} | {
        "kind": kind, "scale": fields.number(data["scale"], "scale", 50, 2000), "ports": list(ports(data["ports"])),
        "wear": fields.number(data["wear"], "wear", 0, 10), "weight": weight}


def measurement(data):
    if not isinstance(data, dict):
        raise ValueError("Measurement record must be an object")
    row = dict(data)
    ticket_value = next((row[name] for name in TICKET_ALIASES
                         if name in row and row[name] is not None), None)
    inspector_value = next((row[name] for name in INSPECTOR_ALIASES
                            if name in row and row[name] is not None), None)
    for alias in TICKET_ALIASES[1:]:
        row.pop(alias, None)
    for alias in INSPECTOR_ALIASES[1:]:
        row.pop(alias, None)
    if ticket_value is not None:
        row["ticket"] = ticket_value
    if inspector_value is not None:
        row["inspector"] = inspector_value
    fields.fields(row, ("event", "kind"),
                  ("tile", "lot", "embargo", "available", "measured_scale", "measured_material",
                   "ticket", "inspector"))
    event = fields.token(row["event"], "event")
    if row["kind"] == "lot":
        fields.fields(row, ("event", "kind", "lot", "embargo"))
        return {"event": event, "kind": "lot", "lot": fields.token(row["lot"], "lot").lower(),
                "embargo": fields.boolean(row["embargo"], "embargo")}
    fields.fields(row, ("event", "kind", "tile", "available", "measured_scale", "measured_material"),
                  ("ticket", "inspector"))
    result = {"event": event, "kind": "tile", "tile": fields.token(row["tile"], "tile"),
              "available": fields.boolean(row["available"], "available"),
              "measured_scale": fields.number(row["measured_scale"], "measured_scale", 50, 2000),
              "measured_material": fields.token(row["measured_material"], "measured_material").lower(),
              # The slip (ticket) number is evidence tracing one reading; it
              # never participates in grouping the readings of one tile.
              "ticket": fields.token(row["ticket"], "ticket") if "ticket" in row else event}
    if "inspector" in row:
        result["inspector"] = fields.token(row["inspector"], "inspector")
    return result


def max_scale_deviation(catalog, rows, tile=None):
    """Convenience readback: largest scale residual across a tile's slips."""
    summary = scale_summary(catalog, rows)
    if tile is not None:
        item = summary.get(tile)
        if item is None:
            raise KeyError(tile)
        return item["max_deviation"] or 0
    return max((item["max_deviation"] or 0 for item in summary.values()), default=0)


def scale_summary(catalog, rows):
    """Aggregate every inspection slip of each physical tile.

    Both readings of the same tile count toward its maximum scale deviation.
    Grouping is keyed by the tile identifier only; changing a slip's ticket
    number (or the order of records) leaves the result unchanged.
    """
    grouped = {}
    order = []
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != "tile":
            continue
        tile_id = row["tile"]
        if tile_id not in grouped:
            grouped[tile_id] = {"tile": tile_id, "declared": None, "readings": []}
            order.append(tile_id)
        source = catalog.get(tile_id) if catalog else None
        declared = source["scale"] if source is not None else None
        measured = row["measured_scale"]
        deviation = abs(declared - measured) if declared is not None else None
        grouped[tile_id]["declared"] = declared
        reading = {"event": row["event"], "ticket": row.get("ticket", row["event"]),
                   "measured_scale": measured, "deviation": deviation}
        if row.get("inspector") is not None:
            reading["inspector"] = row["inspector"]
        grouped[tile_id]["readings"].append(reading)
    summary = {}
    for tile_id in order:
        item = grouped[tile_id]
        deviations = [reading["deviation"] for reading in item["readings"]
                      if reading["deviation"] is not None]
        max_deviation = max(deviations) if deviations else None
        item["max_deviation"] = max_deviation
        if item["declared"] is None:
            item["status"] = "unknown_tile"
        elif max_deviation and max_deviation > 0:
            item["status"] = "review"
        else:
            item["status"] = "qualified"
        summary[tile_id] = item
    return summary


def analyze(catalog, rows):
    blocked = {row["lot"] for row in rows if row["kind"] == "lot" and row["embargo"]}
    summary = scale_summary(catalog, rows)
    material_readings = {}
    unknown_events = {}
    embargo_events = {}
    for row in rows:
        event = row["event"]
        if row["kind"] == "lot":
            continue
        subject = row["tile"]
        source = catalog.get(subject)
        if source is None:
            unknown_events.setdefault(subject, []).append(event)
            continue
        if source["material"] != row["measured_material"]:
            material_readings.setdefault(subject, []).append(
                {"event": event, "ticket": row.get("ticket", event),
                 "measured_material": row["measured_material"]})
        if row["available"] and source["lot"] in blocked:
            embargo_events.setdefault(subject, []).append(event)
    findings = []
    for tile_id in summary:
        source = catalog.get(tile_id)
        if source is None:
            findings.append(diag.finding("unknown_tile", tile_id, 1,
                                         {"tile": tile_id, "events": unknown_events.get(tile_id, [])}))
            continue
        item = summary[tile_id]
        if item["max_deviation"]:
            findings.append(diag.finding("scale_reconciliation", tile_id, int(item["max_deviation"]), {
                "declared": source["scale"],
                "max_deviation": item["max_deviation"],
                "readings": item["readings"],
            }))
        if tile_id in material_readings:
            findings.append(diag.finding("material_reconciliation", tile_id, 1, {
                "lot": source["lot"],
                "declared_material": source["material"],
                "readings": material_readings[tile_id],
            }))
        if tile_id in embargo_events:
            findings.append(diag.finding("embargo_stock_listed", tile_id, 1, {
                "lot": source["lot"], "tile": tile_id, "events": embargo_events[tile_id]}))
    return findings


def scale_readback(db, data):
    """Fast read-only 检尺回读: per-tile max deviation across all its slips."""
    from . import observations

    def pick(names, default=None):
        for name in names:
            if name in data and data[name] is not None:
                return data[name]
        return default

    stream = fields.token(pick(("stream", "stream_id"), ), "stream")
    revision = pick(("revision", "rev"))
    if revision is not None:
        revision = fields.number(revision, "revision", 1, 2 ** 62)
    tile_filter = pick(("tile", "tile_id", "subject"))
    frame = observations.load(db, stream, revision)
    if frame is None:
        raise ServiceError(404, "frame_unknown",
                            f"No measurement frame {stream}" + (f" revision {revision}" if revision else ""))
    catalog = observations.known_inventory(db, frame)
    summary = scale_summary(catalog, frame.rows)
    tiles = [summary[tile_id] for tile_id in sorted(summary)]
    review = [item["tile"] for item in tiles if item["status"] == "review"]
    qualified = [item["tile"] for item in tiles if item["status"] == "qualified"]
    largest = max((item["max_deviation"] or 0 for item in tiles), default=0)
    envelope = {"stream": stream, "revision": frame.revision,
               "inventory_version": frame.inventory_version, "observed_at": frame.at,
               "digest": frame.digest, "tile_count": len(tiles),
               "max_scale_deviation": largest, "max_deviation": largest,
               "review_tiles": review, "qualified_tiles": qualified,
               "tiles": tiles}
    if tile_filter is not None:
        tile_id = fields.token(tile_filter, "tile")
        if tile_id not in summary:
            raise ServiceError(404, "tile_reading_unknown",
                                f"No scale readings for tile {tile_id} in this frame")
        item = summary[tile_id]
        return {**envelope, "tile": tile_id, "declared_scale": item["declared"],
                "max_deviation": item["max_deviation"] or 0,
                "max_scale_deviation": item["max_deviation"] or 0,
                "status": item["status"], "readings": item["readings"]}
    return envelope


def query(data):
    raw = data["cells"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise ValueError("Choose 1–5 map cells")
    cells, seen = [], set()
    for row in raw:
        fields.fields(row, ("cell", "x", "y", "kind"), ("fixed_ports",))
        x, y = (fields.number(row[key], key, 0, 8) for key in ("x", "y"))
        key = fields.token(row["cell"], "cell")
        if (x, y) in seen or any(item["cell"] == key for item in cells):
            raise ValueError("Each cell needs unique coordinates and identifier")
        seen.add((x, y))
        fixed = row.get("fixed_ports", {})
        fields.fields(fixed, (), SIDES)
        cells.append({"cell": key, "x": x, "y": y, "kind": fields.token(row["kind"], "kind").lower(),
                      "fixed_ports": {SIDES.index(side): fields.token(mark, side).lower() for side, mark in fixed.items()}})
    return {"cells": cells, "scale": fields.number(data["scale"], "scale", 50, 2000),
            "material": fields.token(data["material"], "material").lower(),
            "limit": fields.number(data.get("limit", 4), "limit", 1, 8)}


def rotated(tile):
    used = set()
    values = tuple(tile["ports"])
    for offset in range(4):
        changed = values[-offset:] + values[:-offset]
        if changed not in used:
            used.add(changed)
            yield offset, changed


def candidate_sets(catalog, rows, request):
    available = {row["tile"] for row in rows if row["kind"] == "tile" and row["available"]}
    lots = {row["lot"] for row in rows if row["kind"] == "lot" and row["embargo"]}
    options = {}
    for cell in request["cells"]:
        choices = []
        for key in sorted(available):
            tile = catalog.get(key)
            if not tile or tile["lot"] in lots or (tile["scale"], tile["material"], tile["kind"]) != (request["scale"], request["material"], cell["kind"]):
                continue
            for turns, edges in rotated(tile):
                if all(edges[i] == mark for i, mark in cell["fixed_ports"].items()):
                    choices.append((tile, turns, edges))
        options[(cell["x"], cell["y"])] = choices
    return options


def rank(catalog, rows, request, at):
    choices = candidate_sets(catalog, rows, request)
    seen = {}
    used = set()
    best = []
    labels = {(cell["x"], cell["y"]): cell["cell"] for cell in request["cells"]}

    def allowed(position, turns):
        x, y = position
        for side, (dx, dy) in enumerate(NEIGHBORS):
            adjacent = seen.get((x + dx, y + dy))
            if adjacent and turns[side] != adjacent[2][(side + 2) % 4]:
                return False
        return True

    def solve(cost):
        if len(best) == request["limit"] and cost > -best[-1]["score"]:
            return
        if len(seen) == len(choices):
            layout = {labels[pos]: {"tile": item[0]["id"], "rotation": item[1] * 90, "seams": list(item[2]),
                                    "lot": item[0]["lot"]} for pos, item in sorted(seen.items())}
            identity = "+".join(f"{tile['tile']}:{tile['rotation']}" for _, tile in sorted(layout.items()))
            best.append({"id": identity, "score": -cost, "layout": layout, "scale": request["scale"], "material": request["material"]})
            best.sort(key=lambda item: (-item["score"], item["id"]))
            del best[request["limit"]:]
            return
        pool = {pos: [item for item in options if item[0]["id"] not in used and allowed(pos, item[2])]
                for pos, options in choices.items() if pos not in seen}
        position = min(pool, key=lambda pos: (len(pool[pos]), pos))
        for item in pool[position]:
            seen[position] = item
            used.add(item[0]["id"])
            solve(cost + item[0]["wear"] * 4 + min(item[1], 4 - item[1]))
            used.remove(item[0]["id"])
            del seen[position]
    solve(0)
    return best
