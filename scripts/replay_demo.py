"""Send the timed TROLVYN demo to an HTTP receiver or run it locally."""

import argparse
import csv
import json
import os
from io import StringIO
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from scripts.validate_csv import FLIGHT_COLUMNS, TUG_COLUMNS, read_rows, validate_flights, validate_tug


ROOT = Path(__file__).resolve().parents[1]


def row_message(columns, row):
    stream = StringIO(newline="")
    csv.writer(stream).writerows((columns, [row[column] for column in columns]))
    return stream.getvalue()


def demo_events(data_dir, flights=None):
    flights_path = data_dir / "flights.csv"
    tug_path = data_dir / "tug.csv"
    if flights is None:
        flights = read_rows(flights_path, FLIGHT_COLUMNS)
    tug = read_rows(tug_path, TUG_COLUMNS)
    validate_tug(tug, tug_path, validate_flights(flights, flights_path))
    for index, ((_, flight), (_, sample)) in enumerate(zip(flights, tug, strict=True)):
        yield 4 * index + 1, "flight", flight["uld_id"], row_message(FLIGHT_COLUMNS, flight)
        yield 4 * index + 3, "tug", sample["task_id"], row_message(list(sample), sample)


def send_on_schedule(events, send, *, clock=monotonic, wait=sleep, output=print):
    start = clock()
    for offset, kind, identifier, payload in events:
        delay = start + offset - clock()
        if delay > 0:
            wait(delay)
        send(kind, payload)
        output(f"SIMULATED +{offset:02d}s {kind} {identifier}")


def replay_events(data_dir, send, **timing):
    send_on_schedule(list(demo_events(data_dir)), send, **timing)


def run_demo(store, data_dir, routes_csv, **timing):
    from backend.replay import apply_telemetry, ingest_flight_row

    def receive(kind, payload):
        if kind == "flight":
            ingest_flight_row(store, payload, routes_csv)
        else:
            apply_telemetry(store, payload)

    replay_events(data_dir, receive, **timing)


def http_sender(base_url, token=None, *, attempts=1):
    paths = {"flight": "/api/flights", "tug": "/api/telemetry"}
    headers = {"Content-Type": "text/csv; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def send(kind, payload):
        request = Request(base_url.rstrip("/") + paths[kind], data=payload.encode("utf-8"),
                          headers=headers, method="POST")
        for attempt in range(attempts):
            try:
                with urlopen(request, timeout=5) as response:
                    result = json.load(response)
                break
            except HTTPError as error:
                if error.code not in {429, 502, 503, 504} or attempt == attempts - 1:
                    raise
                error.close()
            except (URLError, OSError):
                if attempt == attempts - 1:
                    raise
            sleep(0.35 * (attempt + 1))
        if result.get("accepted") is not True:
            raise ValueError(f"Receiver did not accept the {kind} row")
        return result

    return send


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Base URL of the replay HTTP receiver")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    args = parser.parse_args()

    def output(line):
        print(line, flush=True)

    if args.url:
        try:
            replay_events(args.data_dir, http_sender(args.url, os.environ.get("TROLVYN_REPLAY_TOKEN")),
                          output=output)
        except (HTTPError, URLError, TimeoutError, ValueError) as error:
            parser.exit(1, f"SIMULATED replay stopped: {error}\n")
        print("SIMULATED replay complete.")
        return

    from backend.replay import MemoryStore

    store = MemoryStore()
    run_demo(
        store, args.data_dir, (ROOT / "routes.csv").read_text(encoding="utf-8-sig"), output=output,
    )
    print(f"SIMULATED replay complete: {len(store.records('Flights'))} flight rows, "
          f"{len(store.records('Telemetry'))} tug rows, {len(store.records('Tasks'))} tasks.")


if __name__ == "__main__":
    main()
