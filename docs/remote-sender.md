# Send the demo from a separate machine

After the HTTPS telemetry endpoint is deployed, copy `scripts/remote_sender.py`, `data/flights.csv`, and `data/tug.csv` to the sending machine. The default HTTPS mode uses Python's standard library. Run this from the folder containing all three files:

```powershell
python .\remote_sender.py --flight-url https://dk3no3levtj8b.cloudfront.net/api/flights --interval 3
```

Paste the existing flight API bearer token at the masked prompt, or provide it as `TROLVYN_REPLAY_TOKEN` through your secret store. The same token authorizes both routes. The HTTPS sender does not need certificates, extra Python packages, or AWS credentials.

Use `--flights` and `--tug` for different file paths. The sender alternates 49 flight rows and 49 tug rows. With `--interval 3`, the run takes about five minutes plus network time. An accepted flight row is required before sending its paired tug row.

For the optional mid-return demo, add `--mid-return-demo` to a fresh HTTPS replay. Keep the three-second interval. The sender submits the first TASK007 flight after TASK006 delivers and gives that return a longer animation so you can see the tug turn toward the new task. The source CSVs stay intact.

On the operator workspace, new tasks wait up to ten seconds for an inline assignment. Choose **Use automatic assignment** to let the planner act sooner. A task stays in **Waiting** until an eligible tug can take it. The optional mid-return demo uses automatic assignment from the start to preserve the visible handoff timing.

When an unfinished task is requeued after a fault, the HTTPS sender checks for the model's new assignment. The fault stays on the original tug's record. The sender plays a simulated retry for the same task and ULD on the replacement tug once the planner assigns it.

The flight API stores flight rows and plans one task per case from its first ULD. With model dispatch enabled, a task stays queued until the model selects an eligible tug. The HTTPS sender buffers telemetry for queued tasks and retries their existing flight rows. It uses the assigned tug from each flight receipt and starts simulated battery levels at 95%. The server forwards each telemetry row to that tug's `trolvyn/<tug_id>/data` topic. Both source CSVs are preserved. Task 008 transfers an arrival ULD from A3 to baggage handling.

Use the updated HTTPS sender to replay assignments across all three tugs. A certificate-based sender is bound to its registered tug identity.

Resending identical flight rows uses their existing keys. The two-stand flight CSV assigns FL102 and FL105 to A2. On a stack with the original A1 assignments already stored, those changed flight rows require a data migration or a fresh dataset before replay. For a fresh telemetry simulation, add `--sample-start '2026-12-14T11:00:00+05:30'` to the command. Replace the example with a time later than the latest stored tug sample. The option shifts the outgoing sample timestamps in memory, keeps their relative spacing and the configured send cadence, and preserves both CSVs.

To reset a deployed demo, stop the sender and sign in as an admin. In **Dispatch Audit → Demo data**, choose **Reset demo** and confirm with the replay API token. Reset clears the replay records and Dispatch Audit history in DynamoDB. The table resources, dashboard users, and CloudWatch logs remain available.

The dashboard distinguishes the simulated device sample time from the UTC receipt time recorded by the IoT Lambda. Historical dashboard rows without a recorded receipt show a blank receipt. CloudWatch can still show receipt times for earlier rows when the corresponding logs are available.

## Task analysis and logs

The updated frontend adds `/analysis` and a Flight tasks table. The analysis counts `DONE` as completed and shows other stored statuses under Not completed, including jobs that are still underway. Each task shows its assigned ULD, route, latest status time in IST, and recorded alerts.

| Source | Timestamp and correlation |
|---|---|
| Remote sender stdout | JSON for each accepted flight row or MQTT send. Includes UTC `timestamp`, task ID, and the tug `sample_timestamp`. |
| IoT Core MQTT test client | Subscribe to `trolvyn/T01/data` to inspect each CSV row and its embedded `ts`. |
| CloudWatch `/aws/lambda/trolvyn-step4-live-iot` | `iot_ingest` JSON in the telemetry Lambda. Includes `received_at`, `sample_timestamp`, topic, task ID, state, alert, duplicate flag, and trace ID for newly stored rows. |
| CloudWatch `/trolvyn/trolvyn-step4-live/ec2` | `flight_ingest` after flight storage. `tug_published` or `tug_publish_failed` for HTTPS telemetry, with request ID, task, sample time, and HTTP receipt time. |

The [Task analysis page](https://dk3no3levtj8b.cloudfront.net/analysis) and enhanced logs are deployed on the live stack. Open the dashboard and choose **Task analysis** after signing in.
