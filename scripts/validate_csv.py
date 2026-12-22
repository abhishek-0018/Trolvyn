"""Validate the TROLVYN demo fixtures without modifying them."""

import argparse
import csv
import re
from datetime import datetime
from pathlib import Path


FLIGHT_COLUMNS = "case_id flight_id operation etd stand collection uld_id uld_uid priority uld_ready".split()
TUG_COLUMNS = "case_id ts tug_id task_id state enc_l enc_r dist_mm obstacle_mm rfid_uid uld_match alert_code".split()
BATTERY_COLUMN = "battery_pct"
TUG_IDS = {"T01", "T02", "T03"}
DEMO_TASKS = {
    "NORMAL": ("TASK001", "ULD01"),
    "ULD_MISMATCH": ("TASK002", "ULD06"),
    "ULD_MISSING": ("TASK003", "ULD11"),
    "ENCODER_FAULT": ("TASK004", "ULD16"),
    "OBSTACLE": ("TASK005", "ULD21"),
    "FLEET_A1": ("TASK006", "ULD26"),
    "FLEET_A2": ("TASK007", "ULD34"),
    "ARRIVAL_A3": ("TASK008", "ULD42"),
}
ROW_COUNT = 49
TUG_ROTATION = ("T01", "T02", "T03")
CASE_TUGS = {case: TUG_ROTATION[index % len(TUG_ROTATION)] for index, case in enumerate(DEMO_TASKS)}
CHARGE_STATES = {"TO_CHARGE", "CHARGING", "TO_PARK", "PARKED"}
STATES = CHARGE_STATES | {
    "TO_PICKUP", "SCANNING", "TO_STAND", "TO_BHS", "BLOCKED",
    "UNLOADING", "DONE", "RETURNING", "FAULT",
}
ALERTS = {"", "ULD_MISMATCH", "ULD_MISSING", "ENCODER_L_FAULT", "OBSTACLE"}
BOOLEANS = {"true", "false"}


class ValidationError(ValueError):
    """An input file does not meet the demo contract."""


def require(condition, location, message):
    if not condition:
        raise ValidationError(f"{location}: {message}")


def read_rows(path, columns):
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.reader(source, strict=True)
            header = next(reader, None)
            require(header == columns or (columns == TUG_COLUMNS and header == [*columns, BATTERY_COLUMN]),
                    path, "unexpected CSV header")
            rows = []
            for values in reader:
                location = f"{path}:{reader.line_num}"
                require(len(values) == len(header), location, "wrong number of columns")
                rows.append((location, dict(zip(header, values))))
    except (OSError, UnicodeError, csv.Error) as error:
        raise ValidationError(f"{path}: {error}") from error
    require(len(rows) in {25, ROW_COUNT}, path, f"expected 25 or {ROW_COUNT} data rows, found {len(rows)}")
    return rows


def timestamp(value, location, field):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValidationError(f"{location}: {field} must be an ISO 8601 timestamp") from error
    require(parsed.utcoffset() is not None, location, f"{field} must include a UTC offset")
    return parsed


def validate_flights(rows, path, *, partial=False, physical=False):
    first_ulds = {}
    flight_ids = {}
    stands = {}
    operations = {}
    uld_ids = set()
    uld_uids = set()
    for location, row in rows:
        require(all(row.values()), location, "flight columns are required")
        case = row["case_id"]
        require(case in DEMO_TASKS, location, f"unknown case_id {case!r}")
        require(row["operation"] in {"DEPARTURE", "ARRIVAL"}, location, "invalid flight operation")
        require(row["operation"] == operations.setdefault(case, row["operation"]), location,
                "case has multiple operations")
        collection = "BHS03" if physical else "BHS01"
        require(row["stand"] in {"A1", "A2", "A3"} and row["collection"] == collection, location,
                f"expected collection {collection} and stand A1, A2 or A3")
        require(row["stand"] == stands.setdefault(case, row["stand"]), location,
                "case has multiple aircraft stands")
        require(row["priority"] in {"LOW", "MEDIUM", "HIGH"}, location, "invalid priority")
        require(row["uld_ready"] in BOOLEANS, location, "uld_ready must be true or false")
        timestamp(row["etd"], location, "etd")
        require(re.fullmatch(r"[0-9A-Fa-f]+", row["uld_uid"]), location, "uld_uid must be hexadecimal")
        uid = row["uld_uid"].upper()
        require(row["uld_id"] not in uld_ids, location, "duplicate uld_id")
        require(uid not in uld_uids, location, "duplicate uld_uid")
        uld_ids.add(row["uld_id"])
        uld_uids.add(uid)
        flight_id = flight_ids.setdefault(case, row["flight_id"])
        require(row["flight_id"] == flight_id, location, "case has multiple flight IDs")
        if case not in first_ulds:
            expected_uld = DEMO_TASKS[case][1]
            if not physical:
                require(row["uld_id"] == expected_uld, location, f"first ULD for {case} must be {expected_uld}")
            first_ulds[case] = uid
    expected_cases = list(DEMO_TASKS)
    if partial:
        expected_cases = expected_cases[:len(first_ulds)]
    elif len(rows) == 25:
        expected_cases = expected_cases[:5]
    require(list(first_ulds) == expected_cases, path, "missing cases or incorrect case order")
    return first_ulds


def battery_level(row, location):
    value = row.get(BATTERY_COLUMN, "")
    if value == "":
        require(row["state"] not in CHARGE_STATES, location, "charging states require battery_pct")
        return None
    require(re.fullmatch(r"[0-9]{1,3}", value) and int(value) <= 100, location,
            "battery_pct must be 0–100")
    level = int(value)
    if row["state"] == "TO_CHARGE":
        require(level <= 20, location, "charge diversion requires battery at or below 20%")
    if row["state"] == "TO_PARK" or (row["state"] == "PARKED" and row["case_id"] != "ULD_MISSING"):
        require(level >= 90, location, "charge return requires battery at or above 90%")
    return level


def validate_tug(rows, path, first_ulds):
    last_timestamp = {}
    batteries = {}
    for location, row in rows:
        case = row["case_id"]
        require(case in DEMO_TASKS, location, f"unknown case_id {case!r}")
        require(row["task_id"] == DEMO_TASKS[case][0], location, f"incorrect task_id for {case}")
        require(row["tug_id"] == CASE_TUGS.get(case, "T01"), location, "incorrect assigned tug")
        level = battery_level(row, location)
        if level is not None:
            previous = batteries.get(row["tug_id"], level)
            require(level <= previous or row["state"] in {"CHARGING", "TO_PARK", "PARKED"}, location,
                    "battery may increase only while charging or leaving the charger")
            batteries[row["tug_id"]] = level
        require(row["state"] in STATES, location, f"unknown state {row['state']!r}")
        require(row["alert_code"] in ALERTS, location, f"unknown alert_code {row['alert_code']!r}")
        parsed = timestamp(row["ts"], location, "ts")
        if case in last_timestamp:
            require(parsed > last_timestamp[case], location, "ts must increase within a case")
        last_timestamp[case] = parsed

        for field in ("enc_l", "enc_r", "dist_mm", "obstacle_mm"):
            value = row[field]
            if field == "obstacle_mm" and value == "":
                continue
            require(re.fullmatch(r"[0-9]+", value), location, f"{field} must be a nonnegative integer")

        uid = row["rfid_uid"]
        match = row["uld_match"]
        if uid:
            require(re.fullmatch(r"[0-9A-Fa-f]+", uid), location, "rfid_uid must be hexadecimal")
            expected = "true" if uid.upper() == first_ulds[case] else "false"
            require(match == expected, location, f"uld_match must be {expected} for this RFID tag")
        else:
            expected = "false" if row["alert_code"] == "ULD_MISSING" else ""
            require(match == expected, location, "uld_match without RFID is only false for ULD_MISSING")

    require(last_timestamp.keys() == first_ulds.keys(), path, "flight and telemetry cases differ")


def validate_files(flights_path: Path, tug_path: Path) -> tuple[int, int]:
    flights = read_rows(flights_path, FLIGHT_COLUMNS)
    first_ulds = validate_flights(flights, flights_path)
    tug = read_rows(tug_path, TUG_COLUMNS)
    validate_tug(tug, tug_path, first_ulds)
    return len(flights), len(tug)


def main():
    data_dir = Path(__file__).resolve().parents[1] / "data"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flights", type=Path, default=data_dir / "flights.csv")
    parser.add_argument("--tug", type=Path, default=data_dir / "tug.csv")
    args = parser.parse_args()
    try:
        flights, tug = validate_files(args.flights, args.tug)
    except ValidationError as error:
        parser.exit(1, f"SIMULATED validation failed: {error}\n")
    print(f"SIMULATED validation passed: {flights} flight rows and {tug} tug rows.")


if __name__ == "__main__":
    main()
