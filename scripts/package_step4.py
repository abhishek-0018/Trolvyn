"""Build the Step 4 release artifacts locally without calling AWS."""

import shutil
import subprocess
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "infra/.build"
LAMBDA_FILES = (
    "backend/dynamo.py", "backend/iot_handler.py", "backend/replay.py", "backend/physical_demo.py",
    "scripts/validate_csv.py",
)
EC2_FILES = (
    "frontend/dist", "backend/live.py", "backend/http_server.py", "backend/dashboard_auth.py",
    "backend/requirements.txt",
    "backend/dispatch_shadow.py", "backend/dispatch_audit.py",
    "ml/generate_dispatch_data.py", "ml/score_dispatch.py", "ml/train_dispatch.py",
    "ml/requirements.lock.txt", "ml/output/trolvyn-dispatch.joblib",
    "scripts/replay_demo.py", "routes.csv", "routes.toml", "infra/bootstrap.sh",
    "infra/nginx.conf", "infra/trolvyn.service",
)


def main():
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        raise SystemExit("npm is required to build the dashboard")
    subprocess.run([npm, "run", "build", "--prefix", "frontend"], cwd=ROOT, check=True)
    for name in LAMBDA_FILES:
        destination = BUILD / "lambda" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    with tarfile.open(BUILD / "ec2-release.tar.gz", "w:gz") as release:
        for name in (*LAMBDA_FILES, *EC2_FILES):
            release.add(ROOT / name, arcname=name)
    print(f"Release staged locally at {BUILD}")


if __name__ == "__main__":
    main()
