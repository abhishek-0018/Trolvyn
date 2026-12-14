"""Send the flight plan and replay T01's assignments through its device certificate."""

import argparse
import json
from pathlib import Path

from backend.replay import parse_tug_row, DEMO_TASKS, build_command_message, build_task_messages
from device.virtual_esp32 import BASE, VirtualESP32, cert_directory, read_message
from scripts.replay_demo import ROOT, replay_events
from scripts.upload_flights import flight_sender
from scripts.validate_csv import CASE_TUGS, FLIGHT_COLUMNS


def stack_info(session, name):
    stack = session.client("cloudformation").describe_stacks(StackName=name)["Stacks"][0]
    if stack["StackStatus"] not in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
        raise RuntimeError(f"{name} is not ready: {stack['StackStatus']}")
    return ({row["OutputKey"]: row["OutputValue"] for row in stack["Outputs"]},
            {row["ParameterKey"]: row["ParameterValue"] for row in stack["Parameters"]})


def run(session, stack, certs):
    outputs, parameters = stack_info(session, stack)
    endpoint = outputs["IotEndpoint"]
    flights = flight_sender(outputs["FlightApiUrl"], session.profile_name, session.region_name,
                            parameters["FlightTokenParameter"])
    gateway = session.client("iot-data", endpoint_url=f"https://{endpoint}")
    route = (ROOT / "routes.csv").read_text(encoding="utf-8-sig")
    launched = set()
    device_cases = {case for case, tug_id in CASE_TUGS.items() if tug_id == "T01"}
    with VirtualESP32(endpoint, certs) as tug:
        def send(kind, packet):
            if kind == "tug":
                sample = parse_tug_row(packet)
                if sample["case_id"] in device_cases:
                    tug.emit_task_sample(sample["task_id"])
                return
            flight = read_message(packet, FLIGHT_COLUMNS)
            flights("flight", packet)
            if flight["case_id"] not in device_cases:
                return
            task_id, first_uld = DEMO_TASKS[flight["case_id"]]
            if flight["uld_id"] != first_uld or task_id in launched:
                return
            task = {"task_id": task_id, "uld_uid": flight["uld_uid"], "tug_id": "T01", "stand": flight["stand"]}
            commands = build_task_messages(task, route) + [build_command_message(task, "START")]
            for message in commands:
                gateway.publish(topic=message["topic"], qos=message["qos"], retain=False,
                                payload=message["payload"].encode())
            launched.add(task_id)
            print(json.dumps({"mode": "SIMULATED", "task_id": task_id,
                              "command_topic": f"{BASE}/command", "command": "START"}), flush=True)

        replay_events(ROOT / "data", send)
    assert launched == {DEMO_TASKS[case][0] for case in device_cases}


def main():
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", default="trolvyn-step4-live")
    parser.add_argument("--profile", default="trolvyn")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--cert-dir", type=Path, default=cert_directory())
    args = parser.parse_args()
    run(boto3.Session(profile_name=args.profile, region_name=args.region), args.stack, args.cert_dir)


if __name__ == "__main__":
    main()
