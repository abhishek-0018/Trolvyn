"""Train and evaluate a local dispatch model with group-disjoint splits."""

import argparse
import csv
import json
import platform
from pathlib import Path
from statistics import mean

import joblib
import sklearn
from sklearn.ensemble import RandomForestRegressor
from sklearn.feature_extraction import DictVectorizer
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import make_pipeline

if __package__:
    from .generate_dispatch_data import (
        BAGGAGE, CHECKS, FEATURES, RESERVE_PCT, STANDS, TARGETS, TUGS, ZONES, exclusion_reasons,
    )
else:
    from generate_dispatch_data import (
        BAGGAGE, CHECKS, FEATURES, RESERVE_PCT, STANDS, TARGETS, TUGS, ZONES, exclusion_reasons,
    )

CATEGORICAL = {"tug_zone", "task_type", "pickup_zone", "dropoff_zone"}
BUNDLE_NAME = "trolvyn-dispatch.joblib"


def features(row):
    return {key: row[key] if key in CATEGORICAL else float(row[key]) for key in FEATURES}


def read_candidates(path):
    candidates = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            group = candidates.setdefault(row["dispatch_id"], {})
            if row["tug_id"] in group:
                raise ValueError(f"Duplicate candidate {row['dispatch_id']}/{row['tug_id']}")
            group[row["tug_id"]] = row
            route = (row["pickup_zone"], row["dropoff_zone"])
            allowed = ({(stand, BAGGAGE) for stand in STANDS} if row["task_type"] == "ARRIVAL"
                       else {(BAGGAGE, stand) for stand in STANDS})
            if route not in allowed or row["task_type"] not in {"ARRIVAL", "DEPARTURE"}:
                raise ValueError(f"Unexpected route {route}")
            is_eligible = not exclusion_reasons(row)
            if is_eligible != bool(int(row["eligible"])):
                raise ValueError("Eligibility disagrees with dispatch rules")
            if is_eligible:
                completion, energy = (float(row[key]) for key in TARGETS)
                if int(row["missed_deadline"]) != (completion > float(row["deadline_in_sec"])):
                    raise ValueError("Deadline label disagrees with completion time")
                if not (completion > 0 and 0 < energy <= float(row["battery_pct"])):
                    raise ValueError("Invalid outcome units or bounds")
            elif any(row[key] for key in (*TARGETS, "missed_deadline")):
                raise ValueError("Ineligible candidates must not have outcome labels")
    if not candidates or any(set(group) != set(TUGS) for group in candidates.values()):
        raise ValueError("Expected exactly one candidate per TROLVYN tug for each dispatch")
    return {key: list(group.values()) for key, group in candidates.items()}


def split_dispatches(groups, seed):
    dispatches = list(groups)
    train, remaining = next(GroupShuffleSplit(test_size=.4, n_splits=1, random_state=seed)
                            .split(dispatches, groups=dispatches))
    holdout = [dispatches[index] for index in remaining]
    validate, test = next(GroupShuffleSplit(test_size=.5, n_splits=1, random_state=seed)
                          .split(holdout, groups=holdout))
    return ([dispatches[index] for index in train],
            [holdout[index] for index in validate],
            [holdout[index] for index in test])


def eligible_rows(groups, dispatches):
    return [row for dispatch in dispatches for row in groups[dispatch] if int(row["eligible"])]


def decision_key(row, predicted_sec, predicted_energy):
    return (predicted_sec > float(row["deadline_in_sec"]), predicted_sec, predicted_energy, row["tug_id"])


def evaluate(models, groups, dispatches):
    rows = eligible_rows(groups, dispatches)
    x = [features(row) for row in rows]
    estimates = {target: model.predict(x) for target, model in models.items()}
    metrics = {f"{target}_mae": round(mean_absolute_error([float(row[target]) for row in rows], estimates[target]), 3)
               for target in TARGETS}
    measured = {}
    rule = {}
    learned = {}
    for index, row in enumerate(rows):
        key = (row["dispatch_id"], row["tug_id"])
        measured[key] = decision_key(row, *(float(row[target]) for target in TARGETS))
        learned[key] = decision_key(row, *(estimates[target][index] for target in TARGETS))
        start = max(float(row["ready_in_sec"]), float(row["travel_to_pickup_sec"]))
        baseline = start + float(row["loaded_travel_sec"]) + 50 + 20 * float(row["congested_segments"])
        rule[key] = decision_key(row, baseline, float(row["battery_pct"]) - float(row["est_post_job_pct"]))
    choices = [[(dispatch, row["tug_id"]) for row in groups[dispatch] if int(row["eligible"])]
               for dispatch in dispatches]
    possible = [options for options in choices if options]
    for name, predictions in (("model", learned), ("rule", rule)):
        selected = [min(options, key=predictions.get) for options in possible]
        metrics[f"{name}_miss_rate"] = round(mean(float(measured[key][0]) for key in selected), 4)
        metrics[f"{name}_mean_completion_sec"] = round(mean(measured[key][1] for key in selected), 2)
        metrics[f"{name}_mean_energy_pct"] = round(mean(measured[key][2] for key in selected), 3)
    return {**metrics, "dispatches": len(dispatches), "eligible_candidates": len(rows),
            "no_eligible_dispatches": len(choices) - len(possible)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("ml/trolvyn_dispatch_synthetic.csv"))
    parser.add_argument("--output-dir", type=Path, default=Path("ml/output"))
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()
    groups = read_candidates(args.data)
    train, validation, test = split_dispatches(groups, args.seed)
    rows = eligible_rows(groups, train)
    x = [features(row) for row in rows]
    models = {}
    for target in TARGETS:
        model = make_pipeline(DictVectorizer(), RandomForestRegressor(
            n_estimators=120, min_samples_leaf=4, random_state=args.seed, n_jobs=-1))
        model.fit(x, [float(row[target]) for row in rows])
        models[target] = model
    report = {
        "data_source": "SIMULATED",
        "seed": args.seed,
        "train_dispatches": len(train),
        "train_eligible_candidates": len(rows),
        "validation": evaluate(models, groups, validation),
        "test": evaluate(models, groups, test),
    }
    contract = {
        "schema_version": 1,
        "model_version": "synthetic-rf-v1",
        "python_version": platform.python_version(),
        "sklearn_version": sklearn.__version__,
        "joblib_version": joblib.__version__,
        "features": [{"name": key, "type": "category" if key in CATEGORICAL else "number"} for key in FEATURES],
        "categories": {"task_type": ["ARRIVAL", "DEPARTURE"], "zones": list(ZONES)},
        "eligibility_fields": list(CHECKS),
        "minimum_est_post_job_battery_pct": RESERVE_PCT,
        "targets": {"actual_completion_sec": "seconds since dispatch", "actual_energy_pct": "battery percentage points"},
    }
    options = next([row for row in groups[dispatch] if int(row["eligible"])]
                   for dispatch in test if sum(int(row["eligible"]) for row in groups[dispatch]) >= 2)
    example = []
    for row in options:
        record = {"tug_id": row["tug_id"], **{key: int(row[key]) for key in CHECKS}, **features(row)}
        predicted = {target: float(model.predict([features(row)])[0]) for target, model in models.items()}
        example.append({"candidate": record, "predictions": predicted})
    example.sort(key=lambda item: decision_key(item["candidate"], *(item["predictions"][target] for target in TARGETS)))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump({"contract": contract, "models": models}, args.output_dir / BUNDLE_NAME, compress=3)
    for name, data in (("model-contract", contract), ("metrics", report), ("example-inference", example)):
        (args.output_dir / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
