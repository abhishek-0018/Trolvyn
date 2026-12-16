import base64
import json
import os
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.dynamo import TABLES, DynamoStore, Transaction, WriteConflict
from backend.dispatch_audit import DynamoDispatchAudit
from backend.dispatch_shadow import DispatchShadow, candidate_inputs
from backend.dashboard_auth import DashboardAuth, SESSION
from backend.http_server import create_server
from backend.iot_handler import handler, ingest_iot
from backend.live import CloudReplay
from scripts.replay_demo import demo_events
from scripts.remote_sender import FLIGHT_FIELDS, TUG_FIELDS, csv_packet, post_row, read_rows
from urllib.request import build_opener

try:
    import boto3
    from moto import mock_aws
    from botocore.exceptions import EndpointConnectionError
except ImportError:
    mock_aws = None


ROOT = Path(__file__).resolve().parents[1]


def envelope(payload, channel="data", tug_id="T01"):
    return {"tug_id": tug_id, "channel": channel,
            "data": base64.b64encode(payload.encode("utf-8")).decode("ascii")}


@unittest.skipUnless(mock_aws, "Install infra/requirements-test.txt for DynamoDB emulation")
class CloudStep4Tests(unittest.TestCase):
    def setUp(self):
        self.mock = mock_aws()
        self.mock.start()
        self.addCleanup(self.mock.stop)
        self.client = boto3.client("dynamodb", region_name="ap-south-1")
        self.tables = {table: f"trolvyn-{table.lower()}" for table in TABLES}
        for table, name in self.tables.items():
            keys = [("run", "S", "HASH"), ("seq", "N", "RANGE")] if table == "Trace" else [("id", "S", "HASH")]
            self.client.create_table(
                TableName=name, BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": kind} for key, kind, _ in keys],
                KeySchema=[{"AttributeName": key, "KeyType": role} for key, _, role in keys],
            )
        self.store = DynamoStore(self.client, self.tables)
        self.routes = (ROOT / "routes.csv").read_text()
        self.replay = CloudReplay(self.store, self.routes)
        self.events = list(demo_events(ROOT / "data"))

    def test_cloud_http_iot_and_durable_dashboard_for_all_five_cases(self):
        iot = Mock()
        server = create_server(("127.0.0.1", 0), self.store, self.routes, "fixture",
                               self.replay, cloud=True, iot_client=iot)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        with urlopen(url + "/health", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"mode": "SIMULATED", "status": "ok"})

        def post(path, payload, token="fixture"):
            request = Request(url + path, data=payload.encode("utf-8"), method="POST",
                              headers={"Content-Type": "text/csv", "Authorization": f"Bearer {token}"})
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        first_flight, first_tug = self.events[:2]
        for path, payload, token, code in (
            ("/api/flights", first_flight[3], "wrong", 401),
            ("/api/telemetry", first_tug[3], "wrong", 401),
            ("/api/telemetry", "invalid", "fixture", 400),
            ("/api/demo", "", "fixture", 404),
        ):
            with self.assertRaises(HTTPError) as rejected:
                post(path, payload, token)
            self.assertEqual(rejected.exception.code, code)
            rejected.exception.close()
        iot.publish.assert_not_called()
        iot.publish.side_effect = EndpointConnectionError(endpoint_url="https://example.invalid")
        with self.assertRaises(HTTPError) as unavailable:
            post("/api/telemetry", first_tug[3])
        self.assertEqual(unavailable.exception.code, 503)
        unavailable.exception.close()
        iot.reset_mock(side_effect=True)

        opener = build_opener()
        flights = iter(read_rows(ROOT / "data" / "flights.csv", FLIGHT_FIELDS))
        samples = iter(read_rows(ROOT / "data" / "tug.csv", TUG_FIELDS))

        settings = {f"TROLVYN_{table.upper()}_TABLE": name for table, name in self.tables.items()}
        with patch.dict(os.environ, {**settings, "AWS_DEFAULT_REGION": "ap-south-1"}):
            first_trace = None
            for offset, kind, _, payload in self.events:
                if kind == "flight":
                    receipt = post_row(opener, url + "/api/flights", "fixture", FLIGHT_FIELDS, next(flights), "flight")
                    self.assertTrue(receipt["accepted"])
                    self.assertFalse(receipt["duplicate"])
                    first_trace = first_trace or receipt["trace_id"]
                else:
                    sample = next(samples)
                    head = self.store.head()
                    receipt = post_row(opener, url + "/api/telemetry", "fixture", list(sample), sample, "tug")
                    published = iot.publish.call_args.kwargs
                    self.assertTrue(receipt["accepted"])
                    self.assertEqual(self.store.head(), head)
                    self.assertEqual(published["topic"], f"trolvyn/{sample['tug_id']}/data")
                    self.assertEqual(published["qos"], int(bool(sample["alert_code"])))
                    self.assertFalse(published["retain"])
                    with patch("backend.iot_handler.now", return_value="2026-12-10T16:00:00+00:00"):
                        result = handler(envelope(published["payload"].decode(), tug_id=sample["tug_id"]),
                                         SimpleNamespace(aws_request_id=str(offset)))
                    self.assertFalse(result["duplicate"])
                    self.assertIn("sample_timestamp", result)
                    self.assertIn("task_id", result)
            duplicate = post("/api/flights", first_flight[3])
            self.assertTrue(duplicate["duplicate"])
            self.assertIsNone(duplicate["trace_id"])
        count = self.store.head()
        self.assertEqual(iot.publish.call_count, 49)
        self.assertTrue(self.store.apply(lambda tx: ingest_iot(envelope(first_tug[3]), tx))["duplicate"])
        self.assertEqual(self.store.head(), count)
        self.assertEqual(len(Transaction(self.store, count).records("Flights")), 49)
        self.assertEqual(len(Transaction(self.store, count).records("Telemetry")), 49)
        self.assertEqual([Transaction(self.store, count).get("Tasks", (f"TASK{index:03d}",))["status"]
                          for index in range(1, 9)], ["DONE", "DONE", "RETURNING", "FAULT", "DONE", "DONE", "DONE", "DONE"])
        self.assertEqual({alert["detected_alert_code"] for alert in Transaction(self.store, count).records("Alerts")},
                         {"ULD_MISMATCH", "ULD_MISSING", "ENCODER_L_FAULT", "OBSTACLE"})
        durable = CloudReplay(DynamoStore(self.client, self.tables), self.routes).snapshot()["traces"]
        self.assertEqual([row["to"] for row in durable if row["trace_id"] == first_trace],
                         ["Ingest", "Flights", "Planner", "Tasks"])
        self.assertEqual([row["seq"] for row in durable], list(range(1, count + 1)))
        self.assertEqual(self.replay.snapshot(count - 1)["traces"], durable[-1:])
        telemetry = next(row for row in durable if row["to"] == "Telemetry")
        self.assertEqual(telemetry["received_at"], "2026-12-10T16:00:00+00:00")
        self.assertEqual(telemetry["ts"], telemetry["payload"]["ts"])
        self.assertEqual([row["to"] for row in durable if row["trace_id"] == telemetry["trace_id"]][:3],
                         ["AWS IoT Core", "Telemetry processor", "Telemetry"])

    def test_late_tug_row_and_ack_do_not_move_task_backwards(self):
        self.replay.receive("flight", self.events[0][3])
        for index in (3, 1):
            self.store.apply(lambda tx: ingest_iot(envelope(self.events[index][3]), tx))
        ack = "task_id,tug_id,ack\nTASK001,T01,RECEIVED\n"
        self.store.apply(lambda tx: ingest_iot(envelope(ack, "ack"), tx))
        data = Transaction(self.store, self.store.head())
        self.assertEqual(data.get("Tasks", ("TASK001",))["status"], "SCANNING")
        self.assertEqual(len(data.records("Telemetry")), 2)
        self.assertEqual(self.store.traces_after(0)[-1]["to"], "Acknowledgment processor")

    def test_concurrent_head_cannot_overwrite_committed_trace(self):
        first, second = Transaction(self.store, 0), Transaction(self.store, 0)
        first.append_trace({"trace_id": "first"})
        second.append_trace({"trace_id": "second"})
        first.commit()
        with self.assertRaises(WriteConflict):
            second.commit()
        self.assertEqual(self.store.traces_after(0), [{"seq": 1, "trace_id": "first"}])

    def test_reset_clears_every_table_and_prevents_stale_commit(self):
        self.replay.receive("flight", self.events[0][3])
        self.store.apply(lambda tx: ingest_iot(envelope(self.events[1][3]), tx))
        for name in ("Alerts", "Positions"):
            self.client.put_item(TableName=self.tables[name],
                                 Item={"id": {"S": "additional"}, "order": {"N": "1"}, "body": {"S": "{}"}})
        before = self.replay.snapshot()
        stale = Transaction(self.store, self.store.head())
        stale.append_trace({"trace_id": "stale"})
        self.store.reset()
        self.assertEqual(self.store.head(), 0)
        after = self.replay.snapshot()
        self.assertNotEqual(after["stream_id"], before["stream_id"])
        self.assertEqual(after["traces"], [])
        for name in TABLES[:-1]:
            self.assertEqual(Transaction(self.store, 0).records(name), [])
        with self.assertRaises(WriteConflict):
            stale.commit()
        self.replay.receive("flight", self.events[0][3])
        self.assertEqual(self.replay.snapshot()["traces"][0]["seq"], 1)

    def test_reset_endpoint_requires_dashboard_session_origin_and_token(self):
        self.replay.receive("flight", self.events[0][3])
        auth = Mock(config={"site": "https://dashboard.example"})
        auth.session_expiry.side_effect = lambda cookie: bool(cookie)
        auth.is_admin.side_effect = lambda cookie: cookie == "admin"
        server = create_server(("127.0.0.1", 0), self.store, self.routes, "fixture",
                               self.replay, cloud=True, dashboard_auth=auth)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/reset"
        headers = {"Cookie": "admin", "Origin": "https://dashboard.example", "Authorization": "Bearer fixture"}
        head = self.store.head()
        for header, value, status in (("Cookie", "", 401), ("Cookie", "operator", 403),
                                      ("Origin", "https://other.example", 403),
                                      ("Authorization", "Bearer wrong", 401)):
            with self.assertRaises(HTTPError) as rejected:
                urlopen(Request(url, method="POST", headers={**headers, header: value}), timeout=5)
            self.assertEqual(rejected.exception.code, status)
            rejected.exception.close()
            self.assertEqual(self.store.head(), head)
        with urlopen(Request(url, method="POST", headers=headers), timeout=5) as response:
            self.assertTrue(json.load(response)["reset"])
        self.assertEqual(self.store.head(), 0)

    def test_dispatch_audit_is_persisted_and_available_only_to_admin(self):
        self.client.create_table(
            TableName="trolvyn-dispatch-audit", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in ("stream", "audit_id")],
            KeySchema=[{"AttributeName": "stream", "KeyType": "HASH"}, {"AttributeName": "audit_id", "KeyType": "RANGE"}],
        )
        audit = DynamoDispatchAudit(self.client, "trolvyn-dispatch-audit")
        shadow = DispatchShadow(lambda _: {"selected_tug": "T02", "ranked": [], "ineligible": {}})
        replay = CloudReplay(self.store, self.routes, dispatch_shadow=shadow, dispatch_audit=audit)
        auth = DashboardAuth(lambda: {"site": "https://dashboard.example"}, "local-test-secret")
        server = create_server(("127.0.0.1", 0), self.store, self.routes, "fixture",
                               replay, cloud=True, dashboard_auth=auth, dispatch_audit=audit)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        self.assertEqual(replay.receive("flight", self.events[0][3])["assigned_tug"], "T02")
        duplicate = replay.receive("flight", self.events[0][3])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["assigned_tug"], "T02")
        operator = auth.cookie(SESSION, "operator", 60).split(";", 1)[0]
        admin = auth.cookie(SESSION, "admin:test", 60).split(";", 1)[0]
        for cookie, status in (("", 401), (operator, 403), (operator.replace("operator", "admin:test"), 401)):
            with self.assertRaises(HTTPError) as rejected:
                urlopen(Request(url + "/api/admin/dispatch-audit", headers={"Cookie": cookie}), timeout=5)
            self.assertEqual(rejected.exception.code, status)
            rejected.exception.close()
        with urlopen(Request(url + "/api/admin/dispatch-audit", headers={"Cookie": admin}), timeout=5) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            records = json.load(response)["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["recommended_tug"], "T02")
        self.assertEqual((records[0]["assigned_tug"], records[0]["assignment_source"]), ("T02", "model"))
        self.assertEqual(Transaction(self.store, self.store.head()).get("Tasks", ("TASK001",))["tug_id"], "T02")
        with urlopen(Request(url + "/api/traces", headers={"Cookie": operator}), timeout=5) as response:
            self.assertNotIn("recommended_tug", response.read().decode())
        generation = self.store.state()[1]
        for index in range(55):
            self.client.put_item(TableName=audit.table, Item={
                "stream": {"S": "dispatch"}, "audit_id": {"S": f"legacy-{index:02d}"},
                "body": {"S": "{}"},
            })
        reset = Request(url + "/api/reset", method="POST", headers={
            "Cookie": admin, "Origin": "https://dashboard.example", "Authorization": "Bearer fixture",
        })
        with urlopen(reset, timeout=5) as response:
            self.assertTrue(json.load(response)["reset"])
        audit.put(records[0], trace_table=self.tables["Trace"], generation=generation)
        with urlopen(Request(url + "/api/admin/dispatch-audit", headers={"Cookie": admin}), timeout=5) as response:
            after = json.load(response)
        self.assertEqual(after["records"], [])
        self.assertIsNone(after["next_before"])
        self.assertNotEqual(after["generation"], generation)
        replay.receive("flight", self.events[0][3])
        self.assertEqual(len(audit.page()["records"]), 1)

    def test_dispatch_queues_and_records_why(self):
        from unittest.mock import Mock

        unavailable = None
        no_candidate = DispatchShadow(lambda _: {"selected_tug": None, "ranked": [], "ineligible": {}})
        broken = DispatchShadow(Mock(side_effect=RuntimeError("scoring unavailable")))
        for model, reason in ((unavailable, "model_unavailable"), (no_candidate, None), (broken, "RuntimeError")):
            with self.subTest(reason=reason):
                self.store.reset()
                audit = Mock()
                replay = CloudReplay(self.store, self.routes, dispatch_shadow=model, dispatch_audit=audit)
                receipt = replay.receive("flight", self.events[0][3])
                report = audit.put.call_args.args[0]
                self.assertIsNone(receipt["assigned_tug"])
                self.assertEqual(report["assignment_source"], "queued")
                self.assertEqual(report.get("reason"), reason)
                task = Transaction(self.store, self.store.head()).get("Tasks", ("TASK001",))
                self.assertEqual(task["status"], "QUEUED")
                replay.dispatch_shadow = DispatchShadow(
                    lambda _: {"selected_tug": "T03", "ranked": [], "ineligible": {}}
                )
                retry = replay.receive("flight", self.events[0][3])
                self.assertEqual(retry["assigned_tug"], "T03")
                self.assertTrue(retry["duplicate"])
                self.assertEqual(audit.put.call_args.args[0]["assignment_source"], "model")

    def test_fault_requeues_task_and_replacement_keeps_its_assignment(self):
        audit = Mock()
        pick = "T01"
        shadow = DispatchShadow(lambda _: {"selected_tug": pick, "ranked": [], "ineligible": {}})
        replay = CloudReplay(self.store, self.routes, dispatch_shadow=shadow, dispatch_audit=audit)
        self.assertEqual(replay.receive("flight", self.events[0][3])["assigned_tug"], "T01")
        fault = self.events[1][3].replace(",TO_PICKUP,", ",FAULT,")
        self.store.apply(lambda tx: ingest_iot(envelope(fault), tx))
        task = Transaction(self.store, self.store.head()).get("Tasks", ("TASK001",))
        self.assertEqual((task["status"], task["tug_id"]), ("QUEUED", None))
        self.assertEqual(task["failed_tugs"], ["T01"])
        replay.retry_faulted_tasks()
        self.assertIsNone(Transaction(self.store, self.store.head()).get("Tasks", ("TASK001",))["tug_id"])
        pick = "T02"
        replay.retry_faulted_tasks()
        self.assertEqual(audit.put.call_args.args[0]["retry_after_fault"], ["T01"])
        repeated = fault.replace("10:00:00", "10:00:01")
        self.store.apply(lambda tx: ingest_iot(envelope(repeated), tx))
        replacement = Transaction(self.store, self.store.head()).get("Tasks", ("TASK001",))
        self.assertEqual((replacement["status"], replacement["tug_id"]), ("PLANNED", "T02"))
        other_task = {**replacement, "task_id": "TASK002"}
        self.assertFalse(next(row["available"] for row in candidate_inputs(
            other_task, Transaction(self.store, self.store.head())) if row["tug_id"] == "T02"))
        samples = read_rows(ROOT / "data" / "tug.csv", TUG_FIELDS)
        for row in (row for row in samples if row["task_id"] == "TASK001"):
            retry = {**row, "tug_id": "T02",
                     "ts": (datetime.fromisoformat(row["ts"]) + timedelta(seconds=30)).isoformat()}
            payload = csv_packet(list(retry), retry).decode()
            self.store.apply(lambda tx: ingest_iot(envelope(payload, tug_id="T02"), tx))
        receipt = replay.receive("flight", self.events[0][3])
        self.assertEqual((receipt["status"], receipt["assigned_tug"]), ("DONE", "T02"))
        next_task = replay.receive("flight", self.events[10][3])
        self.assertEqual((next_task["status"], next_task["assigned_tug"]), ("PLANNED", "T02"))

    def test_operator_assignment_and_automatic_expiry_are_atomic(self):
        audit = Mock()
        model = DispatchShadow(lambda _: {"selected_tug": "T01", "ranked": [], "ineligible": {}})
        replay = CloudReplay(self.store, self.routes, dispatch_shadow=model, dispatch_audit=audit, operator_window=10)
        first = self.events[0][3]
        self.assertIsNone(replay.receive("flight", first)["assigned_tug"])
        replay.retry_faulted_tasks()
        self.assertIsNone(replay.receive("flight", first)["assigned_tug"])
        self.assertEqual(len(replay.operator_dispatch("TASK001")["eligible"]), 3)
        actor = {"name": "operator@trolvyn.test", "sub": "operator-id"}
        self.assertEqual(replay.operator_dispatch("TASK001", "assign", "T02", actor=actor)["assigned_tug"], "T02")
        self.assertEqual(audit.put.call_args.args[0]["assignment_source"], "operator")
        self.assertEqual(audit.put.call_args.args[0]["assigned_by"], actor["name"])
        second = self.events[10][3]
        self.assertIsNone(replay.receive("flight", second)["assigned_tug"])
        self.assertNotIn("T02", [row["tug_id"] for row in replay.operator_dispatch("TASK002")["eligible"]])
        with self.assertRaisesRegex(ValueError, "no longer eligible"):
            replay.operator_dispatch("TASK002", "assign", "T02")
        planned = next(row for row in self.replay.snapshot()["traces"]
                       if row["to"] == "Tasks" and row["task_id"] == "TASK002")
        deadline = datetime.fromisoformat(planned["payload"]["operator_until"])
        self.assertEqual(deadline - datetime.fromisoformat(planned["ts"]), timedelta(seconds=10))
        with patch("backend.live.now", return_value=(deadline - timedelta(milliseconds=1)).isoformat()):
            replay.retry_faulted_tasks()
            self.assertIsNone(replay.receive("flight", second)["assigned_tug"])
        with patch("backend.live.now", return_value=deadline.isoformat()):
            replay.retry_faulted_tasks()
        self.assertEqual(replay.receive("flight", second)["assigned_tug"], "T01")
        self.assertEqual(audit.put.call_args.args[0]["assignment_source"], "model")
        with self.assertRaisesRegex(ValueError, "no longer waiting"):
            replay.operator_dispatch("TASK002", "assign", "T03")
        third = self.events[20][3]
        replay.receive("flight", third)
        model.scorer = lambda _: {"selected_tug": None, "ranked": [], "ineligible": {}}
        self.assertEqual(replay.operator_dispatch("TASK003", "auto")["status"], "QUEUED")
        self.assertIsNone(replay.receive("flight", third)["assigned_tug"])
        with self.assertRaisesRegex(ValueError, "manual assignment window has closed"):
            replay.operator_dispatch("TASK003", "assign", "T03")
        model.scorer = lambda _: {"selected_tug": "T03", "ranked": [], "ineligible": {}}
        replay.retry_faulted_tasks()
        self.assertEqual(replay.receive("flight", third)["assigned_tug"], "T03")

    def test_operator_endpoint_requires_same_origin_session_for_updates(self):
        model = DispatchShadow(lambda _: {"selected_tug": "T01", "ranked": [], "ineligible": {}})
        replay = CloudReplay(self.store, self.routes, dispatch_shadow=model, dispatch_audit=Mock(), operator_window=10)
        replay.receive("flight", self.events[0][3])
        site = "https://dashboard.example"
        auth = Mock(config={"site": site})
        auth.session_expiry.side_effect = lambda cookie: bool(cookie)
        auth.session_actor.side_effect = lambda cookie: {"sub": "operator-id", "name": "operator@example.test"} if cookie == "operator" else None
        auth.is_admin.side_effect = lambda cookie: cookie == "admin"
        dispatch_audit = Mock()
        dispatch_audit.page.return_value = {"records": [{"task_id": "TASK001"}], "next_before": None}
        server = create_server(("127.0.0.1", 0), self.store, self.routes, "fixture", replay,
                               cloud=True, dashboard_auth=auth, dispatch_audit=dispatch_audit)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/dispatch?task=TASK001"
        body = b'{"action":"assign","value":"T02"}'
        headers = {"Cookie": "operator", "Origin": site, "Content-Type": "application/json"}
        for override, status in (({"Cookie": ""}, 401), ({"Origin": "https://other.example"}, 403)):
            with self.assertRaises(HTTPError) as rejected:
                urlopen(Request(url, data=body, headers={**headers, **override}), timeout=5)
            self.assertEqual(rejected.exception.code, status)
            rejected.exception.close()
        with urlopen(Request(url, headers={"Cookie": "operator"}), timeout=5) as response:
            self.assertEqual(len(json.load(response)["eligible"]), 3)
        obsolete = b'{"action":"cancel","value":"test"}'
        with self.assertRaises(HTTPError) as rejected:
            urlopen(Request(url, data=obsolete, headers=headers), timeout=5)
        self.assertEqual(rejected.exception.code, 400)
        rejected.exception.close()
        with urlopen(Request(url, data=body, headers=headers), timeout=5) as response:
            self.assertEqual(json.load(response)["assigned_tug"], "T02")

        obstacle = read_rows(ROOT / "data" / "tug.csv", TUG_FIELDS)[0]
        obstacle.update(tug_id="T02", state="BLOCKED", obstacle_mm="100", alert_code="OBSTACLE")
        packet = csv_packet(list(obstacle), obstacle).decode()
        self.store.apply(lambda tx: ingest_iot(envelope(packet, tug_id="T02"), tx))
        alert = next(entry for entry in self.store.traces_after(0) if entry["to"] == "Alerts")
        alert_url = f"http://127.0.0.1:{server.server_port}/api/alerts/acknowledge"
        data = {"seq": alert["seq"], "trace_id": alert["trace_id"]}
        with self.assertRaises(HTTPError) as unidentified:
            urlopen(Request(alert_url, data=json.dumps(data).encode(), headers={**headers, "Cookie": "legacy"}), timeout=5)
        self.assertEqual(unidentified.exception.code, 401)
        unidentified.exception.close()
        wrong = json.dumps({**data, "trace_id": "stale"}).encode()
        with self.assertRaises(HTTPError) as rejected:
            urlopen(Request(alert_url, data=wrong, headers=headers), timeout=5)
        self.assertEqual(rejected.exception.code, 409)
        rejected.exception.close()
        acknowledgments = []
        for _ in range(2):
            spoofed = {**data, "acknowledged_by": "spoof@example.test"}
            with urlopen(Request(alert_url, data=json.dumps(spoofed).encode(), headers=headers), timeout=5) as response:
                receipt = json.load(response)
                acknowledgments.append(receipt["acknowledged_at"])
                self.assertEqual(receipt["acknowledged_by"], "operator@example.test")
        self.assertEqual(acknowledgments[0], acknowledgments[1])
        traces = self.store.traces_after(0)
        self.assertEqual(sum(row["to"] == "Alert acknowledgment" for row in traces), 1)
        tx = Transaction(self.store, self.store.head())
        self.assertEqual(tx.records("Alerts")[0]["acknowledged_at"], acknowledgments[0])
        self.assertEqual(tx.records("Alerts")[0]["acknowledged_by_id"], "operator-id")
        self.assertEqual(tx.get("Tasks", ("TASK001",))["status"], "BLOCKED")
        audit_url = f"http://127.0.0.1:{server.server_port}/api/admin/dispatch-audit"
        with urlopen(Request(audit_url, headers={"Cookie": "admin"}), timeout=5) as response:
            self.assertEqual(json.load(response)["records"][0]["acknowledgments"], [
                {"at": acknowledgments[0], "operator": "operator@example.test", "code": "OBSTACLE"},
            ])
