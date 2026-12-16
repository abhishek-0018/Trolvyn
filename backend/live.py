"""Share the replay store between the HTTP receiver and WebSocket subscribers."""

import json
import csv
import tomllib
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from threading import Condition, Thread
from time import time
from uuid import uuid4

from backend.replay import apply_telemetry, ingest_flight_row, now, parse_flight_rows, trace_hop
from scripts.replay_demo import demo_events, send_on_schedule
from scripts.validate_csv import DEMO_TASKS, ROW_COUNT, require


ROOT = Path(__file__).resolve().parents[1]


class LiveReplay:
    def __init__(self, store, routes_csv, *, dispatch_shadow=None):
        self.store = store
        self.routes_csv = routes_csv
        self.route = {
            "steps": list(csv.DictReader(StringIO(routes_csv))),
            **tomllib.loads((ROOT / "routes.toml").read_text(encoding="utf-8")),
        }
        self.changed = Condition()
        self.stream_id = str(uuid4())
        self.demo_running = False
        self.dispatch_shadow = dispatch_shadow

    def receive(self, kind, payload, *, external=True):
        with self.changed:
            require(not external or not self.demo_running, "replay", "dashboard demo is running")
            if kind == "flight":
                cursor = len(self.store.trace)
                messages = ingest_flight_row(self.store, payload, self.routes_csv)
                result = {"messages_staged": len(messages)}
                if self.dispatch_shadow:
                    for entry in self.store.trace[cursor:]:
                        if entry["from"] == "Planner" and entry["to"] == "Tasks":
                            self.dispatch_shadow.record(self.store, entry)
            else:
                entries = apply_telemetry(self.store, payload,
                                          protocol="HTTP CSV" if external else "In-process CSV")
                result = {"duplicate": not entries}
            self.changed.notify_all()
            return result

    def start_demo(self, flights_csv=None):
        flights = parse_flight_rows(flights_csv) if flights_csv is not None else None
        if flights is not None:
            require(len(flights) in {25, ROW_COUNT}, "flights.csv", f"expected 25 or {ROW_COUNT} data rows")
        events = list(demo_events(ROOT / "data", flights))
        with self.changed:
            require(not self.store.trace and not self.demo_running, "replay",
                    "receiver already has a run; restart the backend for a new run")
            self.demo_running = True

        def run():
            try:
                send_on_schedule(events, lambda kind, row: self.receive(kind, row, external=False))
            finally:
                with self.changed:
                    self.demo_running = False

        Thread(target=run, daemon=True).start()

    def snapshot(self, cursor=0):
        with self.changed:
            return {"mode": "SIMULATED", "stream_id": self.stream_id, "route": self.route,
                    "traces": self.store.trace[cursor:]}

    def wait_for_snapshot(self, cursor, initial):
        with self.changed:
            if not initial and cursor == len(self.store.trace):
                self.changed.wait(timeout=4)
            return self.snapshot(cursor)

    def stream(self, socket, *, expires_at=None, authorize=None):
        from websockets.exceptions import ConnectionClosed

        if socket.request.path != "/live":
            socket.close(1008, "Unknown endpoint")
            return
        cursor = 0
        stream_id = None
        initial = True
        try:
            while (expires_at is None or time() < expires_at) and (authorize is None or authorize()):
                snapshot = self.wait_for_snapshot(cursor, initial)
                initial = False
                if snapshot["stream_id"] != stream_id:
                    if cursor:
                        snapshot = self.snapshot()
                    stream_id = snapshot["stream_id"]
                    cursor = 0
                if snapshot["traces"]:
                    cursor = snapshot["traces"][-1]["seq"]
                socket.send(json.dumps(snapshot))
            socket.close(1008, "Dashboard session expired")
        except ConnectionClosed:
            return


class CloudReplay(LiveReplay):
    def __init__(self, store, routes_csv, *, dispatch_shadow=None, dispatch_audit=None, operator_window=0):
        super().__init__(store, routes_csv, dispatch_shadow=dispatch_shadow)
        self.dispatch_audit = dispatch_audit
        self.operator_window = operator_window

    def _update_assignment(self, tx, task, report):
        updated = {**task, "tug_id": report["assigned_tug"], "status": "PLANNED"}
        tx.put("Tasks", (task["task_id"],), updated)
        trace_hop(tx, report["trace_id"], task["task_id"], "Planner", "Tasks", "Storage",
                  updated, updated, report["planned_at"])

    def acknowledge_alert(self, sequence, trace_id, actor):
        def save(tx):
            entry = self.store.trace_at(sequence) if sequence <= tx.head else None
            require(entry and entry["to"] == "Alerts" and entry["trace_id"] == trace_id,
                    "alerts", "This alert is no longer in the current demo")
            row = entry["payload"]
            key = (row["task_id"], datetime.fromisoformat(row["ts"]), row["detected_alert_code"])
            alert = tx.get("Alerts", key)
            require(alert, "alerts", "This alert is no longer in the current demo")
            acknowledged_at = alert.get("acknowledged_at")
            acknowledged_by = alert.get("acknowledged_by")
            if not acknowledged_at:
                acknowledged_at = now()
                acknowledged_by = actor["name"]
                tx.put("Alerts", key, {**alert, "acknowledged_at": acknowledged_at,
                                       "acknowledged_by": acknowledged_by, "acknowledged_by_id": actor["sub"]})
                payload = {"alert_seq": sequence, "alert_trace_id": trace_id, "acknowledged_at": acknowledged_at,
                           "acknowledged_by": acknowledged_by}
                trace_hop(tx, str(uuid4()), row["task_id"], "Operator", "Alert acknowledgment",
                          "HTTPS", payload, payload, acknowledged_at)
            return {"acknowledged_at": acknowledged_at, "acknowledged_by": acknowledged_by}

        return self.store.apply(save)

    def operator_dispatch(self, task_id, action=None, value=None, *, actor=None):
        from backend.dispatch_shadow import candidate_inputs, choose_assignment
        from ml.generate_dispatch_data import exclusion_reasons

        def save(tx):
            task = tx.get("Tasks", (task_id,))
            require(task and task["status"] == "QUEUED", "dispatch", "This task is no longer waiting for assignment")
            ts = now()
            if action == "auto":
                updated = {**task, "operator_until": ts, "automatic_requested": True}
                report = self._retry(tx, updated)
                if report:
                    return {"status": "PLANNED", "assigned_tug": report["assigned_tug"]}, report, tx.generation
                tx.put("Tasks", (task_id,), updated)
                trace_hop(tx, str(uuid4()), task_id, "Operator", "Tasks", "Storage", updated, updated, ts)
                return {"status": "QUEUED"}, None, tx.generation
            require(not task.get("automatic_requested") and task.get("operator_until", "") > ts,
                    "dispatch", "The manual assignment window has closed")
            ready = any(row["uld_id"] == task["uld_id"] and row["uld_ready"] == "true"
                        for row in tx.records("Flights"))
            choices = [{"tug_id": candidate["tug_id"], "battery_pct": candidate["battery_pct"]}
                       for candidate in candidate_inputs(task, tx) if ready and not exclusion_reasons(candidate)]
            if action is None:
                return {"eligible": choices}, None, tx.generation
            require(any(item["tug_id"] == value for item in choices), "dispatch", "That tug is no longer eligible")
            report = choose_assignment(self.dispatch_shadow, tx, task, str(uuid4()), ts)
            report.update(assigned_tug=value, assignment_source="operator", status="assigned")
            if actor:
                report.update(assigned_by=actor["name"], assigned_by_id=actor["sub"])
            self._update_assignment(tx, task, report)
            return {"status": "PLANNED", "assigned_tug": value}, report, tx.generation

        response, report, generation = self.store.apply(save)
        if report:
            self._write_audit([report], generation)
        return response

    def _retry(self, tx, task):
        from backend.dispatch_shadow import choose_assignment

        trace_id, ts = str(uuid4()), now()
        if task.get("operator_until", "") > ts:
            return None
        report = choose_assignment(self.dispatch_shadow, tx, task, trace_id, ts)
        if not report["assigned_tug"]:
            return None
        self._update_assignment(tx, task, report)
        return report

    def _write_audit(self, reports, generation):
        for report in reports:
            try:
                self.dispatch_audit.put(report, trace_table=self.store.tables["Trace"], generation=generation)
            except Exception as error:
                print(json.dumps({"mode": "SIMULATED", "event": "dispatch_audit_failed",
                                  "trace_id": report["trace_id"], "task_id": report["task_id"],
                                  "error_type": type(error).__name__}), flush=True)

    def retry_faulted_tasks(self):
        if not self.dispatch_audit:
            return

        def save(tx):
            reports = []
            for task in tx.records("Tasks"):
                if task["status"] == "QUEUED" and (task.get("failed_tugs") or task.get("operator_until")):
                    if report := self._retry(tx, task):
                        reports.append(report)
            return reports, tx.generation

        self._write_audit(*self.store.apply(save))

    def receive(self, kind, payload, *, external=True, timed_demo=False):
        trace_id = str(uuid4())
        parsed = parse_flight_rows(payload)
        require(len(parsed) == 1, "flights.csv", "expected one data row")
        _, row = parsed[0]
        task_id = DEMO_TASKS.get(row["case_id"], (None, None))[0]

        def save(tx):
            reports = []

            def select_tug(store, task, planning_trace_id, ts):
                from backend.dispatch_shadow import choose_assignment

                if self.operator_window and not timed_demo:
                    task["operator_until"] = (datetime.fromisoformat(ts) +
                                              timedelta(seconds=self.operator_window)).isoformat()
                    return None
                report = choose_assignment(self.dispatch_shadow, store, task, planning_trace_id, ts)
                reports.append(report)
                return report["assigned_tug"]

            ingest_flight_row(tx, payload, self.routes_csv, stage_messages=False, trace_id=trace_id,
                              select_tug=select_tug if self.dispatch_audit else None)
            flight = next((entry for entry in tx.entries if entry["to"] == "Flights"), None)
            task = tx.get("Tasks", (task_id,))
            if task["status"] == "QUEUED" and not reports and self.dispatch_audit:
                if report := self._retry(tx, task):
                    reports.append(report)
                    task = tx.get("Tasks", (task_id,))
            return flight, task, reports, tx.generation

        entry, task, reports, generation = self.store.apply(save)
        self._write_audit(reports, generation)
        receipt = {"request_id": trace_id, "trace_id": trace_id if entry else None,
                   "duplicate": entry is None, "assigned_tug": task["tug_id"], "status": task["status"]}
        if task.get("fault_retry"):
            receipt["fault_retry_enabled"] = True
        if task.get("failed_tugs"):
            receipt["failed_tugs"] = task["failed_tugs"]
        details = {key: row[key] for key in ("case_id", "flight_id", "uld_id", "etd")}
        print(json.dumps({"mode": "SIMULATED", "event": "flight_ingest", "received_at": now(),
                          "task_id": task_id, **details, **receipt}), flush=True)
        return receipt

    def snapshot(self, cursor=0):
        _, generation, resetting = self.store.state()
        traces = [] if resetting else self.store.traces_after(cursor)
        _, confirmed, resetting = self.store.state()
        return {"mode": "SIMULATED", "stream_id": f"{self.stream_id}:{confirmed}", "route": self.route,
                "can_acknowledge": True, "can_dispatch": bool(self.operator_window),
                "traces": traces if generation == confirmed and not resetting else []}

    def wait_for_snapshot(self, cursor, initial):
        if not initial:
            with self.changed:
                self.changed.wait(timeout=1)
        return self.snapshot(cursor)
