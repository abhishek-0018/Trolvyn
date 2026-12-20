"""Handle AWS IoT rule envelopes for T01 telemetry and acknowledgments."""

import base64
import csv
import json
from io import StringIO
from uuid import uuid4

from backend.dynamo import DynamoStore
from backend.replay import apply_tug_row, now, parse_tug_row, trace_hop
from scripts.validate_csv import TUG_IDS, require


ACK_FIELDS = ["task_id", "tug_id", "ack"]


def ingest_iot(event, store, trace_id=None, *, received_at=None):
    tug_id, channel = event.get("tug_id"), event.get("channel")
    require(tug_id in TUG_IDS and channel in ("data", "ack"), "IoT", "unexpected topic")
    encoded = event.get("data")
    require(isinstance(encoded, str) and len(encoded) <= 10924, "IoT", "invalid envelope size")
    payload = base64.b64decode(encoded, validate=True).decode("utf-8-sig")
    if channel == "data":
        row = parse_tug_row(payload)
        require(row["tug_id"] == tug_id, "IoT", "topic tug differs from telemetry tug")
        entries = apply_tug_row(store, row, payload, protocol="IoT rule", via_iot=True,
                                received_at=received_at or now())
        return {"trace_id": entries[0]["trace_id"] if entries else None,
                "tug_id": tug_id, "case_id": row["case_id"],
                "task_id": row["task_id"], "sample_timestamp": row["ts"], "state": row["state"],
                "alert_code": row["alert_code"] or None, "duplicate": not entries}

    rows = list(csv.reader(StringIO(payload, newline=""), strict=True))
    require(len(rows) == 2 and rows[0] == ACK_FIELDS and len(rows[1]) == 3,
            "IoT ACK", "expected header and one ACK row")
    task_id, row_tug_id, ack = rows[1]
    task = store.get("Tasks", (task_id,))
    require(task and task["tug_id"] == tug_id == row_tug_id and bool(ack),
            "IoT ACK", "unknown task, tug, or ACK")
    trace_id = trace_id or str(uuid4())
    received = now()
    trace_hop(store, trace_id, task_id, "Virtual ESP32 replay", "AWS IoT Core",
              "MQTT CSV", ACK_FIELDS, payload, received)
    trace_hop(store, trace_id, task_id, "AWS IoT Core", "Acknowledgment processor",
              "IoT rule", ACK_FIELDS, payload, received)
    return {"trace_id": trace_id, "task_id": task_id, "ack": ack}


def handler(event, context):
    if isinstance(event, dict) and event.get("source_device") == "esp8266-lab01":
        from backend.physical_demo import handler as physical_handler

        return physical_handler(event, context)
    trace_id = context.aws_request_id
    received_at = now()
    detail = {"mode": "SIMULATED", "received_at": received_at, "request_id": trace_id}
    if isinstance(event, dict) and event.get("tug_id") in TUG_IDS and event.get("channel") in ("data", "ack"):
        detail["topic"] = f"trolvyn/{event['tug_id']}/{event['channel']}"
    try:
        result = DynamoStore.from_environment().apply(
            lambda tx: ingest_iot(event, tx, trace_id, received_at=received_at))
    except Exception as error:
        print(json.dumps({**detail, "trace_id": trace_id, "event": "iot_ingest_failed",
                          "error_type": type(error).__name__}))
        raise
    print(json.dumps({**detail, "event": "iot_ingest", **result}))
    return result
