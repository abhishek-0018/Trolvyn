"""Receive timed TROLVYN CSV messages over HTTP."""

import argparse
import csv
import json
import os
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

from backend.dashboard_auth import CognitoMembers, DashboardAuth, SESSION, STATE
from backend.dynamo import DynamoStore, Transaction, WriteConflict
from backend.live import CloudReplay, LiveReplay
from backend.replay import MemoryStore, now, parse_tug_row
from scripts.validate_csv import ValidationError


ROOT = Path(__file__).resolve().parents[1]
EVENT_PATHS = {"flight": "/api/flights", "tug": "/api/telemetry"}
MAX_ROW_BYTES = 8192



def create_server(address, store, routes_csv, token=None, replay=None, *, cloud=False, dashboard_auth=None,
                  iot_client=None, dispatch_audit=None, members=None, physical_demo=None):
    replay = replay or LiveReplay(store, routes_csv)
    if cloud and not token:
        raise ValueError("Cloud ingestion requires a bearer token")

    class Handler(BaseHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            self.log_message('"%s %s %s" %s %s', self.command, urlsplit(self.path).path,
                             self.request_version, str(code), str(size))

        def reply(self, status_code, *, cookies=(), **result):
            body = json.dumps({"mode": "SIMULATED", **result}).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            target = urlsplit(self.path)
            path = target.path
            cookie = self.headers.get("Cookie")
            if path == "/health":
                self.reply(200, status="ok")
            elif path == "/api/physical":
                self.manage_physical()
            elif dashboard_auth and path in {"/auth/session", "/auth/admin-session"}:
                status = 401 if not dashboard_auth.session_expiry(cookie) else 204
                if status == 204 and path == "/auth/admin-session" and not dashboard_auth.is_admin(cookie):
                    status = 403
                self.send_response(status)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif dashboard_auth and path == "/auth/config":
                config = dashboard_auth.config
                self.reply(200, client_id=config["client_id"],
                           endpoint=config["token_issuer"].rsplit("/", 1)[0])
            elif dashboard_auth and path == "/auth/login":
                location, state_cookie = dashboard_auth.login()
                self.redirect(location, state_cookie)
            elif dashboard_auth and path == "/auth/callback":
                session = dashboard_auth.complete(cookie, target.query)
                if session is None:
                    self.reply(400, error="Sign-in could not be completed. Reopen the dashboard to retry.")
                else:
                    destination = "/admin" if dashboard_auth.is_admin(session.split(";", 1)[0]) else "/"
                    self.redirect(destination, session, dashboard_auth.cookie(STATE, "", 0))
            elif path == "/api/admin/members":
                self.manage_members()
            elif path == "/api/admin/dispatch-audit":
                self.read_dispatch_audit(cookie, target.query)
            elif path == "/api/dispatch":
                self.manage_dispatch(target.query)
            elif path == "/api/traces":
                if dashboard_auth and not dashboard_auth.session_expiry(cookie):
                    self.reply(401, error="Dashboard sign-in required")
                else:
                    self.reply(200, **replay.snapshot())
            else:
                self.reply(404, error="Unknown endpoint")

        def read_dispatch_audit(self, cookie, query):
            from urllib.parse import parse_qs

            if not dashboard_auth or not dispatch_audit:
                self.reply(404, error="Dispatch audit unavailable")
                return
            if not dashboard_auth.session_expiry(cookie):
                self.reply(401, error="Dashboard sign-in required")
                return
            if not dashboard_auth.is_admin(cookie):
                self.reply(403, error="Admin access required")
                return
            options = parse_qs(query)
            before = options.get("before", [None])[0]
            if before and len(before) > 100:
                self.reply(400, error="Invalid audit cursor")
                return
            try:
                head, generation, resetting = store.state()
                if options.get("state") == ["1"]:
                    self.reply(200, generation=generation, resetting=resetting)
                    return
                result = {"records": [], "next_before": None} if resetting else dispatch_audit.page(before)
                if result["records"]:
                    by_task = {row["task_id"]: [] for row in result["records"]}
                    for alert in Transaction(store, head, generation).records("Alerts"):
                        task_id = alert.get("task_id")
                        if task_id in by_task and alert.get("acknowledged_at"):
                            by_task[task_id].append({
                                "code": alert["detected_alert_code"], "at": alert["acknowledged_at"],
                                "operator": alert.get("acknowledged_by"),
                            })
                    for row in result["records"]:
                        row["acknowledgments"] = sorted(by_task[row["task_id"]], key=lambda item: item["at"], reverse=True)
                _, confirmed, resetting = store.state()
                if generation != confirmed or resetting:
                    result = {"records": [], "next_before": None}
            except Exception as error:
                print(json.dumps({"mode": "SIMULATED", "event": "dispatch_audit_read_failed",
                                  "error_type": type(error).__name__}), flush=True)
                self.reply(503, error="Unable to read dispatch audit")
                return
            self.reply(200, **result, generation=confirmed, resetting=resetting)

        def redirect(self, location, *cookies):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def do_POST(self):
            target = urlsplit(self.path)
            if target.path == "/api/physical":
                self.manage_physical(write=True)
                return
            if dashboard_auth and target.path == "/auth/signin":
                if self.headers.get("Origin") != dashboard_auth.config["site"]:
                    self.reply(403, error="Sign in from the TROLVYN application.")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 16384 or self.headers.get_content_type() != "application/json":
                        raise ValueError
                    self.connection.settimeout(5)
                    id_token = json.loads(self.rfile.read(length))["id_token"]
                    if not isinstance(id_token, str) or not id_token:
                        raise ValueError
                except (ValueError, KeyError, TypeError, TimeoutError):
                    self.reply(400, error="Sign-in could not be completed. Try again.")
                    return
                identity = dashboard_auth.verified_identity(id_token)
                if not identity:
                    self.reply(401, error="Sign-in could not be completed. Try again.")
                    return
                duration = dashboard_auth.identity_duration(identity)
                if not duration or (dashboard_auth.active_user and not dashboard_auth.active_user(identity["sub"])):
                    self.reply(401, error="Sign-in could not be completed. Try again.")
                    return
                session = dashboard_auth.issue_session(identity, duration)
                destination = "/admin" if dashboard_auth.is_admin(session.split(";", 1)[0]) else "/"
                self.reply(200, cookies=(session,), destination=destination)
                return
            if dashboard_auth and target.path == "/auth/logout":
                from urllib.parse import urlencode

                config = dashboard_auth.config
                if self.headers.get("Origin") != config["site"]:
                    self.reply(403, error="Sign out from the dashboard")
                    return
                query = urlencode({"client_id": config["client_id"], "logout_uri": config["site"] + "/signin"})
                self.redirect(config["issuer"] + "/logout?" + query, dashboard_auth.cookie(SESSION, "", 0))
                return
            if target.path == "/api/admin/members":
                self.manage_members(write=True)
                return
            if target.path == "/api/dispatch":
                self.manage_dispatch(target.query, write=True)
                return
            if target.path == "/api/alerts/acknowledge":
                self.acknowledge_alert()
                return
            if self.path == "/api/reset":
                self.reset_demo()
                return
            is_demo = self.path == "/api/demo"
            cloud_tug = cloud and self.path == EVENT_PATHS["tug"] and iot_client is not None
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.reply(411, error="Content-Length is required")
                return
            maximum = 65536 if is_demo else MAX_ROW_BYTES
            if size < (0 if is_demo else 1) or size > maximum:
                self.reply(413, error="CSV payload size is outside the allowed range")
                return
            self.connection.settimeout(5)
            try:
                body = self.rfile.read(size)
                if len(body) != size:
                    self.reply(400, error="Incomplete request body")
                    return
                if (cloud and self.path != EVENT_PATHS["flight"] and not cloud_tug) or (
                    self.path not in EVENT_PATHS.values() and not is_demo
                ):
                    self.reply(404, error="Unknown endpoint")
                    return
                authorization = self.headers.get("Authorization", "").encode("utf-8")
                if token and not compare_digest(authorization, f"Bearer {token}".encode("utf-8")):
                    self.reply(401, error="Invalid replay token")
                    return
                if self.headers.get_content_type() != "text/csv" and not (is_demo and not body):
                    self.reply(415, error="Expected text/csv")
                    return
                payload = body.decode("utf-8-sig")
                if is_demo:
                    replay.start_demo(payload if body else None)
                    self.reply(202, accepted=True)
                elif cloud_tug:
                    self.publish_telemetry(payload)
                else:
                    kind = "flight" if self.path == EVENT_PATHS["flight"] else "tug"
                    options = {"timed_demo": self.headers.get("X-Trolvyn-Replay") == "mid-return"} if cloud else {}
                    self.reply(200, accepted=True, **replay.receive(kind, payload, **options))
            except (UnicodeError, csv.Error, ValidationError) as error:
                self.reply(400, error=str(error))
            except TimeoutError:
                self.reply(408, error="Timed out reading the request body")
            except WriteConflict:
                self.reply(503, error="Another request is committing. Retry this row.")

        def manage_physical(self, *, write=False):
            from botocore.exceptions import BotoCoreError, ClientError

            if not physical_demo or not dashboard_auth:
                return self.reply(404, error="Physical demo unavailable.")
            cookie = self.headers.get("Cookie")
            member = dashboard_auth.session_expiry(cookie)
            bearer = bool(token) and compare_digest(
                self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
            )
            if not member and not bearer:
                return self.reply(401, error="Sign in or supply the replay token.")
            if write and not bearer and self.headers.get("Origin") != dashboard_auth.config["site"]:
                return self.reply(403, error="Use the dashboard to control the tug.")
            try:
                if not write:
                    return self.reply(200, **physical_demo.update(lambda run: run.snapshot()))
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 2048 or self.headers.get_content_type() != "application/json":
                    raise ValueError("Invalid physical demo request.")
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(size))
                action = body["action"]
                if action == "prepare" and bearer:
                    from scripts.validate_csv import FLIGHT_COLUMNS, validate_flights

                    flight = body["flight"]
                    if (not isinstance(flight, dict) or set(flight) != set(FLIGHT_COLUMNS)
                            or not all(isinstance(value, str) for value in flight.values())
                            or tuple(flight[key] for key in ("operation", "collection", "stand", "uld_ready"))
                            != ("DEPARTURE", "BHS03", "A2", "true")
                            or not flight["flight_id"].startswith("LABFL")):
                        raise ValueError("Use a ready BHS03 to A2 departure with a LABFL flight ID.")
                    validate_flights([("physical flight", flight)], "physical flight", partial=True, physical=True)
                    return self.reply(200, task_id=physical_demo.prepare(flight))
                if action == "launch" and bearer:
                    physical_demo.launch(body["task_id"])
                elif action in {"cancel", "resume", "reset"} and member:
                    physical_demo.control(action, body["task_id"])
                elif action == "acknowledge" and member:
                    actor = dashboard_auth.session_actor(cookie)
                    if not actor:
                        return self.reply(401, error="Sign in again to acknowledge alerts.")
                    return self.reply(200, **physical_demo.acknowledge(body["task_id"], body["seq"], actor))
                else:
                    return self.reply(403, error="Use the hardware sender to assign or the dashboard to control.")
                self.reply(200, accepted=True)
            except (ValueError, TypeError, KeyError, TimeoutError) as error:
                self.reply(409, error=str(error))
            except (BotoCoreError, ClientError):
                self.reply(503, error="Cloud request could not be confirmed. Check the task before retrying.")

        def manage_dispatch(self, query, *, write=False):
            from urllib.parse import parse_qs

            if not cloud or not dashboard_auth or not replay.operator_window:
                self.reply(404, error="Operator dispatch is unavailable")
                return
            cookie = self.headers.get("Cookie")
            if not dashboard_auth.session_expiry(cookie):
                self.reply(401, error="Dashboard sign-in required")
                return
            if write and self.headers.get("Origin") != dashboard_auth.config["site"]:
                self.reply(403, error="Assignment must originate from the dashboard")
                return
            task_id = parse_qs(query).get("task", [""])[0]
            action = value = None
            try:
                if write:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= size <= 1024 or self.headers.get_content_type() != "application/json":
                        raise ValueError
                    self.connection.settimeout(5)
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        raise ValueError
                    action = payload.get("action")
                    value = payload.get("value")
                    if action not in ("assign", "auto") or (action == "assign" and value not in ("T01", "T02", "T03")):
                        raise ValueError
                actor = dashboard_auth.session_actor(cookie) if action == "assign" else None
                self.reply(200, **replay.operator_dispatch(task_id, action, value if action == "assign" else None,
                                                          actor=actor))
            except ValidationError as error:
                self.reply(409, error=str(error))
            except (ValueError, TypeError, TimeoutError):
                self.reply(400, error="Invalid dispatch request")
            except WriteConflict:
                self.reply(409, error="The fleet changed. Refresh the available tugs and try again.")

        def manage_members(self, *, write=False):
            from botocore.exceptions import BotoCoreError, ClientError

            if not members or not dashboard_auth:
                self.reply(404, error="Member management unavailable")
                return
            cookie = self.headers.get("Cookie")
            if not dashboard_auth.session_expiry(cookie):
                self.reply(401, error="Dashboard sign-in required")
                return
            if not dashboard_auth.is_admin(cookie) or (write and self.headers.get("Origin") != dashboard_auth.config["site"]):
                self.reply(403, error="Admin access from the dashboard is required")
                return
            try:
                if not write:
                    self.reply(200, members=members.list())
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 1024 or self.headers.get_content_type() != "application/json":
                    raise ValueError("Invalid member request")
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("Invalid member request")
                if body.get("action") == "add":
                    self.reply(201, **members.add(body.get("email")))
                elif body.get("action") == "remove":
                    members.remove(body.get("username"))
                    self.reply(200, removed=True)
                else:
                    raise ValueError("Invalid member action")
            except (ValueError, TimeoutError) as error:
                self.reply(400, error=str(error))
            except ClientError as error:
                if error.response["Error"]["Code"] == "UsernameExistsException":
                    self.reply(409, error="A member already uses that email.")
                else:
                    self.reply(503, error="Unable to update Cognito members.")
            except BotoCoreError:
                self.reply(503, error="Unable to reach Cognito.")

        def acknowledge_alert(self):
            from botocore.exceptions import BotoCoreError, ClientError

            if not cloud or not dashboard_auth:
                self.reply(404, error="Alert acknowledgment is unavailable")
                return
            cookie = self.headers.get("Cookie")
            if not dashboard_auth.session_expiry(cookie):
                self.reply(401, error="Dashboard sign-in required")
                return
            if self.headers.get("Origin") != dashboard_auth.config["site"]:
                self.reply(403, error="Acknowledgment must originate from the dashboard")
                return
            actor = dashboard_auth.session_actor(cookie)
            if not actor:
                self.reply(401, error="Sign in again so the acknowledgment can be attributed to your account.")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 1024 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError
                sequence, trace_id = body.get("seq"), body.get("trace_id")
                if type(sequence) is not int or not 1 <= sequence <= 2**53 - 1 or not isinstance(trace_id, str) or not 1 <= len(trace_id) <= 100:
                    raise ValueError
                self.reply(200, **replay.acknowledge_alert(sequence, trace_id, actor))
            except ValidationError as error:
                self.reply(409, error=str(error))
            except (ValueError, TypeError, TimeoutError):
                self.reply(400, error="Invalid alert acknowledgment")
            except WriteConflict:
                self.reply(409, error="The demo changed. Refresh the alert and try again.")
            except (BotoCoreError, ClientError):
                self.reply(503, error="Unable to save the acknowledgment. Try again.")

        def reset_demo(self):
            if not cloud or not dashboard_auth:
                self.reply(404, error="Unknown endpoint")
                return
            cookie = self.headers.get("Cookie")
            if not dashboard_auth.session_expiry(cookie):
                self.reply(401, error="Dashboard sign-in required")
                return
            if not dashboard_auth.is_admin(cookie):
                self.reply(403, error="Admin access required")
                return
            if self.headers.get("Origin") != dashboard_auth.config["site"]:
                self.reply(403, error="Reset must originate from the dashboard")
                return
            authorization = self.headers.get("Authorization", "").encode("utf-8")
            if not compare_digest(authorization, f"Bearer {token}".encode("utf-8")):
                self.reply(401, error="Invalid replay token")
                return
            from botocore.exceptions import BotoCoreError, ClientError

            try:
                if physical_demo:
                    physical_demo.begin_reset()
                store.reset(clear_audit=dispatch_audit.clear if dispatch_audit else None)
                if physical_demo:
                    physical_demo.finish_reset()
            except ValueError as error:
                self.reply(409, error=str(error))
                return
            except (BotoCoreError, ClientError, WriteConflict):
                self.reply(503, error="Reset did not finish. Retry reset before starting a replay.")
                return
            self.reply(200, reset=True)

        def publish_telemetry(self, payload):
            from botocore.exceptions import BotoCoreError, ClientError

            received_at = now()
            row = parse_tug_row(payload)
            topic = f"trolvyn/{row['tug_id']}/data"
            qos = 1 if row["alert_code"] else 0
            request_id = str(uuid4())
            details = {"mode": "SIMULATED", "request_id": request_id, "topic": topic,
                       "received_at": received_at, "task_id": row["task_id"], "case_id": row["case_id"],
                       "sample_timestamp": row["ts"], "state": row["state"], "qos": qos}
            try:
                iot_client.publish(topic=topic, qos=qos, retain=False, payload=payload.encode("utf-8"))
            except (BotoCoreError, ClientError) as error:
                print(json.dumps({**details, "event": "tug_publish_failed",
                                  "error_type": type(error).__name__}), flush=True)
                self.reply(503, error="IoT Core publish failed. Retry this row.", request_id=request_id)
                return
            print(json.dumps({**details, "event": "tug_published"}), flush=True)
            self.reply(202, accepted=True, request_id=request_id, topic=topic, qos=qos)

    # Process incoming rows serially so planning and telemetry updates share one order.
    return HTTPServer(address, Handler)


def main():
    from websockets.sync.server import serve

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--ws-port", type=int, default=8001)
    parser.add_argument("--shadow-model", type=Path, default=os.environ.get("TROLVYN_SHADOW_MODEL"),
                        help="Trusted dispatch model bundle for task assignment in cloud mode")
    args = parser.parse_args()
    routes = (ROOT / "routes.csv").read_text(encoding="utf-8-sig")
    cloud = os.environ.get("TROLVYN_STORAGE") == "dynamodb"
    store = DynamoStore.from_environment() if cloud else MemoryStore()
    shadow = None
    dispatch_audit = None
    if args.shadow_model:
        from backend.dispatch_shadow import DispatchShadow

        try:
            shadow = DispatchShadow.load(args.shadow_model)
        except Exception as error:
            if not cloud:
                raise
            print(json.dumps({"mode": "SIMULATED", "event": "dispatch_model_unavailable",
                              "error_type": type(error).__name__}), flush=True)
    if cloud and os.environ.get("TROLVYN_DISPATCH_AUDIT_TABLE"):
        from backend.dispatch_audit import DynamoDispatchAudit

        dispatch_audit = DynamoDispatchAudit(store.client, os.environ["TROLVYN_DISPATCH_AUDIT_TABLE"])
    if cloud and shadow and not dispatch_audit:
        parser.error("Cloud shadow scoring requires TROLVYN_DISPATCH_AUDIT_TABLE")
    replay = (CloudReplay(store, routes, dispatch_shadow=shadow, dispatch_audit=dispatch_audit,
                          operator_window=10 if dispatch_audit else 0) if cloud
              else LiveReplay(store, routes, dispatch_shadow=shadow))
    token = os.environ.get("TROLVYN_REPLAY_TOKEN")
    dashboard_auth = None
    members = None
    iot_client = None
    physical_demo = None
    if cloud:
        import boto3
        from botocore.config import Config

        ssm = boto3.client("ssm")
        parameter = ssm.get_parameter(
            Name=os.environ["TROLVYN_TOKEN_PARAMETER"], WithDecryption=True)["Parameter"]
        if parameter["Type"] != "SecureString" or not parameter["Value"].strip():
            raise ValueError("Flight token must be a nonempty SSM SecureString")
        token = parameter["Value"]
        iot_client = boto3.client("iot-data", endpoint_url=f"https://{os.environ['TROLVYN_IOT_ENDPOINT']}",
                                  config=Config(connect_timeout=2, read_timeout=4,
                                                retries={"total_max_attempts": 1}))
        origin_secret = boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["TROLVYN_ORIGIN_SECRET_ARN"])["SecretString"]
        if pool := os.environ.get("TROLVYN_USER_POOL_ID"):
            members = CognitoMembers(
                boto3.client("cognito-idp", config=Config(connect_timeout=2, read_timeout=4,
                                                          retries={"total_max_attempts": 1})),
                pool, os.environ["TROLVYN_ADMIN_GROUP"],
            )
        dashboard_auth = DashboardAuth(lambda: json.loads(ssm.get_parameter(
            Name=os.environ["TROLVYN_AUTH_PARAMETER"])["Parameter"]["Value"]), origin_secret,
            members.enabled if members else None)
        if table := os.environ.get("TROLVYN_PHYSICAL_TABLE"):
            from backend.physical_demo import CloudPhysicalDemo, PREFIX

            def publish_physical(command):
                iot_client.publish(topic=PREFIX + "/commands", payload=json.dumps(command),
                                   qos=1, retain=False)

            physical_demo = CloudPhysicalDemo(store.client, table, publish_physical)

    def stream(socket):
        expires = dashboard_auth.session_expiry(socket.request.headers.get("Cookie")) if dashboard_auth else None
        if dashboard_auth and not expires:
            socket.close(1008, "Dashboard sign-in required")
            return
        replay.stream(socket, expires_at=expires, authorize=(
            lambda: dashboard_auth.session_expiry(socket.request.headers.get("Cookie"))
        ) if members else None)

    stop = Event()

    def retry_faulted():
        from botocore.exceptions import BotoCoreError, ClientError

        while not stop.wait(1):
            try:
                replay.retry_faulted_tasks()
            except (BotoCoreError, ClientError, WriteConflict) as error:
                print(json.dumps({"mode": "SIMULATED", "event": "fault_retry_check_failed",
                                  "trace_id": str(uuid4()), "error_type": type(error).__name__}), flush=True)

    with serve(stream, args.host, args.ws_port) as websocket:
        Thread(target=websocket.serve_forever, daemon=True).start()
        with create_server((args.host, args.port), store, routes,
                           token=token, replay=replay,
                           cloud=cloud, dashboard_auth=dashboard_auth, iot_client=iot_client,
                           dispatch_audit=dispatch_audit, members=members, physical_demo=physical_demo) as server:
            print(f"SIMULATED HTTP on {args.host}:{server.server_port}, WebSocket on "
                  f"{args.host}:{args.ws_port}/live", flush=True)
            if cloud and dispatch_audit:
                Thread(target=retry_faulted, daemon=True).start()
            try:
                server.serve_forever()
            finally:
                stop.set()


if __name__ == "__main__":
    main()
