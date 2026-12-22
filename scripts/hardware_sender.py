"""Start the fixed straight-route hardware demonstration through the cloud CFMS."""

import argparse
import csv
import json
import os
import time
from getpass import getpass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default="https://dk3no3levtj8b.cloudfront.net")
    parser.add_argument("--flights", type=Path, default=Path("data/flights.csv"))
    parser.add_argument("--flight-id", help="Select one flight from the CSV; defaults to the first eligible row")
    args = parser.parse_args()
    site = urlsplit(args.site)
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.query or site.fragment or site.path not in {"", "/"}):
        parser.error("--site must be the HTTPS dashboard origin")
    with args.flights.open(newline="", encoding="utf-8-sig") as file:
        flights = csv.DictReader(file)
        required = {"case_id", "flight_id", "operation", "etd", "stand", "collection",
                    "uld_id", "uld_uid", "priority", "uld_ready"}
        missing = required.difference(flights.fieldnames or ())
        if missing:
            parser.error(f"{args.flights}: missing CSV columns: {', '.join(sorted(missing))}")
        flight = next((row for row in flights if
                       (args.flight_id is None or row["flight_id"] == args.flight_id)
                       and (row["case_id"], row["operation"], row["collection"], row["stand"], row["uld_ready"])
                       == ("NORMAL", "DEPARTURE", "BHS01", "A1", "true")), None)
    if not flight:
        parser.error("no matching flight for a ready NORMAL departure from BHS01 to A1")
    token = os.getenv("TROLVYN_REPLAY_TOKEN") or getpass("Paste the replay API token: ")
    opener = build_opener(NoRedirect())
    url = args.site.rstrip("/") + "/api/physical"

    def request(body=None):
        req = Request(url, json.dumps(body).encode() if body is not None else None,
                      {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        attempts = 3 if body is None else 1
        for attempt in range(attempts):
            try:
                with opener.open(req, timeout=4 if body is None else 10) as response:
                    return json.load(response)
            except HTTPError as error:
                with error:
                    try:
                        reason = json.load(error).get("error")
                    except ValueError:
                        reason = None
                if error.code not in {429, 502, 503, 504} or attempt + 1 == attempts:
                    raise SystemExit(reason or f"Hardware API returned HTTP {error.code}") from None
            except (URLError, OSError) as error:
                if body is not None:
                    raise SystemExit(
                        "The connection dropped during the " + body["action"] + " request. "
                        "Check Tasks Overview before running the sender again. "
                        "The request was not retried."
                    ) from None
                if attempt + 1 == attempts:
                    raise SystemExit(f"Could not read T04 readiness after {attempts} attempts: {error}") from None
            print("Readiness connection interrupted. Retrying the status check.", flush=True)
            time.sleep(0.5 * (attempt + 1))

    task_id = request({"action": "prepare", "flight": flight})["task_id"]
    print("Waiting for the tug to confirm readiness. Keep the test route clear.", flush=True)
    for _ in range(12):
        task = request()["task"]
        if not task or task["id"] != task_id or task["cancel_pending"]:
            raise SystemExit("The readiness check is no longer active.")
        if task["event"] == "READY_TO_START":
            request({"action": "launch", "task_id": task_id})
            print("Task assigned. Watch or cancel it at " + args.site.rstrip("/") + "/tracking?task=" + task_id)
            return
        if task["status"].startswith("Start refused"):
            raise SystemExit(task["status"])
        time.sleep(1)
    raise SystemExit("The tug did not confirm readiness. Check the board and MQTT connection.")


if __name__ == "__main__":
    main()
