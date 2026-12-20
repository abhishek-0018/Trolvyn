# TROLVYN: project rules

## Goal
TROLVYN is a lab prototype for airport baggage operations. A Central Fleet Management System (CFMS) turns flight data into tug tasks, tracks each unit load device (ULD), and helps a ground operator respond when something goes wrong. All data is dummy data.

The project has two parts:
- **Simulation** (deployed, known good): replays data/flights.csv and data/tug.csv through AWS and shows a three-tug fleet on a live dashboard.
- **Physical prototype** (in development, branch `prototype/physical-tug`): one real tug on one straight 2 m route, driven by the CFMS over MQTT.

The known-good simulation commit is tagged `simulation-demo-stable`. Keep the live AWS deployment on the simulation until the physical path has passed bench and floor tests.

## Simulation

### Product
Three tugs (T01, T02, T03). Stands A1, A2, A3, baggage handling area BHS01, a tug stand, and a charging station. Outbound delivery from BHS01 to a stand, and arrival pickup from a stand back to BHS01. ULD identification: RFID (simulated). Routes are predefined. The simulated device is the Python virtual tug in device/virtual_esp32.py.

### Stack
- Frontend: React + TypeScript (Vite), SVG animation.
- Backend: Python HTTP and WebSocket service on one EC2 instance behind Nginx; telemetry and ACK processing in a Python Lambda.
- Infrastructure as code: AWS SAM (infra/template.yaml). Region ap-south-1. Live stack: `trolvyn-step4-live`.
- AWS: CloudFront, EC2, Cognito, DynamoDB, IoT Core + IoT Rules, Lambda, SQS (failure queue), Secrets Manager, CloudWatch, Budgets.

### Input data
flights.csv: case_id, flight_id, operation, etd, stand, collection, uld_id, uld_uid, priority, uld_ready
tug.csv: case_id, ts, tug_id, task_id, state, enc_l, enc_r, dist_mm, obstacle_mm, rfid_uid, uld_match, alert_code, battery_pct
Never change the input files. 49 rows each. Empty cell = not applicable. scripts/validate_csv.py is the source of truth for columns, states and alerts.

### Demo task rule
Store all flight rows. Create one task per case, for the first ULD of that flight, in file order:
NORMAL=TASK001 (ULD01), ULD_MISMATCH=TASK002 (ULD06), ULD_MISSING=TASK003 (ULD11), ENCODER_FAULT=TASK004 (ULD16), OBSTACLE=TASK005 (ULD21), FLEET_A1=TASK006 (ULD26), FLEET_A2=TASK007 (ULD34), ARRIVAL_A3=TASK008 (ULD42, arrival from A3 to BHS01).

### Routes (routes.csv: leg, step, turn_deg, dist_mm; turn first, then drive)
Legs: PICKUP, STAND (A1), STAND_A2, STAND_A3. Positive turn direction is set once in routes.toml.
dist_mm restarts at 0 on each leg. TO_PICKUP and SCANNING are on the PICKUP leg (the ULD rack may extend past 600 mm, to about 810 mm). TO_STAND, BLOCKED, UNLOADING, DONE are on the stand leg. RETURNING is distance travelled back towards home. FAULT freezes the tug where it is. Charging states: TO_CHARGE, CHARGING, TO_PARK, PARKED.

### MQTT topics (payload = CSV text, header line + data line; <tug> = T01, T02 or T03)
- trolvyn/<tug>/task    cloud to tug: task_id,uld_uid,leg,step,turn_deg,dist_mm
- trolvyn/<tug>/command cloud to tug: task_id,command (START, STOP, RESUME, CANCEL)
- trolvyn/<tug>/ack     tug to cloud: task_id,tug_id,ack
- trolvyn/<tug>/data    tug to cloud: one tug.csv row
IoT Rules cannot read CSV fields: use SELECT encode(*, 'base64') AS data, topic(2) AS tug_id and parse in Lambda.
QoS 1 for task, command, ack, and rows with an alert_code. Commands are not retained.

### Data lineage (show this in the UI)
1. flights.csv row -> HTTPS POST /api/flights (bearer token) -> CloudFront -> EC2 -> DynamoDB Flights (all columns).
2. Planner -> DynamoDB Tasks: task_id, flight_id, tug_id, uld_id, uld_uid, collection, stand, priority, etd, status.
3. Dispatch picks an eligible tug (see Dispatch). Planner -> IoT Core -> tug: only task_id, uld_uid and route steps. Then command START.
4. Tug -> IoT Core: ack, then tug.csv rows. (The HTTPS sender may post tug rows to EC2, which publishes them to trolvyn/<tug>/data.)
5. IoT Rule -> telemetry Lambda -> DynamoDB Telemetry (all columns), Alerts (rows with alert_code), Tasks.status, Positions.
6. EC2 WebSocket -> dashboard.

### Trace requirement
Every hop writes a trace record {trace_id, seq, task_id, from, to, protocol, fields_sent, payload, ts} to DynamoDB Trace and pushes it over WebSocket. The UI animates only these real records, never invented ones.

### Cases
- NORMAL: matching tag, delivery, DONE.
- ULD_MISMATCH: wrong tag 04A1B207, alert, move on, correct tag 04A1B206, continue.
- ULD_MISSING: no tag in two slots, alert, RETURNING.
- ENCODER_FAULT: left count frozen while right rises, FAULT, tug stays stopped; the unfinished task is requeued and reassigned to another tug.
- OBSTACLE: obstacle_mm below 150, BLOCKED, then resume and DONE.
- FLEET_A1, FLEET_A2: multi-tug deliveries to A1 and A2.
- ARRIVAL_A3: arrival pickup from A3 back to BHS01.
The cloud also checks rfid_uid against the task and flags any disagreement with uld_match.

### Dispatch
Eligibility is rule-based: available, fault-free, off the charger, route open, enough battery to finish. Eligible tugs are ranked by a trained model (ml/, random forest on synthetic data); a workload rule spreads work when scores are close. Every decision is recorded in Dispatch Audit. A task waits when no tug is eligible. Operators may pick a tug within the 10-second countdown instead.

## Physical prototype

### Hardware
One tug. ESP8266 NodeMCU (Wi-Fi, MQTT over TLS to IoT Core), Arduino Nano (motors, encoders, obstacle stop), L298N motor driver, two wheel encoders with 20-slot disks, VL53L0X front distance sensor. ESP8266 and Nano talk over serial (ESP8266 SoftwareSerial D5/D6 to Nano hardware serial, 9600 baud). The Nano TX line is 5 V and needs level shifting into the ESP8266.

### Flow
1. A flight row is sent to the CFMS.
2. The CFMS assigns the physical tug and publishes the task to the ESP8266 over MQTT.
3. The ESP8266 forwards it over serial to the Nano.
4. The Nano drives 100 cm to the collection point, pauses 10 s, drives 100 cm to the stand, and stops.
5. A front reading below 10 cm stops the motors locally; the ESP8266 reports the event so the dashboard can show "Stopped · obstacle detected".
ULD identification, loading and unloading stay simulated on the dashboard, triggered by real arrival events.

### Firmware and topics
device/prototype/EspTug/EspTug.ino and device/prototype/NanoTug/NanoTug.ino. Separate topics for commands, events and raw sensors (currently lab/esp8266-lab01/commands, /events, /sensors; JSON payloads). Raw sensor readings are not retained or stored. Only selected events (task accepted, obstacle stop, arrival) may update the task in DynamoDB.

### Status
Drafted, not verified on hardware. Not integrated with the live CFMS. Next milestone: MQTT test client -> ESP8266 -> Nano -> acknowledgment back to MQTT, with motor power off. Only then connect the prototype to the CFMS.

## Rules
- Never label the system AI. Say "rule-based" for rules and "trained dispatch model" for the ranking model.
- Mark every screen and record SIMULATED while the virtual tug is used. Label physical-tug data as coming from the physical prototype.
- Structured JSON logs with trace_id in every backend component.
- No AWS keys, certificates, private keys or Wi-Fi passwords in code or git. Keep device secrets in an ignored file.
- Least-privilege IAM and IoT policies.
- Ask me before creating, changing or deleting anything in AWS. Keep the teardown script and budget alarm current.
- Do not change the live deployment from the prototype branch until the physical path is tested.
- Work one step at a time. Run tests, show results, then wait for me.
- State plainly anything not tested.
