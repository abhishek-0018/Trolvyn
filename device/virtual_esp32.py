"""Replay simulated ESP32 telemetry through AWS IoT Core using mutual TLS."""

import argparse
import csv
import json
import os
from io import StringIO
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from time import monotonic

from backend.replay import ROUTE_COLUMNS
from scripts.replay_demo import ROOT, row_message
from scripts.validate_csv import TUG_COLUMNS, read_rows


BASE = "trolvyn/T01"
TASK_FIELDS = ("task_id", "uld_uid", *ROUTE_COLUMNS)
COMMAND_FIELDS = ("task_id", "command")
ACK_FIELDS = ("task_id", "tug_id", "ack")


def cert_directory():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Trolvyn" / "T01"


def read_message(payload, fields):
    records = list(csv.reader(StringIO(payload, newline=""), strict=True))
    if len(records) != 2 or records[0] != list(fields) or len(records[1]) != len(fields):
        raise ValueError("Unexpected control message format")
    return dict(zip(fields, records[1]))


class DeviceReplay:
    def __init__(self, publish, rows=None):
        self.publish = publish
        rows = rows if rows is not None else read_rows(ROOT / "data/tug.csv", TUG_COLUMNS)
        self.samples = {}
        for _, row in rows:
            self.samples.setdefault(row["task_id"], []).append(row)
        self.routes = {}
        self.completed = set()
        self.active = None
        self.index = 0
        self.paused = False

    def receive(self, channel, payload):
        if channel == "task":
            step = read_message(payload, TASK_FIELDS)
            if step["task_id"] not in self.samples or not step["uld_uid"]:
                raise ValueError("Unknown task or missing tag")
            self.routes.setdefault(step["task_id"], {})[step["leg"], step["step"]] = step
            return
        command = read_message(payload, COMMAND_FIELDS)
        task, action = command["task_id"], command["command"]
        if action == "START":
            if self.active == task:
                self.ack(task, "STARTED")
                return
            if self.active or task in self.completed:
                return
            steps = self.routes.get(task, {})
            if not {("PICKUP", "1"), ("STAND", "1"), ("STAND", "2")} <= steps.keys():
                self.ack(task, "ROUTE_REQUIRED")
                return
            self.active, self.index, self.paused = task, 0, False
            self.ack(task, "STARTED")
        elif task == self.active:
            if action == "STOP":
                self.paused = True
                self.ack(task, "STOPPED")
            if action == "RESUME":
                self.paused = False
                self.ack(task, "RESUMED")
            if action == "CANCEL":
                self.ack(task, "CANCELLED")
                self.active = None

    def ack(self, task, code):
        payload = row_message(ACK_FIELDS, {"task_id": task, "tug_id": "T01", "ack": code})
        self.publish("ack", payload, 1)

    def emit_next(self):
        if self.active is None or self.paused:
            return None
        batch = self.samples[self.active]
        row = batch[self.index]
        self.publish("data", row_message(list(row), row), 1 if row["alert_code"] else 0)
        self.index += 1
        if self.index == len(batch):
            self.completed.add(self.active)
            self.active = None
        return row


class VirtualESP32:
    def __init__(self, endpoint, certificates):
        from paho.mqtt import client as mqtt

        self.mqtt = mqtt
        self.endpoint = endpoint
        self.inbox = Queue()
        self.ready = Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="T01", protocol=mqtt.MQTTv311)
        self.client.tls_set(ca_certs=str(certificates / "AmazonRootCA1.pem"),
                            certfile=str(certificates / "T01.cert.pem"),
                            keyfile=str(certificates / "T01.key.pem"))
        self.client.on_connect = self.connected
        self.client.on_subscribe = self.subscribed
        self.client.on_message = lambda _, __, msg: self.inbox.put(
            (msg.topic.rsplit("/", 1)[-1], msg.payload.decode("utf-8")))
        self.replay = DeviceReplay(self.publish)

    def connected(self, client, _, flags, reason, properties):
        if not reason.is_failure:
            client.subscribe([(f"{BASE}/task", 1), (f"{BASE}/command", 1)])

    def subscribed(self, client, _, mid, reasons, properties):
        if not any(reason.is_failure for reason in reasons):
            self.ready.set()

    def __enter__(self):
        self.client.connect(self.endpoint, port=8883, keepalive=30)
        self.client.loop_start()
        if not self.ready.wait(timeout=12):
            self.__exit__(None, None, None)
            raise RuntimeError("AWS IoT Core did not acknowledge the T01 subscriptions")
        return self

    def __exit__(self, *exc):
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, channel, payload, qos):
        result = self.client.publish(f"{BASE}/{channel}", payload, qos=qos, retain=False)
        result.wait_for_publish(timeout=10)
        if not result.is_published():
            raise TimeoutError(f"Publish did not finish for {channel}")
        fields = ACK_FIELDS if channel == "ack" else TUG_COLUMNS
        row = read_message(payload, fields)
        print(json.dumps({"mode": "SIMULATED", "topic": f"{BASE}/{channel}",
                          "qos": qos, "row": row}), flush=True)

    def handle_one(self, timeout):
        try:
            self.replay.receive(*self.inbox.get(timeout=max(0, timeout)))
        except Empty:
            pass

    def emit_task_sample(self, task, timeout=12):
        end = monotonic() + timeout
        while self.replay.active != task or self.replay.paused:
            if monotonic() >= end:
                raise TimeoutError(f"T01 did not receive a runnable command for {task}")
            self.handle_one(end - monotonic())
        while not self.inbox.empty():
            self.handle_one(0)
        if self.replay.active != task or self.replay.paused:
            raise RuntimeError(f"{task} was paused or cancelled before the scheduled sample")
        self.replay.emit_next()

    def run(self, interval):
        next_send = monotonic()
        while True:
            previous = self.replay.active
            self.handle_one(min(interval, next_send - monotonic()) if previous else 1)
            if self.replay.active != previous:
                next_send = monotonic()
            if self.replay.active and monotonic() >= next_send:
                self.replay.emit_next()
                next_send = monotonic() + interval


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--cert-dir", type=Path, default=cert_directory())
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")
    try:
        with VirtualESP32(args.endpoint, args.cert_dir) as tug:
            tug.run(args.interval)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
