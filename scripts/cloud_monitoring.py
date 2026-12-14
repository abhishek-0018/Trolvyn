"""Create or update the CloudWatch dashboard for the deployed TROLVYN lab."""

import argparse
import json


def dashboard_body(region, function, rules):
    def widget(x, y, title, metrics, stat, width=12):
        return {"type": "metric", "x": x, "y": y, "width": width, "height": 6,
                "properties": {"title": title, "region": region, "view": "timeSeries",
                               "period": 60, "stat": stat, "metrics": metrics}}

    return {"widgets": [
        widget(0, 0, "SIMULATED IoT messages matched", [
            ["AWS/IoT", "TopicMatch", "RuleName", name, {"label": channel}]
            for channel, name in rules.items()
        ], "Sum"),
        widget(12, 0, "SIMULATED Lambda invocations and errors", [
            ["AWS/Lambda", metric, "FunctionName", function] for metric in ("Invocations", "Errors")
        ], "Sum"),
        widget(0, 6, "SIMULATED Lambda latency (ms)", [
            ["AWS/Lambda", "Duration", "FunctionName", function, {"stat": "Average", "label": "Average"}],
            ["AWS/Lambda", "Duration", "FunctionName", function, {"stat": "p95", "label": "p95"}],
        ], "Average", width=24),
    ]}


def put_dashboard(session, stack):
    cfn = session.client("cloudformation")
    resources = {item["LogicalResourceId"]: item["PhysicalResourceId"]
                 for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack)
                 for item in page["StackResourceSummaries"]}
    rules = {"telemetry": resources["DataRule"], "acknowledgments": resources["AckRule"]}
    name = f"{stack}-monitoring"
    body = dashboard_body(session.region_name, resources["TelemetryFunction"], rules)
    response = session.client("cloudwatch").put_dashboard(DashboardName=name, DashboardBody=json.dumps(body))
    if response["DashboardValidationMessages"]:
        raise RuntimeError(response["DashboardValidationMessages"])
    return name


def main():
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", default="trolvyn-step4-live")
    parser.add_argument("--profile", default="trolvyn")
    parser.add_argument("--region", default="ap-south-1")
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    name = put_dashboard(session, args.stack)
    print(f"https://{args.region}.console.aws.amazon.com/cloudwatch/home?region={args.region}#dashboards:name={name}")


if __name__ == "__main__":
    main()
