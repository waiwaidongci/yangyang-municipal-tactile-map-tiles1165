"""Two inspection slips for one tile: both readings count and the ticket
number must not move the maximum scale deviation.  The readback latency
contract (19th fastest of twenty calls <= 100 ms) is covered both in-process
and over HTTP with two inspectors.
"""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import tile_layout
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.http_api import ApiServer
from tests.box_support import CATALOG_ROWS, build_measurements


def catalog_dict():
    return {row["id"]: tile_layout.asset(row) for row in CATALOG_ROWS}


class ScaleSlipJudgmentTests(unittest.TestCase):
    def test_aggregation_counts_both_readings_and_ignores_ticket_identity(self):
        catalog = catalog_dict()
        first = [tile_layout.measurement(row) for row in build_measurements("TICKET-A")[:2]]
        second = [tile_layout.measurement(row) for row in build_measurements("TICKET-CHANGED")[:2]]

        summary_a = tile_layout.scale_summary(catalog, first)["entry-square"]
        summary_b = tile_layout.scale_summary(catalog, second)["entry-square"]
        self.assertEqual(summary_a["max_deviation"], 20)
        self.assertEqual(summary_b["max_deviation"], 20)
        self.assertEqual(summary_a["status"], "review")
        self.assertEqual([r["ticket"] for r in summary_a["readings"]], ["JC-001", "TICKET-A"])
        self.assertEqual([r["ticket"] for r in summary_b["readings"]], ["JC-001", "TICKET-CHANGED"])

        findings_a = tile_layout.analyze(catalog, first)
        findings_b = tile_layout.analyze(catalog, second)
        scale_a = [f for f in findings_a if f["rule"] == "scale_reconciliation"]
        scale_b = [f for f in findings_b if f["rule"] == "scale_reconciliation"]
        self.assertEqual(len(scale_a), 1)
        self.assertEqual(len(scale_b), 1)
        self.assertEqual((scale_a[0]["subject"], scale_a[0]["residual"]), ("entry-square", 20))
        self.assertEqual((scale_b[0]["subject"], scale_b[0]["residual"]), ("entry-square", 20))
        self.assertEqual(len(scale_a[0]["evidence"]["readings"]), 2)

    def test_ticket_change_through_service_keeps_max_deviation(self):
        for ticket in ("JC-002", "RENAMED-SECOND-SLIP-9"):
            directory = TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            app = Application(Path(directory.name) / "s.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
            app.dispatch("stage-tactile-map-stock", {"feed": "f", "rows": CATALOG_ROWS[:2]})
            app.dispatch("publish-tactile-map-stock",
                        {"feed": "f", "expected_version": 0, "reason": "r"})
            app.dispatch("measure-tile-inspections", {
                "stream": "sq", "inventory_version": 1, "revision": 1,
                "observed_at": 1796846400,
                "measurements": build_measurements(ticket)[:2] + [
                    {"event": "scan-walk-main", "kind": "tile", "tile": "walk-main",
                     "available": True, "measured_scale": 250, "measured_material": "resin"}],
            })
            result = app.dispatch("scale-readback", {"stream": "sq", "tile": "entry-square"})[0]
            self.assertEqual(result["max_deviation"], 20)
            self.assertEqual(result["status"], "review")
            self.assertEqual(result["readings"][1]["ticket"], ticket)

    def test_clean_tile_is_qualified(self):
        catalog = catalog_dict()
        rows = [tile_layout.measurement(row) for row in build_measurements(second_scale=250)[:2]]
        summary = tile_layout.scale_summary(catalog, rows)["entry-square"]
        self.assertEqual(summary["max_deviation"], 0)
        self.assertEqual(summary["status"], "qualified")

    def test_ticket_alias_field_normalizes_and_max_helper_works(self):
        row = tile_layout.measurement({
            "event": "e1", "ticket_no": "PJ-9", "kind": "tile", "tile": "entry-square",
            "available": True, "measured_scale": 260, "measured_material": "resin"})
        self.assertEqual(row["ticket"], "PJ-9")
        catalog = catalog_dict()
        self.assertEqual(tile_layout.max_scale_deviation(catalog, [row], "entry-square"), 10)
        self.assertEqual(tile_layout.max_scale_deviation(catalog, [row]), 10)


class ReadbackLatencyTests(unittest.TestCase):
    def setUp(self):
        from tests.box_support import BoxWorld
        self.world = BoxWorld(self)
        self.app = self.world.app

    def _twenty_readbacks(self, call):
        def one(_):
            started = time.perf_counter()
            call()
            return (time.perf_counter() - started) * 1000.0
        with ThreadPoolExecutor(max_workers=2) as pool:  # two inspectors
            return sorted(pool.map(one, range(20)))

    def test_nineteenth_fastest_in_process_under_100ms(self):
        latencies = self._twenty_readbacks(
            lambda: self.app.dispatch("scale-readback",
                                       {"stream": "plaza-trip", "tile": "entry-square"}))
        self.assertLessEqual(latencies[18], 100.0, latencies)

    def test_nineteenth_fastest_over_http_under_100ms(self):
        server = ApiServer(("127.0.0.1", 0), self.app)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                                  daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        host, port = server.server_address

        def http_read():
            conn = HTTPConnection(host, port, timeout=5)
            body = json.dumps({"stream": "plaza-trip", "tile": "entry-square"})
            conn.request("POST", "/v1/actions/scale-readback", body,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = json.loads(response.read())
            conn.close()
            self.assertEqual(response.status, 200)
            self.assertEqual(payload["result"]["max_deviation"], 20)

        latencies = self._twenty_readbacks(http_read)
        self.assertLessEqual(latencies[18], 100.0, latencies)


if __name__ == "__main__":
    unittest.main()
