# TROLVYN: Codex step prompts

## Before you start (you do these)
1. Create a folder trolvyn-dashboard. Put AGENTS.md in its root and both CSV files in data/. Open the folder in Codex.
2. Install Python, Node.js, Git, AWS CLI and AWS SAM CLI.
3. Create an AWS account user with MFA and run `aws configure` (or SSO login) in your own terminal. Never paste keys into Codex.

Send one prompt at a time. Move on only when the "done when" check passes.

## Step 1: Scaffold and validate data
```
Read AGENTS.md. Create folders frontend/, backend/, infra/, device/, scripts/, tests/ and routes.csv. Write a Python validator for both CSVs (columns, types, allowed states, task/ULD consistency) with tests. Do not touch AWS.
```
Done when: validator passes 25 + 25 rows and rejects a deliberately bad copy.

## Step 2: Backend logic, local
```
Write the backend as pure Python functions: ingest flights, create the demo tasks, build the task and command CSV messages, parse tug rows, detect the five cases, update task status, create trace records. Keep AWS calls behind an interface with an in-memory version. Add unit tests for every case.
```
Done when: tests for all five cases pass.

## Step 3: Dashboard UI, local
```
Build a local server that replays tug.csv every 2 s over WebSocket using the in-memory backend. Build the React dashboard, dark navy with cyan accents:
1) Operator panel: flight table, upload and Start buttons, case selector.
2) Animated map: home, ULD rack slots, stand A1, route, tug moving by leg and dist_mm, obstacle, blocked and fault states.
3) Data-flow panel: nodes Operator, API Gateway, Lambda, DynamoDB, IoT Core, ESP32, WebSocket, Dashboard; animate each trace record and show its fields and payload on click.
4) Lineage table: each flights.csv column and where it is stored and whether it reaches the ESP32.
5) Sensor panel: encoders, distance, obstacle, RFID tag, match.
6) Task status, alerts and history.
Add pause, step, speed and restart controls for playback.
```
Done when: each case plays correctly, including its alert.

## Step 4: AWS infrastructure
```
Write the AWS SAM template for EC2 hosting of React, the flight HTTP API and WebSocket behind the default CloudFront HTTPS URL. Keep Cognito dashboard login, DynamoDB, IoT rules and Lambda for data and ack, private S3 artifacts, seven-day logs and a budget alert. Attach the existing T01 certificate and a policy limited to T01 topics. Use the personal AWS account's trolvyn profile and aws login in ap-south-1. Validate locally and show the resource list and expected costs. Stage a change set only when approved, and wait for separate execution approval.
```
Done when: stack deploys and outputs the API, WebSocket, IoT endpoint and site URLs.

## Step 5: Upload script and virtual ESP32
```
Write scripts/upload_flights.py to POST flight rows to the REST API, and device/virtual_esp32.py to connect to IoT Core with the T01 certificate, subscribe to task and command, and send acknowledgments and samples. The standalone device defaults to 5-second samples and obeys STOP and RESUME. The external demo runner alternates flight and tug events beginning at 1s and 3s. Keep the device private key outside the repository.
```
Done when: the external runner creates five tasks and starts T01 through IoT Core. The dashboard shows incoming records.

## Step 6: Deploy frontend
```
Build the React app into the EC2 release and deliver it from the default CloudFront URL. Use the same-origin HTTP and WebSocket routes. Run all five cases end to end and report each result.
```
Done when: the public URL shows all five cases from AWS data.

## Step 7: Monitoring and proof
```
Write docs/verification.md with exact steps to: subscribe to trolvyn/# in the IoT Core MQTT test client; find each trace_id in CloudWatch Logs with a Logs Insights query; check DynamoDB items. Add a CloudWatch dashboard for message count, Lambda errors and latency. Write the teardown script.
```
Done when: one row can be followed from device log to MQTT client, CloudWatch, DynamoDB and the screen.


```
