"""Local TROLVYN replay logic and its storage interface."""

import csv
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import StringIO
from typing import Protocol
from uuid import uuid4

from scripts.validate_csv import (
    ALERTS, BATTERY_COLUMN, BOOLEANS, CASE_TUGS, CHARGE_STATES, DEMO_TASKS, FLIGHT_COLUMNS, ROW_COUNT, STATES, TUG_COLUMNS,
    TUG_IDS, battery_level,
    require, timestamp, validate_flights,
)


SIMULATION = {"mode": "SIMULATED"}
ROUTE_COLUMNS = ("leg", "step", "turn_deg", "dist_mm")
TASK_COLUMNS = ("operation", "flight_id", "uld_id", "uld_uid", "collection", "stand", "priority", "etd")
COMMANDS = {"START", "STOP", "RESUME", "CANCEL"}
LEGS = {
    "TO_PICKUP": "PICKUP", "SCANNING": "PICKUP",
    "TO_STAND": "STAND", "TO_BHS": "STAND", "BLOCKED": "STAND",
    "UNLOADING": "STAND", "DONE": "STAND", "RETURNING": "RETURN",
}


class Store(Protocol):
    def put(self, table: str, key: tuple, record: dict) -> None: ...
    def records(self, table: str) -> list[dict]: ...
    def get(self, table: str, key: tuple) -> dict | None: ...
    def append_trace(self, record: dict) -> dict: ...


@dataclass
class MemoryStore:
    tables: dict = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)

    def put(self, table, key, record):
        self.tables.setdefault(table, {})[key] = deepcopy(record)

    def records(self, table):
        return deepcopy(list(self.tables.get(table, {}).values()))

    def get(self, table, key):
        return deepcopy(self.tables.get(table, {}).get(key))

    def append_trace(self, record):
        entry = deepcopy({**record, "seq": len(self.trace) + 1})
        self.trace.append(entry)
        return deepcopy(entry)


def trace_hop(store: Store, trace_id, task_id, source, destination, protocol, fields, payload, ts,
              *, received_at=None):
    return store.append_trace({
        **SIMULATION, "trace_id": trace_id, "task_id": task_id,
        "from": source, "to": destination, "protocol": protocol,
        "fields_sent": list(fields), "payload": payload, "ts": ts,
        **({"received_at": received_at} if received_at is not None else {}),
    })


def now():
    return datetime.now(timezone.utc).isoformat()


def parse_flight_rows(payload):
    reader = csv.reader(StringIO(payload, newline=""), strict=True)
    require(next(reader, None) == FLIGHT_COLUMNS, "flights.csv", "unexpected CSV header")
    rows = []
    for values in reader:
        location = f"flights.csv:{reader.line_num}"
        require(len(values) == len(FLIGHT_COLUMNS), location, "wrong number of columns")
        rows.append((location, dict(zip(FLIGHT_COLUMNS, values))))
    return rows


def store_flights(store: Store, rows, payload, task_id=None, *, source="flights.csv", protocol="CSV", trace_id=None):
    trace_id, ts = trace_id or str(uuid4()), now()
    trace_hop(store, trace_id, task_id, source, "Ingest", protocol, FLIGHT_COLUMNS, payload, ts)
    for _, row in rows:
        store.put("Flights", (row["case_id"], row["uld_id"]), {**row, **SIMULATION})
        trace_hop(store, trace_id, task_id, "Ingest", "Flights", "Storage", FLIGHT_COLUMNS, row, ts)


def ingest_flights(store: Store, payload: str):
    rows = parse_flight_rows(payload)
    require(len(rows) in {25, ROW_COUNT}, "flights.csv", f"expected 25 or {ROW_COUNT} data rows")
    validate_flights(rows, "flights.csv")
    store_flights(store, rows, payload)
    return len(rows)


def ingest_flight_row(store: Store, payload: str, routes_csv: str, *, stage_messages=True,
                      trace_id=None, select_tug=None):
    """Accept one header-plus-row flight message and stage START for a new case."""
    rows = parse_flight_rows(payload)
    require(len(rows) == 1, "flights.csv", "expected one data row")
    _, row = rows[0]
    key = (row["case_id"], row["uld_id"])
    existing = store.get("Flights", key)
    if existing is not None:
        require(existing == {**row, **SIMULATION}, "flights.csv", "conflicting flight row")
        return []

    flights = store.records("Flights")
    require(len(flights) < ROW_COUNT, "flights.csv", f"expected at most {ROW_COUNT} data rows")
    validate_flights([*(("Flights", flight) for flight in flights), *rows],
                     "flights.csv", partial=len(flights) < ROW_COUNT - 1)
    task_id, _ = DEMO_TASKS[row["case_id"]]
    first_row = store.get("Tasks", (task_id,)) is None
    if first_row:
        # Check the route before recording a flight that requires dispatch.
        build_task_messages({**row, "task_id": task_id, "tug_id": CASE_TUGS.get(row["case_id"], "T01")}, routes_csv)
    if stage_messages:
        store_flights(store, rows, payload, task_id)
    else:
        store_flights(store, rows, payload, task_id, source="External application",
                      protocol="HTTPS CSV", trace_id=trace_id)
    if first_row:
        plan_tasks(store, trace_id=trace_id, select_tug=select_tug)
        if stage_messages:
            return dispatch_task(store, task_id, routes_csv)
    return []


def plan_tasks(store: Store, *, trace_id=None, select_tug=None):
    planned = []
    seen_cases = set()
    for flight in store.records("Flights"):
        case = flight["case_id"]
        if case in seen_cases:
            continue
        seen_cases.add(case)
        task_id, _ = DEMO_TASKS[case]
        task = store.get("Tasks", (task_id,))
        if task is None:
            task = {
                "task_id": task_id, **{key: flight[key] for key in TASK_COLUMNS},
                "tug_id": None if select_tug else CASE_TUGS.get(case, "T01"),
                "status": "PLANNED", **SIMULATION,
            }
            task_trace_id, ts = trace_id or str(uuid4()), now()
            if select_tug:
                task["fault_retry"] = True
                task["tug_id"] = select_tug(store, task, task_trace_id, ts)
                if task["tug_id"] is None:
                    task["status"] = "QUEUED"
            trace_hop(store, task_trace_id, task_id, "Flights", "Planner", "Storage",
                      TASK_COLUMNS, {key: flight[key] for key in TASK_COLUMNS}, ts)
            store.put("Tasks", (task_id,), task)
            trace_hop(store, task_trace_id, task_id, "Planner", "Tasks", "Storage", task, task, ts)
        planned.append(task)
    return planned


def csv_message(topic, fields, values):
    stream = StringIO(newline="")
    csv.writer(stream).writerows((fields, values))
    return {"topic": topic, "payload": stream.getvalue(), "qos": 1, "retain": False, **SIMULATION}


def build_task_messages(task, routes_csv: str):
    reader = csv.DictReader(StringIO(routes_csv, newline=""), strict=True)
    require(reader.fieldnames == list(ROUTE_COLUMNS), "routes.csv", "unexpected CSV header")
    destination = task.get("stand", "A1")
    require(destination in {"A1", "A2", "A3"}, "routes.csv", "unknown aircraft stand")
    stand_leg = "STAND" if destination == "A1" else f"STAND_{destination}"
    steps = [route for route in reader if route["leg"] in {"PICKUP", stand_leg}]
    require({route["leg"] for route in steps} == {"PICKUP", stand_leg}, "routes.csv",
            f"missing pickup or stand route for {destination}")
    if task.get("operation") == "ARRIVAL":
        stand_steps = [step for step in steps if step["leg"] == stand_leg]
        outbound = [("PICKUP", index, step["turn_deg"], step["dist_mm"]) for index, step in enumerate(steps, 1)]
        inbound = [
            ("STAND", index, 180 if index == 1 else -int(stand_steps[-index + 1]["turn_deg"]), step["dist_mm"])
            for index, step in enumerate(reversed(stand_steps), 1)
        ]
        route_values = outbound + inbound
    else:
        route_values = [("PICKUP" if step["leg"] == "PICKUP" else "STAND",
                         step["step"], step["turn_deg"], step["dist_mm"]) for step in steps]
    fields = ("task_id", "uld_uid", *ROUTE_COLUMNS)
    return [
        csv_message(f"trolvyn/{task['tug_id']}/task", fields, (task["task_id"], task["uld_uid"], *values))
        for values in route_values
    ]


def build_command_message(task, command):
    require(command in COMMANDS, "command", f"unknown command {command!r}")
    return csv_message(f"trolvyn/{task['tug_id']}/command",
                       ("task_id", "command"), (task["task_id"], command))


def dispatch_task(store: Store, task_id: str, routes_csv: str):
    """Build the local outbox in send order and record each staged message."""
    task = store.get("Tasks", (task_id,))
    require(task is not None, "dispatch", f"unknown task {task_id!r}")
    messages = [*build_task_messages(task, routes_csv), build_command_message(task, "START")]
    trace_id, ts = str(uuid4()), now()
    for message in messages:
        fields = next(csv.reader(StringIO(message["payload"])))
        trace_hop(store, trace_id, task_id, "Planner", "Local outbox", "MQTT",
                  fields, message["payload"], ts)
    return messages


def parse_tug_row(payload: str):
    rows = list(csv.reader(StringIO(payload, newline=""), strict=True))
    headers = (TUG_COLUMNS, [*TUG_COLUMNS, BATTERY_COLUMN], [*TUG_COLUMNS, BATTERY_COLUMN, "demo_handoff"])
    require(len(rows) == 2 and rows[0] in headers, "telemetry", "expected header and one row")
    require(len(rows[1]) == len(rows[0]), "telemetry", "wrong number of columns")
    row = dict(zip(rows[0], rows[1]))
    case = row["case_id"]
    require(case in DEMO_TASKS and row["task_id"] == DEMO_TASKS[case][0],
            "telemetry", "incorrect case/task assignment")
    require(row["tug_id"] in TUG_IDS, "telemetry", "unknown tug")
    require(row["state"] in STATES, "telemetry", "unknown state")
    if "demo_handoff" in row:
        require(row["task_id"] == "TASK006" and row["state"] == "DONE" and row["demo_handoff"] == "true",
                "telemetry", "invalid simulated handoff marker")
        row["demo_handoff"] = True
    require(row["alert_code"] in ALERTS, "telemetry", "unknown alert code")
    level = battery_level(row, "telemetry")
    if level is None:
        row.pop(BATTERY_COLUMN, None)
    else:
        row[BATTERY_COLUMN] = level
    timestamp(row["ts"], "telemetry", "ts")
    for name in ("enc_l", "enc_r", "dist_mm", "obstacle_mm"):
        value = row[name]
        if name == "obstacle_mm" and value == "":
            row[name] = None
            continue
        require(re.fullmatch(r"[0-9]+", value), "telemetry", f"{name} must be a nonnegative integer")
        row[name] = int(value)
    require(not row["rfid_uid"] or re.fullmatch(r"[0-9A-Fa-f]+", row["rfid_uid"]),
            "telemetry", "rfid_uid must be hexadecimal")
    require(row["uld_match"] in BOOLEANS | {""}, "telemetry", "invalid uld_match")
    row["uld_match"] = {"": None, "true": True, "false": False}[row["uld_match"]]
    return row


def detect_alerts(task, row, history):
    codes = set()
    if row["alert_code"]:
        codes.add(row["alert_code"])
    uid = row["rfid_uid"]
    if uid:
        matches = uid.upper() == task["uld_uid"].upper()
        if not matches:
            codes.add("ULD_MISMATCH")
        if row["uld_match"] is not matches:
            codes.add("RFID_FLAG_DISAGREEMENT")
    elif row["uld_match"] is True:
        codes.add("RFID_FLAG_DISAGREEMENT")

    if row["state"] == "SCANNING" and not uid:
        previous_scans = [sample for sample in history if sample["state"] == "SCANNING"]
        if previous_scans and not previous_scans[-1]["rfid_uid"]:
            if previous_scans[-1]["dist_mm"] != row["dist_mm"]:
                codes.add("ULD_MISSING")
    previous = history[-1] if history else None
    if row["state"] == "FAULT" and previous:
        if row["enc_l"] == previous["enc_l"] and row["enc_r"] > previous["enc_r"]:
            codes.add("ENCODER_L_FAULT")
    if row["obstacle_mm"] is not None and row["obstacle_mm"] < 150:
        codes.add("OBSTACLE")
    return sorted(codes)


def apply_telemetry(store: Store, payload: str, *, protocol="MQTT CSV", via_iot=False):
    return apply_tug_row(store, parse_tug_row(payload), payload, protocol=protocol, via_iot=via_iot)


def apply_tug_row(store: Store, row, payload: str, *, protocol, via_iot, received_at=None):
    task_id, ts = row["task_id"], row["ts"]
    instant = timestamp(ts, "telemetry", "ts")
    task = store.get("Tasks", (task_id,))
    require(task is not None, "telemetry", f"unknown task {task_id!r}")
    former_fault = row["state"] == "FAULT" and row["tug_id"] in task.get("failed_tugs", [])
    require(task["tug_id"] == row["tug_id"] or former_fault,
            "telemetry", "task assigned to a different tug")
    require(row["state"] != "TO_BHS" or task.get("operation") == "ARRIVAL",
            "telemetry", "TO_BHS requires an arrival task")
    key = (task_id, instant)
    record = {**row, **SIMULATION}
    existing = store.get("Telemetry", key)
    if existing is not None:
        require(existing == record, "telemetry", "conflicting sample at the same timestamp")
        return []

    history = sorted(
        (sample for sample in store.records("Telemetry")
         if sample["task_id"] == task_id and sample["tug_id"] == row["tug_id"]),
        key=lambda sample: timestamp(sample["ts"], "telemetry", "ts"),
    )
    late = bool(history and instant < timestamp(history[-1]["ts"], "telemetry", "ts"))
    require(via_iot or not late, "telemetry", "sample is older than the current task position")
    preceding = [sample for sample in history if timestamp(sample["ts"], "telemetry", "ts") < instant] if late else history
    missing_uld_park = row["case_id"] == "ULD_MISSING" and row["state"] == "PARKED"
    if missing_uld_park:
        require(preceding and (preceding[-1]["state"] in {"RETURNING", "PARKED"}
                or preceding[-1]["state"] == "SCANNING" and preceding[-1]["alert_code"] == "ULD_MISSING"),
                "telemetry", "parking after a missing ULD requires a missing-ULD scan or return sample")
    alerts = detect_alerts(task, row, preceding)
    trace_id = str(uuid4())
    entries = []
    fields = list(row)
    source = "Virtual ESP32 replay"
    if via_iot:
        entries.append(trace_hop(store, trace_id, task_id, source, "AWS IoT Core",
                                 "MQTT CSV", fields, payload, ts))
        source = "AWS IoT Core"
    entries.append(trace_hop(store, trace_id, task_id, source, "Telemetry processor",
                             protocol, fields, payload, ts))
    store.put("Telemetry", key, record)
    entries.append(trace_hop(store, trace_id, task_id, "Telemetry processor", "Telemetry",
                             "Storage", fields, record, ts, received_at=received_at or now()))
    for code in alerts:
        alert = {**record, "detected_alert_code": code}
        store.put("Alerts", (*key, code), alert)
        entries.append(trace_hop(store, trace_id, task_id, "Telemetry processor", "Alerts",
                                 "Storage", alert, alert, ts))

    status = row["state"]
    delivered_return = status in {"RETURNING", "PARKED"} and any(
        sample["state"] == "DONE" for sample in preceding
    )
    position = store.get("Positions", (task_id,))
    if not late and not former_fault and status == "FAULT" and task.get("fault_retry") and task["status"] != "DONE":
        queued = {**task, "tug_id": None, "status": "QUEUED",
                  "failed_tugs": [*task.get("failed_tugs", []), row["tug_id"]]}
        store.put("Tasks", (task_id,), queued)
        entries.append(trace_hop(store, trace_id, task_id, "Telemetry processor", "Tasks",
                                 "Storage", ("task_id", "tug_id", "status", "failed_tugs"),
                                 {"task_id": task_id, "tug_id": None, "status": "QUEUED",
                                  "failed_tugs": queued["failed_tugs"]}, ts))
    elif not late and not former_fault and status not in CHARGE_STATES:
        task_status = "DONE" if delivered_return or (status == "FAULT" and task["status"] == "DONE") else status
        if status == "SCANNING" and "ULD_MISSING" in alerts:
            task_status = "RETURNING"
        store.put("Tasks", (task_id,), {**task, "status": task_status})
        entries.append(trace_hop(store, trace_id, task_id, "Telemetry processor", "Tasks",
                                 "Storage", ("task_id", "status"),
                                 {"task_id": task_id, "status": task_status}, ts))
        if status != "FAULT":
            position = {"leg": LEGS[status], "dist_mm": row["dist_mm"], **SIMULATION}
            store.put("Positions", (task_id,), position)
    elif not late and not former_fault and status in CHARGE_STATES:
        position = {"leg": "CHARGE" if status in {"TO_CHARGE", "CHARGING"} else "PARK",
                    "dist_mm": row["dist_mm"], "battery_pct": row[BATTERY_COLUMN], **SIMULATION}
        store.put("Positions", (task_id,), position)
    entries.append(trace_hop(store, trace_id, task_id, "Telemetry processor",
                             "Dashboard feed" if via_iot else "Local replay",
                             "In-process", ("telemetry", "position"),
                             {"telemetry": record, "position": position}, ts))
    return entries
