import csv
import unittest
from io import StringIO
from pathlib import Path

from backend.replay import (
    MemoryStore, apply_telemetry, build_command_message, dispatch_task,
    ingest_flights, parse_tug_row, plan_tasks,
)
from scripts.validate_csv import TUG_COLUMNS, ValidationError


ROOT = Path(__file__).resolve().parents[1]


def message(row):
    stream = StringIO(newline="")
    csv.DictWriter(stream, fieldnames=list(row)).writeheader()
    csv.DictWriter(stream, fieldnames=list(row)).writerow(row)
    return stream.getvalue()


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.flight_count = ingest_flights(
            self.store, (ROOT / "data/flights.csv").read_text(encoding="utf-8-sig")
        )
        self.tasks = plan_tasks(self.store)
        with (ROOT / "data/tug.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.samples = list(csv.DictReader(stream))

    def replay(self, case):
        return [
            apply_telemetry(self.store, message(row))
            for row in self.samples if row["case_id"] == case
        ]

    def status(self, task_id):
        return self.store.get("Tasks", (task_id,))["status"]

    def alerts(self):
        return [row["detected_alert_code"] for row in self.store.records("Alerts")]

    def test_ingest_plan_and_dispatch(self):
        self.assertEqual(self.flight_count, 49)
        self.assertEqual(len(self.store.records("Flights")), 49)
        self.assertEqual(
            [(task["task_id"], task["uld_id"]) for task in self.tasks],
            [("TASK001", "ULD01"), ("TASK002", "ULD06"), ("TASK003", "ULD11"),
             ("TASK004", "ULD16"), ("TASK005", "ULD21"), ("TASK006", "ULD26"),
             ("TASK007", "ULD34"), ("TASK008", "ULD42")],
        )
        self.assertEqual(plan_tasks(self.store), self.tasks)
        self.assertEqual([task["tug_id"] for task in self.tasks], ["T01", "T02", "T03", "T01", "T02", "T03", "T01", "T02"])
        routes = (ROOT / "routes.csv").read_text(encoding="utf-8")
        messages = dispatch_task(self.store, "TASK001", routes)
        self.assertEqual([entry["topic"] for entry in messages],
                         ["trolvyn/T01/task"] * 3 + ["trolvyn/T01/command"])
        fields = "task_id uld_uid leg step turn_deg dist_mm".split()
        steps = [["PICKUP", "1", "0", "600"], ["STAND", "1", "90", "400"],
                 ["STAND", "2", "0", "900"]]
        for entry, step in zip(messages[:3], steps):
            self.assertEqual(list(csv.reader(StringIO(entry["payload"]))),
                             [fields, ["TASK001", "04A1B201", *step]])
        self.assertEqual(messages[-1]["payload"].splitlines(), ["task_id,command", "TASK001,START"])
        for entry in messages:
            self.assertEqual(entry["qos"], 1)
            self.assertFalse(entry["retain"])
        for command in ("STOP", "RESUME", "CANCEL"):
            self.assertIn(f"TASK001,{command}", build_command_message(self.tasks[0], command)["payload"])

    def test_dispatches_only_the_assigned_a2_route(self):
        routes = (ROOT / "routes.csv").read_text(encoding="utf-8")
        for task_id in ("TASK002", "TASK005"):
            with self.subTest(task_id=task_id):
                self.assertEqual(self.store.get("Tasks", (task_id,))["stand"], "A2")
                messages = dispatch_task(self.store, task_id, routes)
                steps = [list(csv.reader(StringIO(entry["payload"])))[1][2:] for entry in messages[:-1]]
                self.assertEqual(steps, [["PICKUP", "1", "0", "600"], ["STAND", "1", "90", "400"],
                                         ["STAND", "2", "90", "350"], ["STAND", "3", "-90", "550"]])

    def test_normal_matches_and_finishes(self):
        events = self.replay("NORMAL")
        self.assertEqual(self.status("TASK001"), "DONE")
        self.assertEqual(len(self.store.records("Telemetry")), 5)
        self.assertTrue(self.store.records("Telemetry")[1]["uld_match"])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(events[1][-1]["payload"]["position"]["leg"], "PICKUP")
        self.assertEqual(events[2][-1]["payload"]["position"]["leg"], "STAND")

    def test_fleet_arrival_dispatch_and_charging_keep_delivery_outcomes(self):
        routes = (ROOT / "routes.csv").read_text(encoding="utf-8")
        arrival = self.store.get("Tasks", ("TASK008",))
        self.assertEqual((arrival["operation"], arrival["tug_id"], arrival["stand"]), ("ARRIVAL", "T02", "A3"))
        messages = dispatch_task(self.store, "TASK008", routes)
        steps = [list(csv.reader(StringIO(entry["payload"])))[1][2:] for entry in messages[:-1]]
        self.assertEqual(steps[4:], [["STAND", "1", "180", "250"], ["STAND", "2", "90", "650"],
                                    ["STAND", "3", "-90", "400"]])
        self.replay("ARRIVAL_A3")
        self.replay("FLEET_A2")
        self.assertEqual(self.status("TASK008"), "DONE")
        self.assertEqual(self.status("TASK007"), "DONE")
        self.assertEqual(self.store.get("Positions", ("TASK007",))["battery_pct"], 95)

    def test_mismatch_recovers_at_the_next_platform_and_delivers(self):
        events = self.replay("ULD_MISMATCH")
        self.assertEqual(self.alerts(), ["ULD_MISMATCH"])
        self.assertEqual(self.store.records("Alerts")[0]["rfid_uid"], "04A1B207")
        self.assertEqual(events[1][-1]["payload"]["telemetry"]["rfid_uid"], "04A1B206")
        self.assertEqual(events[1][-1]["payload"]["position"]["dist_mm"], 806)
        self.assertEqual([event[-1]["payload"]["telemetry"]["state"] for event in events],
                         ["SCANNING", "SCANNING", "TO_STAND", "UNLOADING", "DONE"])
        self.assertEqual(events[-1][-1]["payload"]["position"]["dist_mm"], 1295)
        self.assertEqual(self.store.get("Tasks", ("TASK002",))["stand"], "A2")
        self.assertEqual(self.status("TASK002"), "DONE")

    def test_missing_after_two_slots_then_return(self):
        events = self.replay("ULD_MISSING")
        self.assertEqual(self.alerts(), ["ULD_MISSING"])
        self.assertEqual(self.store.records("Alerts")[0]["dist_mm"], 806)
        self.assertEqual(self.status("TASK003"), "RETURNING")
        self.assertEqual(events[-1][-1]["payload"]["position"]["leg"], "RETURN")

    def test_encoder_fault_freezes_position(self):
        events = self.replay("ENCODER_FAULT")
        self.assertEqual(self.alerts(), ["ENCODER_L_FAULT", "ENCODER_L_FAULT"])
        self.assertEqual(self.status("TASK004"), "FAULT")
        self.assertEqual(events[2][-1]["payload"]["position"], events[4][-1]["payload"]["position"])

    def test_obstacle_blocks_then_resumes_and_finishes(self):
        events = self.replay("OBSTACLE")
        self.assertEqual(self.alerts(), ["OBSTACLE", "OBSTACLE"])
        self.assertEqual([group[-1]["payload"]["telemetry"]["state"] for group in events],
                         ["TO_STAND", "BLOCKED", "BLOCKED", "TO_STAND", "DONE"])
        self.assertEqual(events[1][-1]["payload"]["position"], events[2][-1]["payload"]["position"])
        self.assertEqual(self.status("TASK005"), "DONE")

    def test_cloud_independently_flags_rfid_disagreement(self):
        sample = {**self.samples[5], "alert_code": "", "uld_match": "true"}
        apply_telemetry(self.store, message(sample))
        self.assertEqual(self.alerts(), ["RFID_FLAG_DISAGREEMENT", "ULD_MISMATCH"])

    def test_cloud_detects_sensor_conditions_without_device_alerts(self):
        for sample in self.samples:
            apply_telemetry(self.store, message({**sample, "alert_code": ""}))
        self.assertEqual(self.alerts(), [
            "ULD_MISMATCH", "ULD_MISSING", "ENCODER_L_FAULT", "OBSTACLE", "OBSTACLE",
        ])
        self.assertEqual(len(self.store.records("Telemetry")), 49)

    def test_trace_and_duplicate_delivery(self):
        payload = message(self.samples[0])
        entries = apply_telemetry(self.store, payload)
        self.assertEqual(entries[0]["payload"], payload)
        self.assertEqual(entries[0]["fields_sent"], [*TUG_COLUMNS, "battery_pct"])
        self.assertEqual(len({entry["trace_id"] for entry in entries}), 1)
        self.assertTrue(all(entry["mode"] == "SIMULATED" for entry in self.store.trace))
        self.assertEqual([entry["seq"] for entry in self.store.trace],
                         list(range(1, len(self.store.trace) + 1)))
        self.assertEqual(apply_telemetry(self.store, payload), [])
        self.assertEqual(len(self.store.records("Telemetry")), 1)
        with self.assertRaisesRegex(ValidationError, "conflicting sample"):
            apply_telemetry(self.store, message({**self.samples[0], "dist_mm": "205"}))

    def test_parser_rejects_malformed_sample(self):
        with self.assertRaisesRegex(ValidationError, "nonnegative integer"):
            parse_tug_row(message({**self.samples[0], "dist_mm": "bad"}))
