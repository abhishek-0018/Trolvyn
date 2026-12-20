"""State transitions shared by the local and cloud physical demos."""

import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4


PREFIX = "lab/esp8266-lab01"
DEVICE = "esp8266-lab01"
PHASES = {
    "TASK_ACCEPTED": "Tug acknowledged",
    "TO_PICKUP": "Going to collection area",
    "AT_COLLECTION": "Loading (simulated)",
    "TO_STAND": "Going to aircraft stand",
    "AT_STAND": "Unloading (simulated)",
    "OBSTACLE_STOP": "Stopped — object detected",
    "SENSOR_STOP": "Stopped — sensor unavailable",
    "LINK_STOP": "Stopped — connection lost",
    "OPERATOR_STOP": "Stopped — operator stop",
    "ENCODER_FAULT": "Stopped — encoder fault",
    "CANCELED": "Canceled — tug confirmed",
    "READY": "Ready at starting line",
}
PROGRESS = {"TASK_ACCEPTED": {""}, "TO_PICKUP": {"TASK_ACCEPTED"},
            "AT_COLLECTION": {"TO_PICKUP"}, "TO_STAND": {"AT_COLLECTION"},
            "AT_STAND": {"TO_STAND"}}
PAUSES = {"OBSTACLE_STOP", "SENSOR_STOP", "LINK_STOP", "OPERATOR_STOP"}
TERMINAL = {"CANCELED", "ENCODER_FAULT", "COMPLETE", "READY"}
ALERTS = {"OBSTACLE_STOP": "OBSTACLE", "ENCODER_FAULT": "ENCODER_L_FAULT",
          "SENSOR_STOP": "SENSOR_STOP", "LINK_STOP": "LINK_STOP"}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class HardwareRun:
    def __init__(self, publish):
        self.publish = publish
        self.lock = threading.RLock()
        self.online = False
        self.task = None
        self.timed_unload = None
        self.progress = ""
        self.seen = set()
        self.deferred = {}
        self.events = []
        self.history = []

    def record(self, label):
        self.events.append(label)
        del self.events[:-80]
        self.task["status"] = label
        self.task["updated_at"] = timestamp()

    def snapshot(self):
        with self.lock:
            if self.timed_unload is not None and time.time() >= self.timed_unload:
                self.timed_unload = None
                self.task["event"] = "COMPLETE"
                self.record("Unloading complete (simulated) — task complete")
            task = {**self.task, "progress": self.progress, "timeline": self.events} if self.task else None
            return deepcopy({"online": self.online, "task": task, "events": self.events, "history": self.history})

    def start(self, flight):
        with self.lock:
            if not self.online:
                raise ValueError("MQTT is offline.")
            if self.task and self.task["event"] != "READY":
                raise ValueError("Finish or cancel the task, then reset at the starting line.")
            task_id = "LAB-" + uuid4().hex[:10]
            cmd = {"command": "START_TASK", "command_id": task_id, "task_id": task_id,
                   "collection": flight["collection"], "stand": flight["stand"],
                   "uld_id": flight["uld_id"], "pickup_mm": 1000, "pause_ms": 10000,
                   "delivery_mm": 1000}
            self.task = {"id": task_id, "flight": flight["flight_id"], "uld": flight["uld_id"],
                         "collection": flight["collection"], "stand": flight["stand"],
                         "event": "", "cancel_pending": False}
            self.progress = ""
            self.seen.clear()
            self.deferred.clear()
            self.events.clear()
            self.record("Task assigned — waiting for tug acknowledgment")
            if not self.publish(cmd):
                self.record("Send failed — tug acknowledgment unavailable")
                self.task["cancel_pending"] = True

    def action(self, command):
        with self.lock:
            self.snapshot()
            if not self.task:
                raise ValueError("No task has been assigned.")
            state = self.task["event"]
            if command == "CANCEL":
                if state in {"READY", "CANCELED", "COMPLETE"}:
                    raise ValueError("This task has already ended.")
                self.task["cancel_pending"] = True
                self.timed_unload = None
                self.record("Cancel requested — awaiting tug confirmation")
            elif command == "RESUME":
                if state not in PAUSES or self.task["cancel_pending"]:
                    raise ValueError("This task cannot be resumed.")
            elif command == "RESET":
                if state not in {"CANCELED", "ENCODER_FAULT", "COMPLETE"}:
                    raise ValueError("Task must end before resetting.")
            else:
                raise ValueError("Unknown action.")
            if not self.online or not self.publish({"command": command, "task_id": self.task["id"]}):
                raise ValueError("MQTT send failed. For an immediate stop, use the physical motor cutoff.")

    def receive(self, data):
        with self.lock:
            if not self.task or data.get("device_id") != DEVICE or data.get("task_id") != self.task["id"]:
                return
            name = data.get("event")
            seq = data.get("seq")
            if not isinstance(seq, int) or not isinstance(name, str):
                return
            key = (seq, name)
            if key in self.seen:
                return
            state = self.task["event"]
            if name in PROGRESS and not self.task["cancel_pending"] and state not in TERMINAL:
                if self.progress not in PROGRESS[name] or state in PAUSES:
                    if list(PROGRESS).index(name) > (list(PROGRESS).index(self.progress) if self.progress else -1):
                        self.deferred[name] = data
                    return
            self.seen.add(key)
            if name == "READY_TO_START" and state == "PREPARING" and not self.task["cancel_pending"]:
                self.task.update(event=name, ready_until=time.time() + 12)
                self.record("Tug ready — waiting for assignment")
                return
            if name == "CANCELED" and self.task["cancel_pending"]:
                self.task["cancel_pending"] = False
            elif name == "CANCEL_REJECTED" and self.task["cancel_pending"]:
                self.record("Cancel not confirmed — use the physical motor cutoff")
                return
            elif self.task["cancel_pending"]:
                return
            elif name == "READY" and state in TERMINAL:
                self.task["outcome"] = state
                self.task["outcome_at"] = self.task.get("updated_at")
            elif state in TERMINAL:
                return
            elif name in PROGRESS:
                if self.progress not in PROGRESS[name] or state in PAUSES:
                    return
                self.progress = name
                if name == "TO_STAND":
                    self.events.append("Loading complete (simulated)")
                if name == "AT_STAND":
                    self.timed_unload = time.time() + 3
            elif name == "RESUMED":
                if state not in PAUSES:
                    return
                self.task["event"] = self.progress
                for alert in self.task.get("alerts", []):
                    if alert["code"] != "ENCODER_L_FAULT" and not alert.get("resolved_at"):
                        alert["resolved_at"] = timestamp()
                self.record("Resumed — " + PHASES.get(self.progress, "task underway"))
                self.advance_deferred()
                return
            elif name in PAUSES or name == "ENCODER_FAULT":
                self.timed_unload = None
            elif name.startswith("REJECTED_") and not self.progress:
                self.record("Start refused by tug — " + name.removeprefix("REJECTED_").lower())
                return
            else:
                return
            self.task["event"] = name
            distance = data.get("front_mm")
            if name in ALERTS:
                alerts = self.task.setdefault("alerts", [])
                alerts.append({"seq": seq, "code": ALERTS[name], "at": timestamp(),
                               "distance_mm": distance if isinstance(distance, int) else None})
                del alerts[:-30]
            suffix = f" ({distance} mm)" if name == "OBSTACLE_STOP" and isinstance(distance, int) else ""
            self.record(PHASES[name] + suffix)
            self.advance_deferred()

    def advance_deferred(self):
        for name, prerequisites in PROGRESS.items():
            if self.progress in prerequisites and name in self.deferred:
                self.receive(self.deferred.pop(name))
                break



class CloudPhysicalDemo:
    """One physical run, isolated from the simulation tables."""

    def __init__(self, client, table, publish=None):
        self.client = client
        self.table = table
        self.publish = publish

    def update(self, operation, *, read_only=False):
        import json
        from botocore.exceptions import ClientError

        key = {"id": {"S": DEVICE}}
        for _ in range(8):
            item = self.client.get_item(TableName=self.table, Key=key, ConsistentRead=True).get("Item")
            version = int(item["revision"]["N"]) if item else 0
            saved = json.loads(item["body"]["S"]) if item else {}
            commands = []
            def queue(command):
                commands.append(command)
                return True

            run = HardwareRun(queue)
            for field in ("task", "timed_unload", "progress", "events", "deferred", "history"):
                if field in saved:
                    setattr(run, field, saved[field])
            run.seen = {tuple(entry) for entry in saved.get("seen", [])}
            run.online = True
            result = operation(run)
            if read_only:
                return result
            state = {name: getattr(run, name) for name in ("task", "timed_unload", "progress", "events", "deferred", "history")}
            state["seen"] = sorted(run.seen)
            if state == saved and not commands:
                return result
            write = {
                "TableName": self.table,
                "Item": {**key, "revision": {"N": str(version + 1)}, "body": {"S": json.dumps(state)}},
                "ConditionExpression": "revision = :r" if item else "attribute_not_exists(id)",
            }
            if item:
                write["ExpressionAttributeValues"] = {":r": {"N": str(version)}}
            try:
                self.client.put_item(**write)
            except ClientError as error:
                if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    continue
                raise
            for command in commands:
                self.publish(command)
            return result
        raise ValueError("The task changed while processing the request. Try again.")

    def prepare(self, flight):
        def apply(run):
            if run.task and (run.task["cancel_pending"] or
                             run.task["event"] not in {"READY", "PREPARING", "READY_TO_START"}):
                raise ValueError("Finish the current task and reset the tug at the starting line first.")
            task_id = "LAB-" + uuid4().hex[:10]
            if run.task and run.task["event"] == "READY":
                run.history = [{**run.task, "progress": run.progress, "timeline": run.events}, *run.history[:7]]
            run.task = {"id": task_id, "flight": flight["flight_id"], "uld": flight["uld_id"],
                        "collection": flight["collection"], "stand": flight["stand"],
                        "etd": flight.get("etd"),
                        "event": "PREPARING", "cancel_pending": False}
            run.progress = ""
            run.seen.clear()
            run.deferred.clear()
            run.events.clear()
            run.record("Checking tug readiness")
            run.publish({"command": "PROBE", "task_id": task_id, "expires_at": int(time.time()) + 15})
            return task_id
        return self.update(apply)

    def launch(self, task_id):
        def apply(run):
            if not run.task or run.task["id"] != task_id or run.task["cancel_pending"]:
                raise ValueError("This task is no longer awaiting launch.")
            if run.task["event"] != "READY_TO_START" or run.task["ready_until"] < time.time():
                raise ValueError("Wait for a fresh readiness response from the tug.")
            run.task["event"] = ""
            run.record("Task assigned — waiting for tug acknowledgment")
            run.publish({"command": "START_TASK", "task_id": task_id, "command_id": task_id,
                         "collection": run.task["collection"], "stand": run.task["stand"],
                         "uld_id": run.task["uld"], "pickup_mm": 1000, "pause_ms": 10000,
                         "delivery_mm": 1000, "expires_at": int(time.time()) + 8})
        return self.update(apply)

    def control(self, action, task_id):
        def apply(run):
            if not run.task or task_id != run.task["id"]:
                raise ValueError("This task is no longer active. Refresh the dashboard.")
            run.action(action.upper())
        return self.update(apply)

    def acknowledge(self, task_id, seq, actor):
        def apply(run):
            for task in [run.task, *run.history]:
                if not task or task["id"] != task_id:
                    continue
                for alert in task.get("alerts", []):
                    if alert["seq"] == seq and not alert.get("resolved_at"):
                        alert.setdefault("acknowledged_at", timestamp())
                        alert.setdefault("acknowledged_by", actor["name"])
                        return {key: alert[key] for key in ("acknowledged_at", "acknowledged_by")}
            raise ValueError("This alert is no longer active.")
        return self.update(apply)


def handler(event, context):
    import json
    import os
    import boto3

    if event.get("source_device") != DEVICE:
        return
    run = CloudPhysicalDemo(boto3.client("dynamodb"), os.environ["TROLVYN_PHYSICAL_TABLE"])
    run.update(lambda state: state.receive(event))
    print(json.dumps({"trace_id": context.aws_request_id, "event": "physical_event_received",
                      "task_id": event.get("task_id")}), flush=True)
