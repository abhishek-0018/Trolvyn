"""State transitions shared by the local and cloud physical demos."""

import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4


PREFIX = "lab/esp8266-lab01"
DEVICE = "esp8266-lab01"
HOSTED_ROUTE = {"pickup_mm": 2000, "pause_ms": 10000, "delivery_mm": 2000}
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
TERMINAL = {"CANCELED", "ENCODER_FAULT", "START_REJECTED", "COMPLETE", "READY"}
ACK_TIMEOUT = "TUG_ACK_TIMEOUT"
READY_TIMEOUT = "TUG_READY_TIMEOUT"
ALERTS = {"OBSTACLE_STOP": "OBSTACLE", "ENCODER_FAULT": "ENCODER_FAULT",
          "SENSOR_STOP": "SENSOR_STOP", "LINK_STOP": "LINK_STOP"}


ENCODER_DETAILS = {
    "left": "Left encoder stopped counting",
    "right": "Right encoder stopped counting",
    "both": "Both encoders stopped counting",
}
REFUSAL_DETAILS = {
    "sensor_unavailable": "Front distance sensor unavailable",
    "obstacle": "Obstacle detected in front of the tug",
}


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
        self.resetting = False

    def record(self, label):
        self.events.append(label)
        del self.events[:-80]
        self.task["status"] = label
        self.task["updated_at"] = timestamp()

    def snapshot(self):
        with self.lock:
            self.check_ack_timeout()
            self.check_readiness_timeout()
            if self.timed_unload is not None and time.time() >= self.timed_unload:
                self.timed_unload = None
                self.task["event"] = "READY" if self.task.get("home_confirmed") else "COMPLETE"
                self.record("Unloading complete (simulated) — task complete")
                self.task.update(outcome="COMPLETE", outcome_at=self.task["updated_at"])
            task = {**self.task, "progress": self.progress, "timeline": self.events} if self.task else None
            return deepcopy({"online": self.online, "task": task, "events": self.events, "history": self.history})

    def check_ack_timeout(self):
        task = self.task
        if not task or task["event"] != "" or self.progress or task["cancel_pending"]:
            return
        deadline = task.get("ack_deadline")
        if deadline is None and task.get("updated_at"):
            deadline = datetime.fromisoformat(task["updated_at"]).timestamp() + 10
        if deadline is None or time.time() < deadline:
            return
        alerts = task.setdefault("alerts", [])
        if not any(alert["code"] == ACK_TIMEOUT for alert in alerts):
            alerts.append({"seq": -1, "code": ACK_TIMEOUT,
                           "at": datetime.fromtimestamp(deadline, timezone.utc).isoformat()})
            self.record("T04 did not acknowledge within 10 seconds")

    def check_readiness_timeout(self):
        task = self.task
        if not task or task["event"] != "PREPARING" or task["cancel_pending"]:
            return
        deadline = task.get("probe_deadline")
        if deadline is None and task.get("updated_at"):
            deadline = datetime.fromisoformat(task["updated_at"]).timestamp() + 12
        if deadline is None or time.time() < deadline or task.get("probe_rejected"):
            return
        alerts = task.setdefault("alerts", [])
        if any(alert["code"] == READY_TIMEOUT for alert in alerts):
            return
        alerts.append({"seq": -2, "code": READY_TIMEOUT,
                       "at": datetime.fromtimestamp(deadline, timezone.utc).isoformat()})
        self.record("T04 did not confirm readiness within 12 seconds")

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
            self.task["ack_deadline"] = time.time() + 10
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
                if state in {"READY", "CANCELED", "START_REJECTED"} or (state == "COMPLETE" and not self.task.get("returning")):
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
            self.check_ack_timeout()
            self.check_readiness_timeout()
            state = self.task["event"]
            if name in PROGRESS and not self.task["cancel_pending"] and state not in TERMINAL:
                if self.progress not in PROGRESS[name] or state in PAUSES:
                    if list(PROGRESS).index(name) > (list(PROGRESS).index(self.progress) if self.progress else -1):
                        self.deferred[name] = data
                    return
            if (name == "READY" and self.task.get("fixed_route") and not self.task["cancel_pending"]
                    and state not in TERMINAL and self.progress != "AT_STAND"):
                self.deferred[name] = data
                return
            self.seen.add(key)
            if name == "READY_TO_START" and state == "PREPARING" and not self.task["cancel_pending"]:
                self.task.update(event=name, ready_until=time.time() + 12)
                for task in [self.task, *self.history]:
                    for alert in task.get("alerts", []):
                        if alert["code"] in {READY_TIMEOUT, "TUG_NOT_READY", "TUG_BUSY"}:
                            alert.setdefault("resolved_at", timestamp())
                self.record("Tug ready — waiting for assignment")
                return
            if name == "CANCELED" and self.task["cancel_pending"]:
                self.task["cancel_pending"] = False
                self.task["returning"] = False
            elif name == "CANCEL_REJECTED" and self.task["cancel_pending"]:
                self.record("Cancel not confirmed — use the physical motor cutoff")
                return
            elif self.task["cancel_pending"]:
                return
            elif name == "READY" and state == "AT_STAND":
                self.task["returning"] = False
                self.task["home_confirmed"] = True
                return
            elif name == "READY" and state in TERMINAL:
                self.task.setdefault("outcome", state)
                self.task.setdefault("outcome_at", self.task.get("updated_at"))
                self.task["returning"] = False
            elif state == "COMPLETE" and self.task.get("returning") and name in PAUSES | {"ENCODER_FAULT"}:
                pass
            elif state in TERMINAL:
                return
            elif name in PROGRESS:
                if self.progress not in PROGRESS[name] or state in PAUSES:
                    return
                self.progress = name
                if name == "TO_STAND":
                    self.events.append("Loading complete (simulated)")
                if name == "AT_STAND":
                    self.task["delivered_at"] = timestamp()
                    if self.task.get("fixed_route"):
                        self.task.update(event="COMPLETE", outcome="COMPLETE", outcome_at=self.task["delivered_at"])
                        self.record("Delivered")
                        self.advance_deferred()
                        return
                    self.timed_unload = time.time() + 3
            elif name == "RESUMED":
                if state not in PAUSES:
                    return
                self.task["event"] = self.task.get("outcome") or self.progress
                if self.progress == "AT_STAND" and not self.task.get("outcome"):
                    self.timed_unload = time.time() + 3
                for alert in self.task.get("alerts", []):
                    if alert["code"] not in {"ENCODER_L_FAULT", "ENCODER_FAULT"} and not alert.get("resolved_at"):
                        alert["resolved_at"] = timestamp()
                self.record("Unloading complete (simulated) — task complete" if self.task.get("outcome") == "COMPLETE"
                            else "Resumed — " + PHASES.get(self.progress, "task underway"))
                self.advance_deferred()
                return
            elif name in PAUSES or name == "ENCODER_FAULT":
                if self.progress == "AT_STAND":
                    self.task.update(outcome="COMPLETE", outcome_at=self.task["updated_at"])
                self.timed_unload = None
                if name == "ENCODER_FAULT":
                    self.task["returning"] = False
            elif name.startswith("REJECTED_") and not self.progress:
                if state == "PREPARING":
                    self.task["probe_rejected"] = True
                elif state == "":
                    self.task["event"] = "START_REJECTED"
                code = "TUG_BUSY" if name == "REJECTED_BUSY" else "TUG_NOT_READY"
                reason = data.get("reason")
                detail = REFUSAL_DETAILS.get(reason) if isinstance(reason, str) else None
                detail = detail or ("Tug is busy" if code == "TUG_BUSY" else "Tug did not accept the request")
                self.task.setdefault("alerts", []).append(
                    {"seq": seq, "code": code, "at": timestamp(), "detail": detail})
                self.record("Start refused by tug — " + detail)
                return
            else:
                return
            self.task["event"] = name
            if name in {"TASK_ACCEPTED", "CANCELED"}:
                for alert in self.task.get("alerts", []):
                    if alert["code"] in {ACK_TIMEOUT, "TUG_NOT_READY", "TUG_BUSY"}:
                        alert.setdefault("resolved_at", timestamp())
            distance = data.get("front_mm")
            detail = PHASES[name]
            side = data.get("encoder_side")
            if name == "ENCODER_FAULT":
                detail = ENCODER_DETAILS.get(side, "Encoder stopped counting · side unknown") if isinstance(side, str) else "Encoder stopped counting · side unknown"
            if name == "OBSTACLE_STOP" and isinstance(distance, int) and distance >= 0:
                detail += f" · {distance} mm ahead"
            if name in ALERTS:
                alerts = self.task.setdefault("alerts", [])
                alert = {"seq": seq, "code": ALERTS[name], "at": timestamp(), "detail": detail}
                if isinstance(distance, int) and distance >= 0:
                    alert["distance_mm"] = distance
                if name == "ENCODER_FAULT" and isinstance(side, str) and side in ENCODER_DETAILS:
                    alert["encoder_side"] = side
                alerts.append(alert)
                del alerts[:-30]
            self.record(detail)
            self.advance_deferred()

    def advance_deferred(self):
        if self.progress == "AT_STAND" and "READY" in self.deferred:
            self.receive(self.deferred.pop("READY"))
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
            fields = ("task", "timed_unload", "progress", "events", "deferred", "history", "resetting")
            for field in fields:
                if field in saved:
                    setattr(run, field, deepcopy(saved[field]))
            run.seen = {tuple(entry) for entry in saved.get("seen", [])}
            run.online = True
            result = operation(run)
            if read_only:
                return result
            state = {name: getattr(run, name) for name in fields}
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
            if run.resetting:
                raise ValueError("Demo reset is in progress.")
            run.check_readiness_timeout()
            if run.task and (run.task["cancel_pending"] or run.task.get("returning") or
                             run.task["event"] not in {"READY", "PREPARING", "READY_TO_START", "CANCELED", "ENCODER_FAULT", "START_REJECTED", "COMPLETE"}):
                raise ValueError("Finish the current task and reset the tug at the starting line first.")
            task_id = "LAB-" + uuid4().hex[:10]
            if run.task and (run.task["event"] in TERMINAL or run.task.get("alerts")):
                previous = {**run.task, "progress": run.progress, "timeline": run.events}
                if previous["event"] not in TERMINAL:
                    previous.update(event="CANCELED", status="Readiness check ended before assignment")
                run.history = [previous, *run.history[:7]]
            run.task = {"id": task_id, "flight": flight["flight_id"], "uld": flight["uld_id"],
                        "collection": flight["collection"], "stand": flight["stand"],
                        "etd": flight.get("etd"), "fixed_route": True, "route": HOSTED_ROUTE.copy(),
                        "event": "PREPARING", "cancel_pending": False, "probe_deadline": time.time() + 12}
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
            run.task["ack_deadline"] = time.time() + 10
            run.publish({"command": "START_TASK", "task_id": task_id, "command_id": task_id,
                         "collection": run.task["collection"], "stand": run.task["stand"],
                         "uld_id": run.task["uld"], **run.task.get("route", HOSTED_ROUTE),
                         "expires_at": int(time.time()) + 8})
        return self.update(apply)

    def begin_reset(self):
        def apply(run):
            if run.task and ((run.task["cancel_pending"] and run.task["event"] not in {"PREPARING", "READY_TO_START"})
                             or run.task.get("returning") or
                             run.task["event"] not in TERMINAL | {"PREPARING", "READY_TO_START"}):
                raise ValueError("Stop T04 or wait for it to finish before resetting demo data.")
            run.resetting = True
            run.task = None
            run.progress = ""
            run.timed_unload = None
            run.history.clear()
            run.events.clear()
            run.seen.clear()
            run.deferred.clear()
        return self.update(apply)

    def finish_reset(self):
        return self.update(lambda run: setattr(run, "resetting", False))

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
