import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from app.domain.contracts import POLICY
from app.service import CatalogService
from tests.support import PUBLISHER, VIEWER, nonempty_example

SCALE = 2_000_000
ROOT = Path(__file__).resolve().parents[1]


class ObservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="catalog-observation-")
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "catalog.sqlite3"
        self.catalog = CatalogService(self.database)
        self.generation = self.catalog.seed()["generation"]

    def observe(self, event="selected"):
        query, expected = nonempty_example()
        result = self.catalog.search(VIEWER, query, observe=True)
        return {"impression_id": result["impression_id"], "item_id": expected, "event": event}

    def test_rare_selection_and_memory_at_two_million_exposures(self):
        code = (
            "import json, resource, sys\n"
            "from app.service import CatalogService\n"
            "from app import observability\n"
            "service = CatalogService(sys.argv[1])\n"
            "generation = int(sys.argv[2])\n"
            "with service.store.transaction() as db:\n"
            "    result = observability.measurements(db, generation)\n"
            "peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
            "print(json.dumps({'impressions': result['impressions'],\n"
            "                  'events': result['events'],\n"
            "                  'selected_rate': result['event_impression_rates']['selected'],\n"
            "                  'peak_bytes': peak * 1024}))\n"
        )
        with self.catalog.store.transaction(write=True) as db:
            db.execute(
                "INSERT INTO impressions(id,actor,generation,ids) "
                "WITH RECURSIVE counter(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM counter "
                "WHERE n < ?) SELECT printf('bulk-%08d',n),?,?,'[\"XR-1\"]' FROM counter",
                (SCALE, VIEWER.name, self.generation),
            )
            db.execute("INSERT INTO responses(impression,item,event) "
                       "VALUES ('bulk-00000001','XR-1','selected')")
        environment = {**os.environ, "PYTHONPATH": str(ROOT)}
        completed = subprocess.run(
            [sys.executable, "-c", code, str(self.database), str(self.generation)],
            cwd=str(ROOT), env=environment, capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["impressions"], SCALE)
        self.assertEqual(report["events"], {"selected": 1})
        self.assertNotEqual(report["selected_rate"], 0)
        self.assertEqual(report["selected_rate"], 1 / SCALE)
        self.assertLess(report["peak_bytes"], 256 * 1024 * 1024)

    def test_archived_generation_readings_survive_a_new_release(self):
        payload = self.observe("completed")
        self.catalog.add_feedback(VIEWER, payload)
        before = self.catalog.measurements(PUBLISHER, self.generation)
        staged = self.catalog.edit(PUBLISHER, "stage", {"policy": {**POLICY, "marker": "next"}}, "stage")
        released = self.catalog.edit(
            PUBLISHER, "publish",
            {"revision": staged["revision"], "expected_generation": self.generation}, "publish")
        self.assertGreater(released["generation"], self.generation)
        self.assertEqual(self.catalog.measurements(PUBLISHER, self.generation), before)
        current = self.catalog.measurements(PUBLISHER, released["generation"])
        self.assertEqual(current["impressions"], 0)
        self.assertEqual(current["previous"], {k: v for k, v in before.items()
                                                if k not in {"previous", "delta"}})

    def test_in_flight_read_keeps_one_snapshot_and_later_read_sees_new_feedback(self):
        from app import observability
        payload = self.observe()
        reader = self.catalog.store.connect()
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        before = observability.measurements(reader, self.generation)
        self.assertTrue(self.catalog.add_feedback(VIEWER, payload)["recorded"])
        during = observability.measurements(reader, self.generation)
        self.assertEqual(during, before)
        self.assertEqual(during["events"], {})
        reader.commit()
        after = self.catalog.measurements(PUBLISHER, self.generation)
        self.assertEqual(after["impressions"], before["impressions"])
        self.assertEqual(after["events"], {"selected": 1})

    def test_retry_of_feedback_is_counted_once_across_readings(self):
        payload = self.observe()
        self.assertTrue(self.catalog.add_feedback(VIEWER, payload)["recorded"])
        first = self.catalog.measurements(PUBLISHER, self.generation)
        self.assertEqual(first["events"], {"selected": 1})
        self.assertFalse(self.catalog.add_feedback(VIEWER, payload)["recorded"])
        self.assertEqual(self.catalog.measurements(PUBLISHER, self.generation), first)


if __name__ == "__main__":
    unittest.main()
