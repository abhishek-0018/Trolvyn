"""Score one dispatch using a trusted model bundle and pre-dispatch candidate JSON."""

import argparse
import json
from pathlib import Path

import joblib

if __package__:
    from .generate_dispatch_data import BAGGAGE, CHECKS, FEATURES, STANDS, TARGETS, TUGS, exclusion_reasons
    from .train_dispatch import decision_key, features
else:
    from generate_dispatch_data import BAGGAGE, CHECKS, FEATURES, STANDS, TARGETS, TUGS, exclusion_reasons
    from train_dispatch import decision_key, features


def score(bundle, candidates):
    eligible = []
    rejected = {}
    seen = set()
    allowed_zones = set(bundle["contract"]["categories"]["zones"])
    for candidate in candidates:
        tug = candidate["tug_id"]
        if tug not in TUGS or tug in seen:
            raise ValueError(f"Unknown or repeated candidate: {tug}")
        seen.add(tug)
        if any(key not in candidate for key in (*CHECKS, *FEATURES)):
            raise ValueError(f"Missing required input for {tug}")
        if any(candidate[key] not in allowed_zones for key in ("tug_zone", "pickup_zone", "dropoff_zone")):
            raise ValueError(f"Unknown zone for {tug}")
        route = (candidate["task_type"], candidate["pickup_zone"], candidate["dropoff_zone"])
        if route not in {("ARRIVAL", stand, BAGGAGE) for stand in STANDS} | {
            ("DEPARTURE", BAGGAGE, stand) for stand in STANDS
        }:
            raise ValueError(f"Invalid route for {tug}")
        reasons = exclusion_reasons(candidate)
        if reasons:
            rejected[tug] = reasons
            continue
        prediction = {target: float(bundle["models"][target].predict([features(candidate)])[0])
                      for target in TARGETS}
        eligible.append((decision_key(candidate, *(prediction[target] for target in TARGETS)), {
            "tug_id": tug,
            "predicted_completion_sec": round(prediction[TARGETS[0]], 2),
            "predicted_energy_pct": round(prediction[TARGETS[1]], 2),
            "meets_deadline": prediction[TARGETS[0]] <= float(candidate["deadline_in_sec"]),
        }))
    ranked = [item for _, item in sorted(eligible, key=lambda pair: pair[0])]
    return {"selected_tug": ranked[0]["tug_id"] if ranked else None, "ranked": ranked, "ineligible": rejected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=Path("ml/output/trolvyn-dispatch.joblib"))
    parser.add_argument("--candidates", type=Path, default=Path("ml/output/example-inference.json"))
    args = parser.parse_args()
    raw = json.loads(args.candidates.read_text(encoding="utf-8-sig"))
    candidates = [entry.get("candidate", entry) for entry in raw]
    print(json.dumps(score(joblib.load(args.model), candidates), indent=2))


if __name__ == "__main__":
    main()
