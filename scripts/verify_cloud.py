"""Correlate the AWS demo from MQTT through DynamoDB, CloudWatch and the browser."""

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from backend.dynamo import TABLES, DynamoStore, Transaction
from scripts.replay_aws import stack_info
from scripts.replay_demo import ROOT


@contextmanager
def mqtt_observer(session, endpoint):
    from awscrt.auth import AwsCredentials, AwsCredentialsProvider
    from awscrt.mqtt import QoS
    from awsiot import mqtt_connection_builder

    def credentials():
        value = session.get_credentials().get_frozen_credentials()
        return AwsCredentials(value.access_key, value.secret_key, value.token)

    inbox = []
    connection = mqtt_connection_builder.websockets_with_default_aws_signing(
        endpoint=endpoint, region=session.region_name,
        credentials_provider=AwsCredentialsProvider.new_delegate(credentials),
        client_id=f"trolvyn-proof-{uuid4().hex[:10]}", clean_session=True, keep_alive_secs=30,
    )
    connection.connect().result(15)
    try:
        for channel in ("data", "ack"):
            future, _ = connection.subscribe(
                topic=f"trolvyn/T01/{channel}", qos=QoS.AT_LEAST_ONCE,
                callback=lambda topic, payload, **_: inbox.append((topic, payload.decode("utf-8"))))
            future.result(10)
        yield inbox
    finally:
        connection.disconnect().result(10)


@contextmanager
def browser_fixture(session, pool):
    client = session.client("cognito-idp")
    username = f"step6-proof-{uuid4().hex[:10]}@example.invalid"
    password = f"V9a!{secrets.token_urlsafe(24)}"
    client.admin_create_user(UserPoolId=pool, Username=username, MessageAction="SUPPRESS",
                             UserAttributes=[{"Name": "email", "Value": username},
                                             {"Name": "email_verified", "Value": "true"}])
    try:
        client.admin_set_user_password(UserPoolId=pool, Username=username, Password=password, Permanent=True)
        yield username, password
    finally:
        client.admin_delete_user(UserPoolId=pool, Username=username)


def physical_resources(session, stack):
    cfn = session.client("cloudformation")
    return {item["LogicalResourceId"]: item["PhysicalResourceId"]
            for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack)
            for item in page["StackResourceSummaries"]}


def cloudwatch_receipt(session, group, trace_id, started):
    logs = session.client("logs")
    for attempt in range(12):
        result = logs.filter_log_events(logGroupName=group, startTime=started,
                                        filterPattern=f'"{trace_id}"')
        for event in result["events"]:
            if '"event": "iot_ingest"' in event["message"] and trace_id in event["message"]:
                return event["eventId"]
        if attempt < 11:
            time.sleep(5)
    raise RuntimeError(f"CloudWatch did not expose ingestion trace {trace_id}")


def stored_proof(session, resources, inbox, started):
    store = DynamoStore(session.client("dynamodb"), {table: resources[table] for table in TABLES})
    snapshot = Transaction(store, store.head())
    flight_rows = snapshot.records("Flights")
    rows = snapshot.records("Telemetry")
    tasks = snapshot.records("Tasks")
    alerts = snapshot.records("Alerts")
    assert len(flight_rows) == len(rows) == 25, (len(flight_rows), len(rows))
    expected = {"TASK001": "DONE", "TASK002": "DONE", "TASK003": "RETURNING",
                "TASK004": "FAULT", "TASK005": "DONE"}
    assert {item["task_id"]: item["status"] for item in tasks} == expected
    expected_alerts = {"TASK002": "ULD_MISMATCH", "TASK003": "ULD_MISSING",
                       "TASK004": "ENCODER_L_FAULT", "TASK005": "OBSTACLE"}
    assert {(item["task_id"], item["detected_alert_code"]) for item in alerts} == set(expected_alerts.items())
    trace = store.traces_after(0)
    telemetry_traces = [entry for entry in trace if entry["from"] == "Virtual ESP32 replay"
                        and entry["to"] == "AWS IoT Core" and entry["payload"].startswith("case_id,")]
    normalize = lambda packet: packet.replace("\r\n", "\n")
    observed = {normalize(payload) for topic, payload in inbox if topic.endswith("/data")}
    assert len(observed) == 25 and observed == {normalize(entry["payload"]) for entry in telemetry_traces}
    assert len({payload for topic, payload in inbox if topic.endswith("/ack")}) == 5
    sample = next(entry for entry in trace if entry["to"] == "Telemetry"
                  and entry["payload"]["alert_code"] == "OBSTACLE")
    trace_id = sample["trace_id"]
    chain = [entry["to"] for entry in trace if entry["trace_id"] == trace_id]
    assert chain == ["AWS IoT Core", "Telemetry processor", "Telemetry", "Alerts", "Tasks", "Dashboard feed"]
    receipt = cloudwatch_receipt(session, resources["TelemetryLogs"], trace_id, started)
    return {"mode": "SIMULATED", "flight_rows": len(flight_rows), "telemetry_rows": len(rows),
            "mqtt_observed_rows": len(observed), "statuses": expected, "alerts": expected_alerts,
            "sample": {"trace_id": trace_id, "row": sample["payload"], "destination_chain": chain,
                       "cloudwatch_log_group": resources["TelemetryLogs"], "cloudwatch_event_id": receipt}}


def main():
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", default="trolvyn-step4-live")
    parser.add_argument("--profile", default="trolvyn")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--report", type=Path, default=ROOT / "infra/.build/aws-demo-proof.json")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    outputs, _ = stack_info(session, args.stack)
    resources = physical_resources(session, args.stack)
    started = int((time.time() - 30) * 1000)
    report = args.report.resolve()
    report.parent.mkdir(parents=True, exist_ok=True)
    browser_report = report.with_suffix(".browser.json")
    with mqtt_observer(session, outputs["IotEndpoint"]) as inbox:
        with browser_fixture(session, outputs["UserPoolId"]) as (username, password):
            env = dict(os.environ, TROLVYN_SITE=outputs["SiteUrl"], TROLVYN_TEST_USER=username,
                       TROLVYN_TEST_PASSWORD=password, PYTHON=sys.executable, TROLVYN_STACK=args.stack,
                       TROLVYN_PROFILE=args.profile, TROLVYN_REGION=args.region,
                       TROLVYN_BROWSER_REPORT=str(browser_report))
            subprocess.run(["node", str(ROOT / "frontend/tests/aws_live.mjs")], cwd=ROOT, env=env, check=True)
    proof = stored_proof(session, resources, inbox, started)
    browser = json.loads(browser_report.read_text(encoding="utf-8"))
    assert browser["sample"]["trace_id"] == proof["sample"]["trace_id"]
    proof["browser"] = browser
    report.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print(json.dumps(proof, indent=2))


if __name__ == "__main__":
    main()
