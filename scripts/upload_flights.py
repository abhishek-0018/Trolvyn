"""Send flight CSV rows from an external application to the AWS flight API."""

import argparse
import os

from scripts.replay_demo import ROOT, http_sender, row_message
from scripts.validate_csv import FLIGHT_COLUMNS, read_rows, validate_flights


def flight_sender(url, profile, region, parameter):
    token = os.environ.get("TROLVYN_REPLAY_TOKEN")
    if not token:
        import boto3

        session = boto3.Session(profile_name=profile, region_name=region)
        token = session.client("ssm").get_parameter(Name=parameter, WithDecryption=True)["Parameter"]["Value"]
    return http_sender(url.rstrip("/").removesuffix("/api/flights"), token, attempts=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="CloudFront site or flight API URL")
    parser.add_argument("--profile", default="trolvyn")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--parameter", default="/trolvyn/step4/flight-token")
    args = parser.parse_args()
    path = ROOT / "data/flights.csv"
    rows = read_rows(path, FLIGHT_COLUMNS)
    validate_flights(rows, path)
    send = flight_sender(args.url, args.profile, args.region, args.parameter)
    for _, row in rows:
        send("flight", row_message(FLIGHT_COLUMNS, row))
        print(f"SIMULATED flight row accepted: {row['case_id']} / {row['uld_id']}", flush=True)


if __name__ == "__main__":
    main()
