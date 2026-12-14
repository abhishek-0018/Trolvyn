# TROLVYN dispatch model

The generator writes one candidate per tug per dispatch. It uses T01–T03 and the simulator's A1–A3, BHS01, parking, and charging zones. The outcomes are synthetic and counterfactual for eligible candidates. These data support a simulator integration exercise. Production scheduling requires evaluation on measured runs.

## Generate, train, and run a prediction

From the project folder in PowerShell:

```powershell
python -m venv .venv-dispatch
.\.venv-dispatch\Scripts\python.exe -m pip install -r .\ml\requirements.lock.txt
.\.venv-dispatch\Scripts\python.exe .\ml\generate_dispatch_data.py
.\.venv-dispatch\Scripts\python.exe .\ml\train_dispatch.py
.\.venv-dispatch\Scripts\python.exe .\ml\score_dispatch.py
```

The trainer checks candidate uniqueness, valid arrival and departure routes, eligibility and label consistency. It holds out whole dispatches, using 900 for training, 300 for validation and 300 for testing with the default fixture. It fits a random forest for completion time and another for energy. The preprocessing and models are saved together. The report compares the selected tugs' synthetic deadline miss rate, completion time and energy against a deterministic travel-time rule.

The scorer applies eligibility rules ahead of the model. A candidate must be available, fault-free, off the charger, on an open route and expected to finish with at least 20% battery. It ranks eligible candidates by predicted deadline miss, completion time and energy. An empty eligible set returns `selected_tug: null`. The simulator's charge release threshold is 90%. The dataset and model omit ULD weight.

## Integration handoff

Provide the trusted model export, `model-contract.json`, the exact dependency versions in `requirements.lock.txt`, `metrics.json`, and `example-inference.json`. The latter is both a sample request and a reference prediction. For a different trained model, include the training code, target units, eligibility and ranking policy, and any feature changes. Only load joblib bundles created by a trusted source.

The current replay includes known tug IDs, task direction, stands and battery readings. The scheduler needs a dispatch-time adapter to provide per-candidate position and availability, route-open and congestion signals, pickup and loaded travel estimates, readiness and deadline offsets, and an independent post-job battery estimate. Capture all candidates before assignment and record measured completion and energy only for the selected tug. Avoid filling in real outcomes for candidates that never ran. Use newer sessions as an additional holdout once real logs are available.

## Run shadow mode locally

In the PowerShell window for the backend:

```powershell
.\.venv-dispatch\Scripts\python.exe -m pip install -r .\backend\requirements.txt
.\.venv-dispatch\Scripts\python.exe -m backend.http_server --shadow-model .\ml\output\trolvyn-dispatch.joblib
```

In a second window, send the demo:

```powershell
python -m scripts.replay_demo --url http://127.0.0.1:8000
```

Each new task emits one `dispatch_shadow` JSON record in the backend console and one `Dispatch shadow` entry in `/api/traces`. The record includes the rotation assignment, model recommendation, predicted completion time and energy for ranked candidates, and eligibility reasons. A duplicate flight row produces no additional recommendation. Omit `--shadow-model` for the standard local replay.

Shadow mode uses the simulated starting battery levels until each tug reports telemetry, a synthetic zone-distance model, and a five-minute deadline estimate for the first dispatch before a simulated clock is available. Later deadlines use the latest simulated sample time, so values outside the training range are flagged. Compare the recommendations against measured outcomes before enabling model-based assignment. The existing rotation continues to assign every task.

## Cloud audit and admin access

The release packages the trained model and pins its inference dependencies. In AWS, each newly planned task is scored after its assigned tug is committed. The recommendation goes to the dedicated DynamoDB dispatch audit table, with the planning trace ID as part of its key. Duplicate flight submissions do not create duplicate decisions. **Reset demo** clears replay data and keeps the audit history. If an audit write fails, the app logs `dispatch_audit_failed` and keeps the original assignment.

The admin page is `/admin`. Add the intended account to the Cognito group `trolvyn-admin` and sign in again to get an admin session. The app verifies the ID token before granting admin access. Admin sessions last up to 15 minutes. The operator dashboard and its trace feed contain no cloud recommendations.
