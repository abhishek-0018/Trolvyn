# TROLVYN simulation dashboard: project rules

## Goal
Build a web dashboard that replays data/flights.csv and data/tug.csv through real AWS services and shows, step by step, which data subset moves from where to where, while an animated tug follows its route.

## Product
TROLVYN: autonomous airport tug that carries ULDs from a collection area (BHS01) to aircraft stand A1, managed by a Central Fleet Management System (CFMS). Lab MVP. All data is dummy data. Only controller: ESP32. ULD identification: RFID. No Raspberry Pi, no Arduino, no camera, no route checkpoints. Routes are predefined.

## Stack
- Frontend: React + TypeScript (Vite), SVG animation.
- Backend: Python on AWS Lambda, latest supported runtime.
- Infrastructure as code: AWS SAM. Region ap-south-1 (configurable).
- AWS: API Gateway (REST + WebSocket), Lambda, DynamoDB, IoT Core + IoT Rules, Cognito, S3 + CloudFront, CloudWatch.
- Device: a Python virtual ESP32 now; the real ESP32 replaces it later with the same topics and format.

## Input data
flights.csv: case_id, flight_id, operation, etd, stand, collection, uld_id, uld_uid, priority, uld_ready
tug.csv: case_id, ts, tug_id, task_id, state, enc_l, enc_r, dist_mm, obstacle_mm, rfid_uid, uld_match, alert_code
Never change the input files. 25 rows each. Empty cell = not applicable.

## Demo task rule
Store all 25 flight rows. Create one active task per case, for the first ULD of that flight, in file order: NORMAL=TASK001 (ULD01), ULD_MISMATCH=TASK002 (ULD06), ULD_MISSING=TASK003 (ULD11), ENCODER_FAULT=TASK004 (ULD16), OBSTACLE=TASK005 (ULD21). Tug T01.

## Routes (config file routes.csv: leg, step, turn_deg, dist_mm; turn first, then drive)
PICKUP,1,0,600
STAND,1,90,400
STAND,2,0,900
Positive turn_deg direction must be set once in config.
dist_mm restarts at 0 on each leg. TO_PICKUP and SCANNING are on the PICKUP leg (the ULD rack may extend past 600 mm, to about 810 mm). TO_STAND, BLOCKED, UNLOADING, DONE are on the STAND leg. RETURNING is distance travelled back towards home. FAULT freezes the tug where it is.

## MQTT topics (payload = CSV text, header line + data line)
- trolvyn/T01/task    cloud to ESP32: task_id,uld_uid,leg,step,turn_deg,dist_mm
- trolvyn/T01/command cloud to ESP32: task_id,command (START, STOP, RESUME, CANCEL)
- trolvyn/T01/ack     ESP32 to cloud: task_id,tug_id,ack
- trolvyn/T01/data    ESP32 to cloud: one tug.csv row
IoT Rules cannot read CSV fields: use SELECT encode(*, 'base64') AS data, topic(2) AS tug_id and parse in Lambda.
QoS 1 for task, command, ack, and rows with an alert_code. Commands are not retained.

## Data lineage (show this in the UI)
1. flights.csv (all columns) -> HTTPS POST -> API Gateway -> ingest Lambda -> DynamoDB Flights (all columns).
2. Planner Lambda -> DynamoDB Tasks: task_id, flight_id, tug_id, uld_id, uld_uid, collection, stand, priority, etd, status.
3. Planner -> IoT Core -> ESP32: only task_id, uld_uid and route steps. Then command START.
4. ESP32 -> IoT Core: ack, then tug.csv rows.
5. IoT Rule -> telemetry Lambda -> DynamoDB Telemetry (all columns), Alerts (rows with alert_code), Tasks.status.
6. WebSocket -> dashboard.

## Trace requirement
Every hop writes a trace record {trace_id, seq, task_id, from, to, protocol, fields_sent, payload, ts} to DynamoDB Trace and pushes it over WebSocket. The UI animates only these real records, never invented ones.

## Cases
- NORMAL: matching tag, delivery, DONE.
- ULD_MISMATCH: wrong tag 04A1B207, alert, move on, correct tag 04A1B206, continue.
- ULD_MISSING: no tag in two slots, alert, RETURNING.
- ENCODER_FAULT: left count frozen while right rises, FAULT, tug stays stopped.
- OBSTACLE: obstacle_mm below 150, BLOCKED, then resume and DONE.
The cloud also checks rfid_uid against the task and flags any disagreement with uld_match.

## Rules
- Logic is rule-based. Never label it AI.
- Mark every screen and record SIMULATED while the virtual ESP32 is used.
- Structured JSON logs with trace_id in every Lambda.
- No AWS keys, certificates or private keys in code or git.
- Least-privilege IAM and IoT policies.
- Ask me before creating, changing or deleting anything in AWS. Provide a teardown script and a budget alarm.
- Work one step at a time. Run tests, show results, then wait for me.
- State plainly anything not tested.
