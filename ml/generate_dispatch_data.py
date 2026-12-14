"""Generate labeled, synthetic dispatch candidates for the TROLVYN simulator."""

import argparse
import csv
import random
from pathlib import Path

TUGS = ("T01", "T02", "T03")
BAGGAGE = "BHS01"
PARKING = "TUG_STAND"
CHARGER = "CHARGER"
STANDS = ("A1", "A2", "A3")
ZONES = {PARKING: (0, 0), CHARGER: (22, 0), BAGGAGE: (0, 35),
         "A1": (52, 35), "A2": (52, 53), "A3": (52, 76)}
RESERVE_PCT = 20
CHARGE_RELEASE_PCT = 90
FEATURES = (
    "tug_zone", "battery_pct", "est_post_job_pct", "task_type", "pickup_zone", "dropoff_zone",
    "priority", "ready_in_sec", "deadline_in_sec", "travel_to_pickup_sec",
    "loaded_travel_sec", "congested_segments", "dist_to_charger_m",
)
CHECKS = ("available", "faulted", "charging", "route_open")
TARGETS = ("actual_completion_sec", "actual_energy_pct")
FIELDS = ("dispatch_id", "tug_id", "data_source", *CHECKS, *FEATURES,
          "eligible", "ineligible_reason", *TARGETS, "missed_deadline")


def distance(source, destination):
    return sum(abs(a - b) for a, b in zip(ZONES[source], ZONES[destination]))


def exclusion_reasons(candidate):
    return [
        reason for passes, reason in (
            (bool(int(candidate["available"])), "unavailable"),
            (not int(candidate["faulted"]), "faulted"),
            (not int(candidate["charging"]), "charging"),
            (bool(int(candidate["route_open"])), "route_closed"),
            (float(candidate["est_post_job_pct"]) >= RESERVE_PCT, "battery_reserve"),
        ) if not passes
    ]


def candidate_rows(dispatch, rng):
    operation = rng.choice(("ARRIVAL", "DEPARTURE"))
    stand = rng.choice(STANDS)
    pickup, dropoff = (stand, BAGGAGE) if operation == "ARRIVAL" else (BAGGAGE, stand)
    deadline = rng.randint(85, 420)
    ready = rng.choice((0, 0, rng.randint(10, 100)))
    priority = rng.randint(1, 5)
    for tug in TUGS:
        zone = rng.choice(tuple(ZONES))
        battery = round(rng.uniform(12, 100), 1)
        available = int(rng.random() >= .18)
        faulted = int(rng.random() < .06)
        charging = int(zone == CHARGER and battery < CHARGE_RELEASE_PCT and rng.random() < .65)
        route_open = int(rng.random() >= .06)
        congestion = rng.choices((0, 1, 2, 3), (62, 25, 10, 3))[0]
        empty_distance = distance(zone, pickup)
        load_distance = distance(pickup, dropoff)
        charger_distance = distance(dropoff, CHARGER)
        empty_sec = round(9 + empty_distance / 1.6 + rng.uniform(0, 12), 1)
        loaded_sec = round(12 + load_distance / 1.15 + rng.uniform(0, 15), 1)
        estimated_energy = 1.1 + .045 * empty_distance + .079 * load_distance + .025 * charger_distance
        post_battery = round(max(0, battery - estimated_energy), 1)
        candidate = dict(dispatch_id=f"DSP{dispatch:05d}", tug_id=tug, data_source="SIMULATED",
                         available=available, faulted=faulted, charging=charging, route_open=route_open,
                         tug_zone=zone, battery_pct=battery, est_post_job_pct=post_battery,
                         task_type=operation, pickup_zone=pickup, dropoff_zone=dropoff, priority=priority,
                         ready_in_sec=ready, deadline_in_sec=deadline, travel_to_pickup_sec=empty_sec,
                         loaded_travel_sec=loaded_sec, congested_segments=congestion, dist_to_charger_m=charger_distance)
        reasons = exclusion_reasons(candidate)
        if reasons:
            yield {**candidate, "eligible": 0, "ineligible_reason": "|".join(reasons)}
            continue
        handling = 52 if operation == "ARRIVAL" else 44
        completion = round(max(ready, empty_sec) + loaded_sec + handling + congestion * 21
                           + max(0, 40 - battery) * .55 + rng.uniform(-9, 18), 1)
        energy = round(min(battery, max(.1, estimated_energy - .025 * charger_distance
                           + congestion * .38 + rng.uniform(-.8, .9))), 2)
        yield {**candidate, "eligible": 1, "ineligible_reason": "",
               "actual_completion_sec": completion, "actual_energy_pct": energy,
               "missed_deadline": int(completion > deadline)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dispatches", type=int, default=1500)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--output", type=Path, default=Path("ml/trolvyn_dispatch_synthetic.csv"))
    args = parser.parse_args()
    if args.dispatches < 1:
        parser.error("--dispatches must be positive")
    rng = random.Random(args.seed)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        for dispatch in range(1, args.dispatches + 1):
            writer.writerows(candidate_rows(dispatch, rng))
    print(f"Wrote {args.dispatches * len(TUGS)} synthetic candidates for {args.dispatches} dispatches.")


if __name__ == "__main__":
    main()
