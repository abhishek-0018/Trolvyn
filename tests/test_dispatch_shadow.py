import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

from backend.dispatch_shadow import DispatchShadow, balance_assignment, candidate_inputs
from backend.live import LiveReplay
from backend.replay import MemoryStore
from scripts.replay_demo import demo_events
from scripts.remote_sender import TUG_FIELDS, csv_packet
from scripts.validate_csv import CASE_TUGS


ROOT = Path(__file__).resolve().parents[1]


class DispatchShadowTests(unittest.TestCase):
    def setUp(self):
        self.events = list(demo_events(ROOT / "data"))
        self.routes = (ROOT / "routes.csv").read_text(encoding="utf-8-sig")

    def test_recommendations_are_traced_once_without_replacing_assignments(self):
        baseline, shadow = MemoryStore(), MemoryStore()
        seen = []

        def scorer(candidates):
            seen.append(candidates)
            return {"selected_tug": "T03", "ranked": [{"tug_id": "T03"}], "ineligible": {}}

        normal = LiveReplay(baseline, self.routes)
        observer = LiveReplay(shadow, self.routes, dispatch_shadow=DispatchShadow(scorer))
        with redirect_stdout(StringIO()) as output:
            for _, kind, _, payload in self.events:
                self.assertEqual(normal.receive(kind, payload), observer.receive(kind, payload))
            observer.receive("flight", self.events[0][3])
        self.assertEqual(shadow.records("Tasks"), baseline.records("Tasks"))
        self.assertEqual(shadow.records("Telemetry"), baseline.records("Telemetry"))
        self.assertEqual(len(seen), len(CASE_TUGS))
        reports = [json.loads(line) for line in output.getvalue().splitlines()]
        first = reports[0]
        self.assertEqual((first["rotation_tug"], first["recommended_tug"]), ("T01", "T03"))
        self.assertEqual(len(reports), len(CASE_TUGS))
        first_task = next(trace for trace in shadow.trace if trace["to"] == "Tasks")
        self.assertEqual(first["trace_id"], first_task["trace_id"])
        self.assertTrue(any(item["task_type"] == "ARRIVAL" and item["pickup_zone"] == "A3"
                            and item["dropoff_zone"] == "BHS01" for batch in seen for item in batch))
        self.assertTrue(any(item["faulted"] and not item["available"] for batch in seen for item in batch))

    def test_scoring_error_does_not_reject_flight_or_change_assignment(self):
        def fails(_):
            raise RuntimeError("test error")

        store = MemoryStore()
        replay = LiveReplay(store, self.routes, dispatch_shadow=DispatchShadow(fails))
        with redirect_stdout(StringIO()):
            result = replay.receive("flight", self.events[0][3])
        self.assertGreater(result["messages_staged"], 0)
        self.assertEqual(store.records("Tasks")[0]["tug_id"], "T01")
        self.assertEqual(store.trace[-1]["payload"]["status"], "error")
        self.assertIsNone(store.trace[-1]["payload"]["recommended_tug"])

    def test_recent_work_includes_failed_attempt_and_ignores_fault_downtime(self):
        store = MemoryStore()
        for second, state in ((0, "TO_PICKUP"), (8, "SCANNING"), (15, "FAULT"), (55, "FAULT")):
            store.put("Telemetry", (second,), {
                "tug_id": "T01", "task_id": "attempt", "state": state, "battery_pct": 85,
                "ts": f"2026-12-13T12:00:{second:02d}+00:00",
            })
        task = {"task_id": "next", "operation": "DEPARTURE", "stand": "A1", "priority": "HIGH",
                "etd": "2026-12-13T12:10:00+00:00"}
        candidates = {item["tug_id"]: item for item in candidate_inputs(task, store)}
        self.assertEqual(candidates["T01"]["recent_work_sec"], 15)
        self.assertEqual(candidates["T02"]["recent_work_sec"], 0)
        self.assertFalse(candidates["T01"]["available"])

    def test_workload_can_break_near_tie_without_overriding_deadline(self):
        candidates = [
            {"tug_id": tug, "deadline_in_sec": 150, "battery_pct": 95, "recent_work_sec": work}
            for tug, work in (("T01", 20), ("T02", 0), ("T03", 0))
        ]
        ranked = [
            {"tug_id": tug, "predicted_completion_sec": seconds, "predicted_energy_pct": 8}
            for tug, seconds in (("T01", 145), ("T02", 149), ("T03", 151))
        ]
        pick, details = balance_assignment("T01", candidates, ranked)
        self.assertEqual((pick, details["reason"]), ("T02", "recent_workload"))
        self.assertEqual(details["recent_work_sec"], {"T01": 20, "T02": 0})
        ranked[1]["predicted_completion_sec"] = 151
        self.assertEqual(balance_assignment("T01", candidates, ranked), ("T01", None))
        candidates[0]["deadline_in_sec"] = 180
        ranked[1]["predicted_completion_sec"] = 154
        ranked[2]["predicted_completion_sec"] = 155
        self.assertEqual(balance_assignment("T01", candidates, ranked), ("T01", None))

    def test_delivered_return_preserves_completion_and_allows_reassignment(self):
        store = MemoryStore()
        replay = LiveReplay(store, self.routes)
        for _, kind, _, payload in self.events[:10]:
            replay.receive(kind, payload)
        delivered = store.get("Tasks", ("TASK001",))
        self.assertEqual(delivered["status"], "DONE")
        sample = store.records("Telemetry")[-1]
        returning = {key: sample.get(key, "") for key in (*TUG_FIELDS, "battery_pct")}
        returning.update(state="RETURNING", dist_mm=100,
                         ts=(datetime.fromisoformat(sample["ts"]) + timedelta(seconds=3)).isoformat())
        for key, value in returning.items():
            returning[key] = "" if value is None else str(value).lower() if isinstance(value, bool) else value
        replay.receive("tug", csv_packet(list(returning), returning).decode())
        self.assertEqual(store.get("Tasks", ("TASK001",))["status"], "DONE")
        next_task = {**delivered, "task_id": "next"}
        t01 = candidate_inputs(next_task, store)[0]
        self.assertTrue(t01["available"])
        self.assertEqual(t01["tug_zone"], "A1")
        store.put("Tasks", ("reserved",), {**delivered, "task_id": "reserved", "status": "PLANNED"})
        self.assertFalse(candidate_inputs(next_task, store)[0]["available"])

    def test_missing_uld_tug_becomes_available_when_it_reports_parked(self):
        store = MemoryStore()
        replay = LiveReplay(store, self.routes)
        for _, kind, _, payload in self.events[:28]:
            replay.receive(kind, payload)
        task = store.get("Tasks", ("TASK003",))
        self.assertEqual(task["status"], "RETURNING")
        next_task = {**task, "task_id": "next"}
        t03 = lambda: next(row for row in candidate_inputs(next_task, store) if row["tug_id"] == "T03")
        self.assertFalse(t03()["available"])
        sample = store.records("Telemetry")[-1]
        parked = {key: sample.get(key, "") for key in (*TUG_FIELDS, "battery_pct")}
        parked.update(state="PARKED", battery_pct="65", dist_mm="0", uld_match="", rfid_uid="", alert_code="",
                      ts=(datetime.fromisoformat(sample["ts"]) + timedelta(seconds=3)).isoformat())
        parked["obstacle_mm"] = ""
        replay.receive("tug", csv_packet(list(parked), parked).decode())
        self.assertEqual(store.get("Tasks", ("TASK003",))["status"], "RETURNING")
        self.assertTrue(t03()["available"])
