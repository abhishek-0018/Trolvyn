# TROLVYN demo and prototype test

## Show the simulation without hardware

1. Open the [dashboard](https://dk3no3levtj8b.cloudfront.net/signin). Use an operator account for the presentation. Use an admin account to check whether demo records are already present.
2. For a fresh run, use **Reset demo** from Dispatch Audit after confirming you can delete the current demo records and audit history. Keep any other replay stopped.
3. In PowerShell from the repository root, run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\show_simulation.ps1
   ```

   Enter the replay API token at the hidden prompt if the sender asks. This sends both CSVs at a three-second interval with a fresh sample start. It uses the existing simulated telemetry path and requires no device certificates or connected boards.
4. Open Live Tracking to follow the fleet, then Task Analysis to show deliveries and fault recovery. Keep the known-good Git tag `simulation-demo-stable` available as a fallback.

## Test the standalone hardware when it arrives

1. In Arduino IDE, verify `EspTug/EspTug.ino` for NodeMCU ESP8266 with ArduinoJson 7 and PubSubClient, and `NanoTug/NanoTug.ino` for the actual Nano board with the Pololu VL53L0X library. Keep real credentials in a private local copy outside Git.
2. With motor power disconnected, connect NodeMCU D6 TX to Nano D0 RX and Nano D1 TX to NodeMCU D5 RX through suitable UART level shifting. Join grounds. The Nano uses D2/D3 for encoders, A4/A5 for the distance sensor, and D5â€“D10 for motor control. Follow the breakout voltage ratings. Disconnect D0/D1 during Nano upload.
3. Confirm the existing ESP certificate permits subscribe and receive on `lab/esp8266-lab01/commands` and publish on `lab/esp8266-lab01/events` and `lab/esp8266-lab01/sensors`. Subscribe to the event and sensor topics in the AWS MQTT test client. With motor power off, confirm the sensor reading and turn each wheel by hand to check its encoder count.
4. With at least 130 mm clear in front, publish this to the command topic with Retain off:

   ```json
   {"command":"START_TASK","command_id":"bench-001","task_id":"TASK001","pickup_mm":1000,"pause_ms":10000,"delivery_mm":1000}
   ```

   Expect `TASK_ACCEPTED` and `TO_PICKUP`, followed by `ENCODER_FAULT` if the wheels remain stationary. After moving the tug back to its start, send `{"command":"RESET","task_id":"TASK001"}` and expect `READY`. Repeating the just-accepted command in the same power session should report `REJECTED_DUPLICATE`. Use a new command ID for the next run.
5. Verify direction with the wheels lifted before a low-speed floor run. Keep a physical motor cutoff within reach and people clear of the route. Calibrate the encoder counts on the floor. Verify the 1 m pickup, 10-second pause, and 1 m delivery. In a separate run, verify that an object below 100 mm causes `OBSTACLE_STOP`. After the path clears to at least 130 mm, send `{"command":"RESUME","task_id":"TASK001"}` to continue. Measure actual stopping distance before the presentation.

The MQTT bench test is separate from the CFMS. The current firmware only remembers the latest accepted command ID in RAM. Its event queue also lives in RAM and the MQTT publisher uses QoS 0. A power cycle clears this state. The host harness exercises the firmware with simulated devices:

```powershell
powershell -ExecutionPolicy Bypass -File .\device\prototype\host_test\run_tests.ps1
```

## Run the full physical workflow on the lab computer

This uses a **separate local dashboard**, while the existing AWS dashboard keeps serving the CSV simulation. There is no flight or telemetry replay to start for the physical mode. The local dashboard reads the first ready BHS01-to-A1 departure from the supplied CSV and assigns it when you press the button.

1. Copy this repository to the lab computer. Install Python and run `python -m pip install "paho-mqtt>=2,<3"`.
2. Use the ESP8266 certificate policy for the device, with connect as `esp8266-lab01`, subscribe and receive on the commands topic, and publish to the events and sensors topics. Provision a **separate active certificate** for the lab computer. Its AWS IoT policy needs these exact resources (replace ACCOUNT_ID):
   
   | Action | Resource suffix after `arn:aws:iot:ap-south-1:ACCOUNT_ID:` |
   |---|---|
   | iot:Connect | `client/trolvyn-lab-cfms` |
   | iot:Publish | `topic/lab/esp8266-lab01/commands` |
   | iot:Subscribe | `topicfilter/lab/esp8266-lab01/events` |
   | iot:Receive | `topic/lab/esp8266-lab01/events` |
   
   Keep both private keys outside the checkout. No IoT Rule or database is required. Check that existing rules do not archive the sensor topic.
3. Upload the current `EspTug.ino` and `NanoTug.ino` using the wiring and libraries above. Run the MQTT bench test with motor power off **before** the full demo. Afterward, reset the Nano before starting a fresh lab session, with the tug manually positioned at the start.
4. Run this from the repository on the lab PC, substituting your AWS IoT data endpoint and certificate paths:

   ```powershell
   python .\scripts\physical_demo.py --endpoint 'YOUR_ENDPOINT' --ca 'C:\TrolvynPrivate\AmazonRootCA1.pem' --cert 'C:\TrolvynPrivate\lab-cfms.cert.pem' --key 'C:\TrolvynPrivate\lab-cfms.key.pem'
   ```

5. Open [the physical dashboard](http://127.0.0.1:8765). Confirm MQTT connects, clear the route, and turn on motor power only when ready. Click **Assign first flight task**. Watch the task assignment, acknowledgment, travel to collection, simulated loading, travel to the aircraft stand, and simulated unloading. The button uses a new task ID each time. The dashboard runs in memory and displays the latest run.
6. To show obstacle detection, present a target on a separate low-speed run. The Nano stops below 100 mm and reports the measured distance. Clear the path to at least 130 mm and use **Resume after clearing the obstacle**.
7. To abort, click **Cancel task**. A requested cancellation stays pending until the tug reports **Canceled â€” tug confirmed**. If anything is unsafe or confirmation is missing, use the physical motor cutoff immediately. A canceled task cannot be resumed. Manually return the tug to the start before using **Confirm tug is back at the starting line**.
8. To switch to simulation, turn off the tug motor supply, stop the local physical dashboard, open the existing cloud dashboard and follow the simulation instructions at the top. The simulation needs the replay token, not the lab MQTT certificate.

## Hosted physical workflow

Use this workflow after the physical demo stack update is deployed. The local dashboard above remains a bench option.

On the lab PC, copy **remote_sender.py**, **hardware_sender.py**, **flights.csv**, **tug.csv**, and **hardware_flights.csv** into the same folder. Both senders only need Python and an internet connection. Enter the replay token at the hidden prompt when asked. The PC does not use a device certificate in this workflow.

**Simulation** uses the cloud Tasks Overview and Live Tracking pages. With the motor supply off, run:

```powershell
python .\remote_sender.py --flight-url https://dk3no3levtj8b.cloudfront.net/api/flights --flights .\flights.csv --tug .\tug.csv --interval 3 --sample-start (Get-Date -Format 'yyyy-MM-ddTHH:mm:sszzz')
```

**Hardware demo** uses the same Tasks Overview, Live Tracking, Alerts, and Task Analysis pages as the replay. The device appears as tug T04. Flash both current sketches, test their MQTT and serial exchange with motor power off, and set the tug on the starting line. The ESP8266 must use its own active IoT certificate with Connect for `esp8266-lab01`, Subscribe and Receive for `lab/esp8266-lab01/commands`, and Publish for `lab/esp8266-lab01/events` and `lab/esp8266-lab01/sensors`. Provision that policy separately if needed. Then clear the route, enable the motor supply when ready, and run:

```powershell
python .\hardware_sender.py --flights .\hardware_flights.csv
```

The hardware sender uses LABFL201 by default. Use `--flight-id LABFL202` or `--flight-id LABFL203` to run a different physical flight. The sender checks readiness before assigning BHS03 â†’ A2 to T04. The regular sender continues to use the original two CSVs. T04 appears on the same schematic as T01â€“T03. Its marker advances at confirmed route milestones. Loading and unloading are represented on the dashboard. T04 tasks and their alerts also appear in Dispatch Audit.

The lab route is 400 cm to BHS03, a 10-second pause, then 400 cm to A2. T04 stops at A2 and reports delivery. Manually place it at the start before sending the next task. The dashboard requires no starting-position confirmation.

After a cancel or fault, also reposition the tug before sending another task. Use the physical motor cutoff for an immediate stop. An admin can reset demo records after T04 finishes or stops. Reset sends no command to the tug.
