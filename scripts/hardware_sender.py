"""Start the fixed straight-route hardware demonstration through the cloud CFMS."""

import argparse
import csv
import json
import os
import time
from getpass import getpass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default="https://dk3no3levtj8b.cloudfront.net")
    parser.add_argument("--flights", type=Path, required=True)
    args = parser.parse_args()
    site = urlsplit(args.site)
    if (site.scheme != "https" or not site.hostname or site.username or site.password
            or site.query or site.fragment or site.path not in {"", "/"}):
        parser.error("--site must be the HTTPS dashboard origin")
    with args.flights.open(newline="", encoding="utf-8-sig") as file:
        flight = next((row for row in csv.DictReader(file) if
                       (row["case_id"], row["operation"], row["collection"], row["stand"], row["uld_ready"])
                       == ("NORMAL", "DEPARTURE", "BHS01", "A1", "true")), None)
    if not flight:
        parser.error("the CSV needs a ready NORMAL departure from BHS01 to A1")
    token = os.getenv("TROLVYN_REPLAY_TOKEN") or getpass("Paste the replay API token: ")
    opener = build_opener(NoRedirect())
    url = args.site.rstrip("/") + "/api/physical"

    def request(body=None):
        req = Request(url, json.dumps(body).encode() if body is not None else None,
                      {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with opener.open(req, timeout=10) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                reason = json.load(error).get("error")
            except ValueError:
                reason = None
            raise SystemExit(reason or f"Hardware API returned HTTP {error.code}") from None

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
