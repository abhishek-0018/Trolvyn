import unittest

from backend.replay import MemoryStore, ingest_flight_row
from scripts.replay_demo import ROOT, demo_events, run_demo
from scripts.validate_csv import ValidationError


class TimedReplayTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.routes = (ROOT / "routes.csv").read_text(encoding="utf-8")

    def test_first_flight_row_plans_and_stages_start_once(self):
        events = list(demo_events(ROOT / "data"))
        first_row = events[0][3]
        second_row = events[2][3]
        with self.assertRaisesRegex(ValidationError, "first ULD"):
            ingest_flight_row(self.store, second_row, self.routes)
        self.assertEqual(self.store.records("Flights"), [])
        messages = ingest_flight_row(self.store, first_row, self.routes)
        self.assertEqual(len(messages), 4)
        self.assertEqual(messages[-1]["payload"].splitlines()[-1], "TASK001,START")
        self.assertEqual(ingest_flight_row(self.store, first_row, self.routes), [])
        self.assertEqual(ingest_flight_row(self.store, second_row, self.routes), [])
        self.assertEqual(len(self.store.records("Flights")), 2)
        self.assertEqual(len(self.store.records("Tasks")), 1)

    def test_all_rows_alternate_at_expected_offsets(self):
        elapsed = 0
        observed = []

        def advance(delay):
            nonlocal elapsed
            elapsed += delay

        def observe(line):
            observed.append((elapsed, line))
            if elapsed == 1:
                self.assertEqual(len(self.store.records("Flights")), 1)
                self.assertEqual(self.store.get("Tasks", ("TASK001",))["status"], "PLANNED")
                self.assertEqual(self.store.records("Telemetry"), [])
            if elapsed == 3:
                self.assertEqual(len(self.store.records("Telemetry")), 1)
                self.assertEqual(self.store.get("Tasks", ("TASK001",))["status"], "TO_PICKUP")

        run_demo(self.store, ROOT / "data", self.routes, clock=lambda: elapsed,
                 wait=advance, output=observe)
        self.assertEqual([offset for offset, _ in observed], list(range(1, 196, 2)))
        self.assertEqual([line.split()[2] for _, line in observed], ["flight", "tug"] * 49)
        self.assertEqual(len(self.store.records("Flights")), 49)
        self.assertEqual(len(self.store.records("Telemetry")), 49)
        self.assertEqual([task["status"] for task in self.store.records("Tasks")],
                         ["DONE", "DONE", "RETURNING", "FAULT", "DONE", "DONE", "DONE", "DONE"])
        # The arrival task dispatches four steps to A3 and three back to baggage handling.
        self.assertEqual(sum(entry["to"] == "Local outbox" for entry in self.store.trace), 39)
