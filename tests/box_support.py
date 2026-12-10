"""Shared world builder for spare-box regression tests."""
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure

CATALOG_ROWS = [
    # The flagged plaza entrance tile: two slips read 250 and 270.
    {"id": "entry-square", "kind": "entry", "lot": "lot-square", "scale": 250,
     "material": "resin",
     "ports": {"north": "wall", "east": "ridge", "south": "wall", "west": "wall"},
     "wear": 1, "weight": 2},
    # Sure walkway tile, one kilogram.
    {"id": "walk-main", "kind": "walkway", "lot": "lot-walk", "scale": 250,
     "material": "resin",
     "ports": {"north": "wall", "east": "wall", "south": "wall", "west": "ridge"},
     "wear": 1, "weight": 1},
    # Two light, uncertain entrance tiles, one kilogram each.
    {"id": "entry-light-a", "kind": "entry", "lot": "lot-la", "scale": 250,
     "material": "resin",
     "ports": {"north": "wall", "east": "ridge", "south": "wall", "west": "wall"},
     "wear": 1, "weight": 1},
    {"id": "entry-light-b", "kind": "entry", "lot": "lot-lb", "scale": 250,
     "material": "resin",
     "ports": {"north": "wall", "east": "ridge", "south": "wall", "west": "wall"},
     "wear": 1, "weight": 1},
    # Heavy, certainly usable entrance tile, four kilograms.
    {"id": "entry-heavy", "kind": "entry", "lot": "lot-heavy", "scale": 250,
     "material": "resin",
     "ports": {"north": "wall", "east": "ridge", "south": "wall", "west": "wall"},
     "wear": 1, "weight": 4},
]

CELLS = [
    {"cell": "entrance", "x": 1, "y": 1, "kind": "entry",
     "fixed_ports": {"west": "wall"}},
    {"cell": "walk", "x": 2, "y": 1, "kind": "walkway",
     "fixed_ports": {"east": "wall"}},
]

FLAGGED_MEASUREMENTS = [
    {"event": "slip-square-1", "ticket": "JC-001", "kind": "tile",
     "tile": "entry-square", "available": True, "measured_scale": 250,
     "measured_material": "resin", "inspector": "zhou"},
    {"event": "slip-square-2", "ticket": "JC-002", "kind": "tile",
     "tile": "entry-square", "available": True, "measured_scale": 270,
     "measured_material": "resin", "inspector": "li"},
]
CLEAN_TILES = ["walk-main", "entry-light-a", "entry-light-b", "entry-heavy"]


def build_measurements(ticket_second="JC-002", second_scale=270):
    rows = [dict(FLAGGED_MEASUREMENTS[0]),
            dict(FLAGGED_MEASUREMENTS[1], ticket=ticket_second, measured_scale=second_scale)]
    for tile_id in CLEAN_TILES:
        rows.append({"event": f"scan-{tile_id}", "kind": "tile", "tile": tile_id,
                     "available": True, "measured_scale": 250,
                     "measured_material": "resin"})
    return rows


DEFAULT_RANGES = {
    "scope": "plaza", "revision": 1, "at": 1796846500,
    "batches": [
        {"lot": "lot-walk", "low": 1, "high": 1},
        {"lot": "lot-square", "low": 1, "high": 1},
        {"lot": "lot-la", "low": 0.5, "high": 0.5},
        {"lot": "lot-lb", "low": 0.5, "high": 0.5},
        {"lot": "lot-heavy", "low": 1, "high": 1},
    ],
    "joint_ranges": [
        {"id": "light-pair", "lots": ["lot-la", "lot-lb"], "low": 0.5, "high": 0.5}],
}

CORRECTED_RANGES = {
    "scope": "plaza", "revision": 2, "at": 1796846800,
    "batches": [
        {"lot": "lot-walk", "low": 1, "high": 1},
        {"lot": "lot-square", "low": 1, "high": 1},
        {"lot": "lot-la", "low": 0, "high": 0, "embargo": True},
        {"lot": "lot-lb", "low": 0, "high": 0, "embargo": True},
        {"lot": "lot-heavy", "low": 1, "high": 1},
    ],
    "joint_ranges": [
        {"id": "light-pair", "lots": ["lot-la", "lot-lb"], "low": 0, "high": 0}],
}


class BoxWorld:
    def __init__(self, testcase, ticket_second="JC-002", publish_ranges=True,
                 ranges=None, stream="plaza-trip"):
        self.testcase = testcase
        self.directory = TemporaryDirectory()
        testcase.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "box.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.stream = stream
        self.app.dispatch("stage-tactile-map-stock",
                          {"feed": "plaza-sheet", "rows": CATALOG_ROWS})
        self.app.dispatch("publish-tactile-map-stock",
                          {"feed": "plaza-sheet", "expected_version": 0, "reason": "r"})
        self.frame = self.app.dispatch("measure-tile-inspections", {
            "stream": stream, "inventory_version": 1, "revision": 1,
            "observed_at": 1796846400,
            "measurements": build_measurements(ticket_second),
        })[0]
        self.recall = self.app.dispatch("recall-tactile-map-layout", {
            "request_id": "plaza-plan-1", "stream": stream,
            "cells": CELLS, "scale": 250, "material": "resin"})[0]
        if publish_ranges:
            self.ranges = ranges or DEFAULT_RANGES
            self.app.dispatch("publish-release-ranges", self.ranges)

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def issue_example_box(self, box_id="BOX-PLAZA-01", **overrides):
        data = {"box_id": box_id, "request_id": "order-req-1",
                "recommendation_id": "plaza-plan-1", "scope": "plaza",
                "cells": CELLS, "scale": 250, "material": "resin",
                "weight_limit": 2, "driver_weight": 2, "target_cheng": 10}
        data.update(overrides)
        return self.dispatch("issue-spare-box-order", data)
