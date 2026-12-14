"""Score dispatch candidates for planning and shadow evaluation."""

import json
from datetime import datetime, timedelta

from backend.replay import now, trace_hop
from ml.generate_dispatch_data import BAGGAGE, CHARGER, FEATURES, PARKING, TUGS, distance


INITIAL_BATTERY = dict.fromkeys(TUGS, 95)
PRIORITY = {"LOW": 1, "MEDIUM": 3, "HIGH": 5}
AVAILABLE_STATES = {"DONE", "PARKED"}
CHARGING_STATES = {"TO_CHARGE", "CHARGING", "TO_PARK"}
OFF_TASK_STATES = AVAILABLE_STATES | CHARGING_STATES | {"FAULT"}
# The model's validation completion-time MAE is approximately eight seconds.
NEAR_TIE_SECONDS = 8
WORKLOAD_WINDOW = timedelta(minutes=30)


def candidate_inputs(task, store):
    tasks = {item["task_id"]: item for item in store.records("Tasks")}
    latest = {}
    attempts = {}
    completed = {}
    for sample in store.records("Telemetry"):
        tug = sample["tug_id"]
        stamp = datetime.fromisoformat(sample["ts"])
        attempts.setdefault((tug, sample["task_id"]), []).append((stamp, sample["state"]))
        if sample["state"] == "DONE":
            key = (tug, sample["task_id"])
            completed[key] = min(stamp, completed.get(key, stamp))
        if tug not in latest or stamp >= datetime.fromisoformat(latest[tug]["ts"]):
            latest[tug] = sample

    arrival = task["operation"] == "ARRIVAL"
    pickup, dropoff = (task["stand"], BAGGAGE) if arrival else (BAGGAGE, task["stand"])
    deadline = datetime.fromisoformat(task["etd"])
    clock = max((datetime.fromisoformat(sample["ts"]) for sample in latest.values()), default=None)
    workload = dict.fromkeys(TUGS, 0.0)
    if clock:
        cutoff = clock - WORKLOAD_WINDOW
        for key, samples in attempts.items():
            tug, _ = key
            samples.sort()
            for (start, state), (end, _) in zip(samples, samples[1:]):
                if state not in OFF_TASK_STATES and end > cutoff and (key not in completed or start < completed[key]):
                    workload[tug] += (end - max(start, cutoff)).total_seconds()
    deadline_in_sec = max(0, (deadline - clock).total_seconds()) if clock else 300
    congested = sum(sample["state"] == "BLOCKED" for sample in latest.values())
    route_blocked = any(sample["state"] == "BLOCKED"
                        and tasks.get(sample["task_id"], {}).get("stand") == task["stand"]
                        for sample in latest.values())
    loaded_distance = distance(pickup, dropoff)
    charger_distance = distance(dropoff, CHARGER)
    candidates = []
    for tug in TUGS:
        sample = latest.get(tug)
        state = sample["state"] if sample else None
        task_at_tug = tasks.get(sample["task_id"], {}) if sample else {}
        delivered_at = completed.get((tug, sample["task_id"])) if sample else None
        returning_available = (state == "RETURNING" and delivered_at is not None
                               and delivered_at <= datetime.fromisoformat(sample["ts"]))
        active_plan = any(item["tug_id"] == tug and item["status"] == "PLANNED"
                          and item["task_id"] != task["task_id"] for item in tasks.values())
        if state in CHARGING_STATES:
            zone = CHARGER
        elif state == "DONE" or returning_available:
            zone = BAGGAGE if task_at_tug.get("operation") == "ARRIVAL" else task_at_tug.get("stand", PARKING)
        elif state in {"TO_STAND", "BLOCKED", "UNLOADING"}:
            zone = tasks.get(sample["task_id"], {}).get("stand", PARKING)
        elif state in {"SCANNING", "TO_BHS", "RETURNING"}:
            zone = BAGGAGE
        else:
            zone = PARKING
        # An unavailable tug's coarse zone is descriptive; the estimator cannot select it.
        battery = sample.get("battery_pct") if sample else INITIAL_BATTERY[tug]
        empty_distance = distance(zone, pickup)
        consumption = 1.1 + .045 * empty_distance + .079 * loaded_distance + .025 * charger_distance
        candidates.append({
            "tug_id": tug, "available": int(tug not in task.get("failed_tugs", [])
                                             and not active_plan and battery is not None
                                             and (state is None or state in AVAILABLE_STATES or returning_available)),
            "faulted": int(state == "FAULT"), "charging": int(state in CHARGING_STATES),
            "route_open": int(not route_blocked), "tug_zone": zone, "battery_pct": battery,
            "est_post_job_pct": round(max(0, battery - consumption), 1) if battery is not None else 0,
            "task_type": task["operation"], "pickup_zone": pickup, "dropoff_zone": dropoff,
            "priority": PRIORITY[task["priority"]], "ready_in_sec": 0, "deadline_in_sec": deadline_in_sec,
            "travel_to_pickup_sec": round(9 + empty_distance / 1.6, 1),
            "loaded_travel_sec": round(12 + loaded_distance / 1.15, 1),
            "congested_segments": congested, "dist_to_charger_m": charger_distance,
            "recent_work_sec": workload[tug],
        })
    return candidates


class DispatchShadow:
    def __init__(self, scorer, *, model_version="test"):
        self.scorer = scorer
        self.model_version = model_version

    @classmethod
    def load(cls, path):
        import joblib
        from ml.score_dispatch import score

        bundle = joblib.load(path)
        contract = bundle["contract"]
        if contract["schema_version"] != 1 or [item["name"] for item in contract["features"]] != list(FEATURES):
            raise ValueError("The shadow model bundle has an incompatible input contract")
        return cls(lambda candidates: score(bundle, candidates), model_version=contract["model_version"])

    def prepare(self, store, planned_entry):
        task = planned_entry["payload"]
        try:
            flight = next(row for row in store.records("Flights") if row["uld_id"] == task["uld_id"])
            candidates = candidate_inputs(task, store) if flight["uld_ready"] == "true" else None
            return candidates, None
        except Exception as error:
            return None, type(error).__name__

    def recommendation(self, planned_entry, prepared):
        task = planned_entry["payload"]
        report = {"event": "dispatch_shadow", "shadow": True, "model_version": self.model_version,
                  "task_id": task["task_id"], "rotation_tug": task["tug_id"],
                  "flight_id": task["flight_id"], "planned_at": planned_entry["ts"],
                  "recommended_tug": None, "status": "skipped"}
        try:
            candidates, error = prepared
            if error:
                report.update(status="error", reason=error)
            elif candidates:
                match = self.scorer(candidates)
                report.update(recommended_tug=match["selected_tug"], ranked=match["ranked"],
                              ineligible=match["ineligible"],
                              status="scored" if match["selected_tug"] else "no_eligible_tug")
                if not 85 <= candidates[0]["deadline_in_sec"] <= 420:
                    report["input_warning"] = "deadline_outside_synthetic_training_range"
            else:
                report["reason"] = "uld_not_ready"
        except Exception as error:
            report.update(status="error", reason=type(error).__name__)
        return {"mode": "SIMULATED", "trace_id": planned_entry["trace_id"], "recorded_at": now(), **report}

    def record(self, store, planned_entry):
        report = self.recommendation(planned_entry, self.prepare(store, planned_entry))
        trace_hop(store, planned_entry["trace_id"], report["task_id"], "Planner", "Dispatch shadow",
                  "Local model", report, report, report["recorded_at"])
        print(json.dumps(report), flush=True)


def choose_assignment(model, store, task, trace_id, ts):
    candidates = None
    if model:
        planned = {"payload": task, "trace_id": trace_id, "ts": ts}
        prepared = model.prepare(store, planned)
        candidates = prepared[0]
        report = model.recommendation(planned, prepared)
    else:
        report = {"mode": "SIMULATED", "trace_id": trace_id, "task_id": task["task_id"],
                  "flight_id": task["flight_id"],
                  "planned_at": ts, "recorded_at": now(), "recommended_tug": None,
                  "model_version": "Unavailable", "status": "skipped", "reason": "model_unavailable"}
    selected = report["recommended_tug"]
    report.pop("rotation_tug", None)
    if selected is not None and (selected not in TUGS or selected in task.get("failed_tugs", [])):
        report.update(recommended_tug=None, status="error", reason="unknown_model_tug")
        selected = None
    if selected and candidates and report["ranked"]:
        selected, balance = balance_assignment(selected, candidates, report["ranked"])
        if balance:
            report["workload_balance"] = balance
    if task.get("failed_tugs"):
        report["retry_after_fault"] = task["failed_tugs"]
    return {**report, "event": "dispatch_assignment", "shadow": False,
            "assigned_tug": selected, "assignment_source": "model" if selected else "queued"}


def balance_assignment(model_pick, candidates, ranked):
    by_tug = {candidate["tug_id"]: candidate for candidate in candidates}
    first = next(item for item in ranked if item["tug_id"] == model_pick)
    fastest = first["predicted_completion_sec"]
    deadline = by_tug[model_pick]["deadline_in_sec"]
    meets_deadline = first.get("meets_deadline", fastest <= deadline)
    near = [item for item in ranked if item["predicted_completion_sec"] <= fastest + NEAR_TIE_SECONDS
            and item.get("meets_deadline", item["predicted_completion_sec"] <= deadline) == meets_deadline]
    if len(near) < 2:
        return model_pick, None

    def balance_key(item):
        candidate = by_tug[item["tug_id"]]
        remaining = candidate["battery_pct"] - item["predicted_energy_pct"]
        return (candidate["recent_work_sec"], -remaining)

    pick = min(near, key=balance_key)["tug_id"]
    work = {item["tug_id"]: by_tug[item["tug_id"]]["recent_work_sec"] for item in near}
    reason = None
    if pick != model_pick:
        reason = "recent_workload" if work[pick] < work[model_pick] else "projected_battery"
    return pick, {"reason": reason, "window_minutes": 30, "near_tie_seconds": NEAR_TIE_SECONDS,
                  "recent_work_sec": work}
