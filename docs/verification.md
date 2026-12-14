# TROLVYN AWS verification

Use the region and stack name from the successful Step 4 deployment. Install `device/requirements.txt` and sign in with `aws login --profile trolvyn --region ap-south-1`. The default device certificate directory is `%LOCALAPPDATA%/Trolvyn/T01`. Keep the private key outside the repository.

The verified stack is `trolvyn-step4-live` in `ap-south-1`, and it is the default for the replay, verification, and monitoring commands. The [live dashboard](https://dk3no3levtj8b.cloudfront.net/) requires Cognito sign-in. [CloudWatch monitoring dashboard](https://ap-south-1.console.aws.amazon.com/cloudwatch/home?region=ap-south-1#dashboards:name=trolvyn-step4-live-monitoring)

## Observe a run

1. In AWS IoT Core in Mumbai, open **Test → MQTT test client → Subscribe to a topic** and subscribe to `trolvyn/#`. For a narrower view use `trolvyn/T01/data` and `trolvyn/T01/ack`.
2. Open the deployed `SiteUrl` and sign in as an invited Cognito operator. Keep the dashboard open with the status **Live**.
3. From the repository root, run `python -B -m scripts.replay_aws --stack YOUR_DEPLOYED_STACK`. It submits the first flight row at 1s and the first tug row at 3s, then alternates every 2s. The external scheduler submits flight rows and uses its AWS profile to publish route and START messages. The virtual ESP32 sends its ACK and samples through mutual TLS to IoT Core.

Run `python -m scripts.upload_flights --url YOUR_FLIGHT_API_URL` to post only flight rows. Run `python -m device.virtual_esp32 --endpoint YOUR_IOT_ENDPOINT` to listen for commands and publish from the active task every five seconds by default. STOP, RESUME and CANCEL are supported. The combined scheduler starts its own T01 client, so use one sender at a time.

[AWS IoT MQTT test client](https://docs.aws.amazon.com/iot/latest/developerguide/view-mqtt-messages.html)

For personal dashboard access, open the deployed `UserPoolId` in Cognito and create an operator with an email you control. Cognito can send that operator a temporary sign-in password. The verification script uses a separate, temporary account with message delivery suppressed.

## Follow one row

1. In the sender log and MQTT client, copy the obstacle row's `task_id`, `ts`, and `obstacle_mm`. The expected blocked sample is `TASK005` at 140 mm.
2. Query the DynamoDB **Trace** table for `run = demo`. Find the record whose `body` has `to = Telemetry` and the same task and timestamp. Copy its `trace_id`. The **Telemetry** table stores the sample and **Alerts** stores its `OBSTACLE` alert.
3. In CloudWatch **Logs Insights**, select `/aws/lambda/<stack-name>-iot`, use a range that includes the replay, and replace `TRACE_ID_HERE` in this query:

```text
fields @timestamp, @logStream, @message
| filter @message like /TRACE_ID_HERE/
| sort @timestamp asc
```

4. In **Tug sensors** on the live dashboard, find the same task and timestamp. The map should show the obstacle, block, resume, and reach DONE.

| Case | Final state | Alert |
|---|---|---|
| NORMAL | DONE | None |
| ULD_MISMATCH | TO_STAND after the corrected tag | ULD_MISMATCH |
| ULD_MISSING | RETURNING | ULD_MISSING |
| ENCODER_FAULT | FAULT, position frozen | ENCODER_L_FAULT |
| OBSTACLE | DONE after BLOCKED and resume | OBSTACLE |

## Automated proof and monitoring

Run `python -B -m scripts.verify_cloud --stack YOUR_DEPLOYED_STACK` on a fresh demo stack. The verifier starts a signed MQTT observer and an authenticated browser before replay. It creates a temporary Cognito validation user with message delivery suppressed, removes it on exit, and saves the correlated proof to `infra/.build/aws-demo-proof.json`. Set `BROWSER_PATH` to a local Chromium executable.

Run `python -B -m scripts.cloud_monitoring --stack YOUR_DEPLOYED_STACK` to create the CloudWatch dashboard for IoT topic matches, Lambda invocations/errors, and average and p95 duration. Metrics may take time to appear. [AWS IoT rule metrics](https://docs.aws.amazon.com/iot/latest/developerguide/metrics_dimensions.html)

For an approved teardown, use `scripts/teardown_step4.ps1` with the stack name, account ID, and profile. Use `-WhatIf` to preview. It removes the stack and the matching CloudWatch dashboard. The separately managed artifact bucket, flight token, and registered device certificate remain.
