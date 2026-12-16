"""Send one flight row and one tug row alternately from a separate computer."""

import argparse
import csv
import json
import math
import os
from datetime import datetime, timedelta, timezone
from getpass import getpass
from io import StringIO
from pathlib import Path
from threading import Event
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


FLIGHT_FIELDS = "case_id flight_id operation etd stand collection uld_id uld_uid priority uld_ready".split()
TUG_FIELDS = "case_id ts tug_id task_id state enc_l enc_r dist_mm obstacle_mm rfid_uid uld_match alert_code".split()
DATA_TOPIC = "trolvyn/T01/data"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_rows(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames != fields and not (fields == TUG_FIELDS and reader.fieldnames == [*fields, "battery_pct"]):
            raise ValueError(f"{path}: unexpected CSV header")
        rows = list(reader)
    if len(rows) not in {25, 49} or any(None in row or None in row.values() for row in rows):
        raise ValueError(f"{path}: expected 25 or 49 rows with the required columns")
    return rows


def csv_packet(fields, row):
    stream = StringIO(newline="")
    csv.writer(stream).writerows([fields, [row[field] for field in fields]])
    return stream.getvalue().encode("utf-8")


def shift_samples(rows, start):
    target = datetime.fromisoformat(start)
    samples = [datetime.fromisoformat(row["ts"]) for row in rows]
    if target.utcoffset() is None or any(sample.utcoffset() is None for sample in samples):
        raise ValueError("sample timestamps and --sample-start must include a timezone offset")
    target = target.astimezone(timezone.utc)
    origin = samples[0].astimezone(timezone.utc)
    return [{**row, "ts": (target + (sample.astimezone(timezone.utc) - origin)).isoformat()}
            for row, sample in zip(rows, samples, strict=True)]


def log(event, **fields):
    print(json.dumps({"mode": "SIMULATED", "event": event,
                      "timestamp": datetime.now(timezone.utc).isoformat(), **fields}), flush=True)


def post_row(opener, url, token, fields, row, kind, *, timed_demo=False):
    request = Request(url, data=csv_packet(fields, row), method="POST",
                      headers={"Content-Type": "text/csv; charset=utf-8",
                               "Authorization": f"Bearer {token}"})
    if timed_demo:
        request.add_header("X-Trolvyn-Replay", "mid-return")
    for attempt in range(1, 6):
        try:
            with opener.open(request, timeout=10) as response:
                result = json.load(response)
            if result.get("accepted") is not True:
                raise ValueError(f"the {kind} API did not acknowledge the row")
            return result
        except HTTPError as error:
            if error.code not in {429, 502, 503, 504} or attempt == 5:
                raise
            error.close()
        except (URLError, OSError):
            if attempt == 5:
                raise
        log(f"{kind}_retry", case_id=row["case_id"], attempt=attempt)
        sleep(0.5 * attempt)


def send_rows(flights, telemetry, interval, send_flight, send_tug, *, wait=sleep, follow_assignment=False,
              mid_return_demo=False):
    pairs = list(zip(flights, telemetry, strict=True))
    if any(flight["case_id"] != tug["case_id"] or tug["tug_id"] not in {"T01", "T02", "T03"}
           for flight, tug in pairs):
        raise ValueError("flight and tug rows must align by case in file order and use a known tug ID")
    if mid_return_demo:
        delivery = next((i for i, (_, row) in enumerate(pairs)
                         if row["task_id"] == "TASK006" and row["state"] == "DONE"), None)
        if delivery is None:
            raise ValueError("the handoff demo requires the TASK006 delivery and TASK007 flight rows")
        opening = pairs[:delivery + 1]
        later_tasks = {"TASK007", "TASK008"}
        delayed = [pair for pair in opening if pair[1]["task_id"] in later_tasks]
        if not any(row["task_id"] == "TASK007" for _, row in delayed):
            raise ValueError("the handoff demo requires a TASK007 flight to defer until after delivery")
        overlapping_delivery = [pair for pair in opening if pair[1]["task_id"] == "TASK005"
                                and pair[1]["state"] == "DONE"]
        # Keep TASK005 in progress so TASK006 and TASK007 can hand off on the other available tug.
        pairs = ([pair for pair in opening if pair[1]["task_id"] not in later_tasks and pair not in overlapping_delivery]
                 + delayed[:1] + overlapping_delivery + delayed[1:] + pairs[delivery + 1:])
    backlog = {}
    last_sample = {}
    battery = {}
    fixture_level = {}
    fault_attempts = {}
    first_flights = {}
    for flight, row in pairs:
        first_flights.setdefault(row["task_id"], flight)
    retry_route = [row for _, row in pairs if row["task_id"] == "TASK001"]
    final_fault = {row["task_id"]: index for index, (_, row) in enumerate(pairs, start=1)
                   if row["state"] == "FAULT"}
    waiting_for_retry = {}
    retry_enabled = set()
    awaiting_delivery = {}
    charge_tasks = {row["task_id"] for row in telemetry if row.get("state") == "TO_CHARGE"}
    charge_start = {}
    missing_returns = {row["task_id"]: (index, row) for index, (_, row) in enumerate(pairs, start=1)
                       if row["case_id"] == "ULD_MISSING" and row["state"] == "RETURNING"}
    sent_returns = set()

    def publish(index, tug, assigned, *, delay=interval):
        if index in sent_returns:
            return
        if assigned and assigned != tug["tug_id"]:
            if not follow_assignment:
                raise ValueError("The task was assigned to another tug. Use the HTTPS simulator.")
            if assigned not in {"T01", "T02", "T03"}:
                raise ValueError("The flight API returned an unknown tug assignment")
            tug = {**tug, "tug_id": assigned}
        if assigned and follow_assignment:
            tug = dict(tug)
            task_id = tug["task_id"]
            if mid_return_demo and task_id == "TASK006" and tug["state"] == "DONE":
                tug["demo_handoff"] = "true"
            sample = datetime.fromisoformat(tug["ts"])
            previous = last_sample.get(assigned)
            if previous and sample <= previous:
                sample = previous + timedelta(seconds=interval)
                tug["ts"] = sample.isoformat()
            last_sample[assigned] = sample
            if tug.get("battery_pct", "").strip():
                level = int(tug["battery_pct"])
                key = (assigned, task_id)
                delta = level - fixture_level.get(key, level)
                fixture_level[key] = level
                current = battery.get(assigned, 95)
                if task_id in charge_tasks:
                    start_level, start_battery = charge_start.setdefault(key, (level, current))
                    if tug["state"] in {"TO_CHARGE", "CHARGING", "TO_PARK", "PARKED"}:
                        current = level
                    elif start_level > 20:
                        fraction = max(0, min(1, (level - 20) / (start_level - 20)))
                        current = round(min(20, start_battery) + max(0, start_battery - 20) * fraction)
                else:
                    current += delta
                battery[assigned] = max(0, min(95, current))
                tug["battery_pct"] = str(battery[assigned])
        wait(delay)
        result = send_tug(tug)
        if isinstance(result, dict):
            event = "tug_published"
            details = {"qos": result.get("qos"), "request_id": result.get("request_id")}
        else:
            event = "mqtt_puback" if result == 1 else "mqtt_sent"
            details = {"qos": result}
        log(event, row=index, topic=f"trolvyn/{tug['tug_id']}/data", **details,
            task_id=tug["task_id"], case_id=tug["case_id"], state=tug["state"],
            sample_timestamp=tug["ts"], alert_code=tug["alert_code"] or None)
        if follow_assignment and assigned and tug["state"] == "FAULT":
            task_id = tug["task_id"]
            fault_attempts.setdefault(task_id, assigned)
            if task_id in retry_enabled and index == final_fault[task_id]:
                waiting_for_retry[task_id] = (first_flights[task_id], tug, assigned)
        follow_up = missing_returns.get(tug["task_id"])
        if (assigned and follow_assignment and tug["state"] == "SCANNING" and tug["alert_code"] == "ULD_MISSING"
                and follow_up and follow_up[0] not in sent_returns):
            return_index, returning = follow_up
            parked = {**returning, "state": "PARKED", "dist_mm": "0", "alert_code": "",
                      "rfid_uid": "", "uld_match": "",
                      "ts": (last_sample[assigned] + timedelta(seconds=3)).isoformat()}
            if not parked.get("battery_pct"):
                parked["battery_pct"] = str(battery.get(assigned, 95))
            publish(return_index, parked, assigned, delay=3)
            sent_returns.add(return_index)

    def replay_reassigned_tasks():
        for task_id, (flight, prior, failed) in list(waiting_for_retry.items()):
            receipt = send_flight(flight)
            replacement = receipt.get("assigned_tug")
            if not replacement or replacement == failed or failed not in receipt.get("failed_tugs", []):
                continue
            if receipt.get("status") == "DONE":
                log("fault_retry_delivered", task_id=task_id, assigned_tug=replacement)
                del waiting_for_retry[task_id]
                continue
            if not retry_route:
                log("fault_reassigned", task_id=task_id, failed_tug=failed, assigned_tug=replacement)
                del waiting_for_retry[task_id]
                continue
            log("fault_retry_started", task_id=task_id, failed_tug=failed, assigned_tug=replacement,
                telemetry_rows=len(retry_route))
            start = max(last_sample.values())
            for offset, fixture in enumerate(retry_route, start=1):
                uid = flight["uld_uid"] if fixture["rfid_uid"] else ""
                sample = {**fixture, "case_id": prior["case_id"], "task_id": task_id, "rfid_uid": uid,
                          "ts": (start + timedelta(seconds=offset * interval)).isoformat()}
                publish(None, sample, replacement)
            if "status" in receipt:
                awaiting_delivery[task_id] = (flight, replacement)
            del waiting_for_retry[task_id]

        for task_id, (flight, replacement) in list(awaiting_delivery.items()):
            receipt = send_flight(flight)
            if receipt.get("status") == "DONE" and receipt.get("assigned_tug") == replacement:
                log("fault_retry_delivered", task_id=task_id, assigned_tug=replacement)
                del awaiting_delivery[task_id]

    for index, (flight, tug) in enumerate(pairs, start=1):
        wait(interval)
        receipt = send_flight(flight)
        assigned = receipt.get("assigned_tug")
        if receipt.get("fault_retry_enabled"):
            retry_enabled.add(tug["task_id"])
        log("flight_accepted", row=index, case_id=flight["case_id"], flight_id=flight["flight_id"],
            uld_id=flight["uld_id"], task_id=tug["task_id"], etd=flight["etd"],
            request_id=receipt.get("request_id"), trace_id=receipt.get("trace_id"), duplicate=receipt.get("duplicate"))
        if receipt.get("status") == "CANCELED":
            backlog.pop(tug["task_id"], None)
            log("tug_row_skipped", row=index, task_id=tug["task_id"], reason="task_canceled")
            continue
        if follow_assignment and tug["state"] == "FAULT":
            failed = fault_attempts.get(tug["task_id"])
            if failed:
                publish(index, tug, failed)
                replay_reassigned_tasks()
                continue
        if "assigned_tug" in receipt and not assigned:
            if not follow_assignment:
                raise ValueError("The task is waiting for an eligible tug. Use the HTTPS simulator.")
            backlog.setdefault(tug["task_id"], []).append((index, flight, tug))
            replay_reassigned_tasks()
            continue
        for earlier, _, sample in backlog.pop(tug["task_id"], []):
            publish(earlier, sample, assigned)
        publish(index, tug, assigned)
        replay_reassigned_tasks()

    idle_checks = 0
    while backlog:
        replay_reassigned_tasks()
        for task_id, rows in list(backlog.items()):
            wait(interval)
            receipt = send_flight(rows[0][1])
            if receipt.get("status") == "CANCELED":
                del backlog[task_id]
                idle_checks = 0
                break
            if assigned := receipt.get("assigned_tug"):
                if receipt.get("fault_retry_enabled"):
                    retry_enabled.add(task_id)
                for index, _, tug in rows:
                    publish(index, tug, assigned)
                del backlog[task_id]
                idle_checks = 0
                break
        else:
            idle_checks += 1
            if idle_checks < 3:
                continue
            for task_id, rows in backlog.items():
                log("task_waiting_for_tug", task_id=task_id, telemetry_rows=len(rows))
            break
    for _ in range(3):
        if not waiting_for_retry and not awaiting_delivery:
            break
        wait(interval)
        replay_reassigned_tasks()
    for task_id, (_, _, failed) in waiting_for_retry.items():
        log("fault_retry_waiting", task_id=task_id, failed_tug=failed)
    for task_id, (_, replacement) in awaiting_delivery.items():
        log("fault_retry_delivery_unconfirmed", task_id=task_id, assigned_tug=replacement)
    return sum(map(len, backlog.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flight-url", required=True, help="HTTPS flight API URL, including /api/flights")
    parser.add_argument("--iot-endpoint", help="AWS IoT ATS hostname for optional direct MQTT")
    parser.add_argument("--cert-dir", type=Path, help="Client certificate directory for optional direct MQTT")
    parser.add_argument("--flights", type=Path, default=Path("flights.csv"))
    parser.add_argument("--tug", type=Path, default=Path("tug.csv"))
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--mid-return-demo", action="store_true",
                        help="Make the TASK006 return visible during the TASK007 handoff")
    parser.add_argument("--sample-start", help="ISO 8601 timestamp with offset for the first tug sample")
    args = parser.parse_args()
    target = urlsplit(args.flight_url)
    if (target.scheme != "https" or not target.hostname or target.path != "/api/flights"
            or target.username is not None or target.query or target.fragment):
        parser.error("--flight-url must be the HTTPS /api/flights URL")
    if bool(args.iot_endpoint) != bool(args.cert_dir):
        parser.error("--iot-endpoint and --cert-dir must be supplied together for direct MQTT")
    if args.mid_return_demo and args.iot_endpoint:
        parser.error("--mid-return-demo requires HTTPS replay")
    if args.iot_endpoint and (not args.iot_endpoint.endswith(".iot.ap-south-1.amazonaws.com")
                              or "/" in args.iot_endpoint):
        parser.error("--iot-endpoint must be an ap-south-1 AWS IoT ATS hostname")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a positive, finite number")
    flights = read_rows(args.flights, FLIGHT_FIELDS)
    telemetry = read_rows(args.tug, TUG_FIELDS)
    if args.sample_start:
        telemetry = shift_samples(telemetry, args.sample_start)
    token = os.getenv("TROLVYN_REPLAY_TOKEN") or getpass("Paste the replay API token: ")
    if not token.strip():
        parser.error("a replay API bearer token is required")

    opener = build_opener(NoRedirect)

    def send_flight(row):
        return post_row(opener, args.flight_url, token, FLIGHT_FIELDS, row, "flight",
                        timed_demo=args.mid_return_demo)

    if args.iot_endpoint:
        if any(row["tug_id"] != "T01" for row in telemetry):
            parser.error("use HTTPS for the three-tug fixture")
        send_over_mqtt(args, flights, telemetry, send_flight)
    else:
        tug_url = target._replace(path="/api/telemetry").geturl()
        pending = send_rows(flights, telemetry, args.interval, send_flight,
                            lambda row: post_row(opener, tug_url, token, list(row), row, "tug"),
                            follow_assignment=True, mid_return_demo=args.mid_return_demo)
        if pending:
            log("replay_waiting_for_tugs", flight_rows=len(flights),
                tug_rows=len(telemetry) - pending, pending_tug_rows=pending)
            return
    log("replay_complete", flight_rows=len(flights), tug_rows=len(telemetry))


def send_over_mqtt(args, flights, telemetry, send_flight):
    from paho.mqtt import client as mqtt

    ready = Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="T01", protocol=mqtt.MQTTv311)
    client.tls_set(ca_certs=str(args.cert_dir / "AmazonRootCA1.pem"),
                   certfile=str(args.cert_dir / "T01.cert.pem"),
                   keyfile=str(args.cert_dir / "T01.key.pem"))

    def on_connect(_client, _userdata, _flags, reason, _properties):
        if not reason.is_failure:
            ready.set()

    def on_disconnect(_client, _userdata, _flags, _reason, _properties):
        ready.clear()

    def publish(row):
        if not ready.wait(15):
            raise TimeoutError("T01 is not connected to AWS IoT Core")
        qos = 1 if row["alert_code"] else 0
        result = client.publish(DATA_TOPIC, csv_packet(TUG_FIELDS, row), qos=qos, retain=False)
        result.wait_for_publish(timeout=15)
        if not result.is_published():
            raise TimeoutError("tug publish did not complete")
        return qos

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.connect(args.iot_endpoint, 8883, keepalive=30)
    client.loop_start()
    try:
        if not ready.wait(15):
            raise TimeoutError("AWS IoT Core did not accept the T01 connection")
        send_rows(flights, telemetry, args.interval, send_flight, publish)
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, EOFError, csv.Error) as error:
        log("replay_failed", error=str(error))
        raise SystemExit(1)
