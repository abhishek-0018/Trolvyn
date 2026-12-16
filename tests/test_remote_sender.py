import unittest
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.remote_sender import FLIGHT_FIELDS, TUG_FIELDS, csv_packet, main, read_rows, send_rows, shift_samples


DATA = Path(__file__).resolve().parents[1] / "data"


class RemoteSenderTests(unittest.TestCase):
    def test_queued_encoder_case_replays_delivery_with_replacement_before_next_task(self):
        flights = read_rows(DATA / "flights.csv", FLIGHT_FIELDS)
        samples = read_rows(DATA / "tug.csv", TUG_FIELDS)
        sent = []
        fault_requests = 0

        def flight(row):
            nonlocal fault_requests
            recovered = any(r["task_id"] == "TASK004" and r["state"] == "DONE" for r in sent)
            if row["case_id"] == "ENCODER_FAULT":
                fault_requests += 1
                if any(r["task_id"] == "TASK004" and r["state"] == "FAULT" for r in sent):
                    return {"assigned_tug": "T02", "failed_tugs": ["T01"],
                            "status": "DONE" if recovered else "PLANNED", "fault_retry_enabled": True}
                return {"assigned_tug": "T01" if fault_requests > 5 else None, "fault_retry_enabled": True}
            if row["case_id"] == "OBSTACLE":
                return {"assigned_tug": "T02" if recovered else None}
            return {"assigned_tug": "T03"}

        with patch("scripts.remote_sender.log") as log:
            pending = send_rows(flights, samples, 3, flight, lambda row: sent.append(row) or {},
                                wait=Mock(), follow_assignment=True)
        self.assertEqual(pending, 0)
        recovery = [r for r in sent if r["task_id"] == "TASK004" and r["tug_id"] == "T02"]
        self.assertEqual([r["state"] for r in recovery], ["TO_PICKUP", "SCANNING", "TO_STAND", "UNLOADING", "DONE"])
        assigned_uld = next(r["uld_uid"] for r in flights if r["case_id"] == "ENCODER_FAULT")
        self.assertEqual(recovery[1]["rfid_uid"], assigned_uld)
        self.assertEqual(recovery[3]["rfid_uid"], assigned_uld)
        next_job = next(r for r in sent if r["task_id"] == "TASK005")
        self.assertEqual(next_job["tug_id"], "T02")
        self.assertLess(sent.index(recovery[-1]), sent.index(next_job))
        log.assert_any_call("fault_retry_delivered", task_id="TASK004", assigned_tug="T02")

    def test_cli_defaults_to_two_https_endpoints_without_mqtt(self):
        origin = "https://example.invalid"
        argv = ["remote_sender.py", "--flight-url", origin + "/api/flights",
                "--flights", str(DATA / "flights.csv"), "--tug", str(DATA / "tug.csv")]
        with (patch.object(sys, "argv", argv),
              patch.dict("os.environ", {"TROLVYN_REPLAY_TOKEN": "fixture"}),
              patch("scripts.remote_sender.send_over_mqtt") as mqtt,
              patch("scripts.remote_sender.post_row", return_value={"accepted": True, "assigned_tug": "T03"}) as post,
              patch("scripts.remote_sender.sleep") as wait,
              patch("scripts.remote_sender.log")):
            # Supply the fake clock on the actual send loop.
            with patch("scripts.remote_sender.send_rows",
                       side_effect=lambda *args, **kwargs: send_rows(*args, wait=wait, **kwargs)):
                main()
        mqtt.assert_not_called()
        calls = list(post.call_args_list)
        parked_index = next(i for i, call in enumerate(calls)
                            if call.args[4].get("state") == "PARKED" and call.args[4]["case_id"] == "ULD_MISSING")
        scan, parked = (call.args[4] for call in calls[parked_index - 1:parked_index + 1])
        self.assertEqual(scan["alert_code"], "ULD_MISSING")
        self.assertEqual((datetime.fromisoformat(parked["ts"]) -
                          datetime.fromisoformat(scan["ts"])).total_seconds(), 3)
        calls[parked_index:parked_index + 2] = reversed(calls[parked_index:parked_index + 2])
        self.assertEqual([call.args[1] for call in calls],
                         [origin + "/api/flights", origin + "/api/telemetry"] * 49)
        self.assertEqual([call.args for call in wait.call_args_list], [(3,)] * 98)
        self.assertTrue(all(call.args[4]["tug_id"] == "T03" for call in post.call_args_list
                            if call.args[1].endswith("/api/telemetry")))

    def test_handoff_demo_tags_only_the_delivered_task006_row(self):
        from backend.replay import parse_tug_row

        flights = read_rows(DATA / "flights.csv", FLIGHT_FIELDS)
        samples = read_rows(DATA / "tug.csv", TUG_FIELDS)
        sent = []
        wait = Mock()
        with patch("scripts.remote_sender.log"):
            send_rows(flights, samples, 3, lambda _: {"assigned_tug": "T03"},
                      lambda row: sent.append(row) or {}, wait=wait,
                      follow_assignment=True, mid_return_demo=True)
        tagged = [row for row in sent if row.get("demo_handoff")]
        self.assertEqual(len(tagged), 1)
        self.assertEqual((tagged[0]["task_id"], tagged[0]["state"]), ("TASK006", "DONE"))
        self.assertIs(parse_tug_row(csv_packet(list(tagged[0]), tagged[0]).decode())["demo_handoff"], True)
        self.assertEqual(sent[sent.index(tagged[0]) + 1]["task_id"], "TASK007")
        missing_scan = next(i for i, row in enumerate(sent) if row["alert_code"] == "ULD_MISSING")
        scan, parked = sent[missing_scan:missing_scan + 2]
        self.assertEqual(parked["state"], "PARKED")
        self.assertEqual(parked["task_id"], scan["task_id"])
        self.assertEqual((datetime.fromisoformat(parked["ts"]) -
                          datetime.fromisoformat(scan["ts"])).total_seconds(), 3)
        self.assertLess(missing_scan, sent.index(tagged[0]))
        self.assertGreater(next(i for i, row in enumerate(sent)
                                if (row["task_id"], row["state"]) == ("TASK005", "DONE")),
                           sent.index(tagged[0]) + 1)
        self.assertTrue(all("demo_handoff" not in row for row in samples))
        self.assertEqual(wait.call_count, 98)

    def test_sample_start_shifts_timestamps_without_changing_input_rows(self):
        original = read_rows(DATA / "tug.csv", TUG_FIELDS)[:2]
        shifted = shift_samples(original, "2026-12-14T11:00:00+05:30")
        self.assertEqual([row["ts"] for row in shifted],
                         ["2026-12-14T05:30:00+00:00", "2026-12-14T05:30:05+00:00"])
        self.assertEqual(original[0]["ts"], "2026-12-14T10:00:00+05:30")
        self.assertEqual(shifted[0], {**original[0], "ts": shifted[0]["ts"]})
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            shift_samples(original, "2026-12-14T11:00:00")

    def test_alternates_all_rows_after_five_second_waits(self):
        events = []
        flights = read_rows(DATA / "flights.csv", FLIGHT_FIELDS)
        tug = read_rows(DATA / "tug.csv", TUG_FIELDS)

        def flight(row):
            events.append(("flight", row["uld_id"]))
            return {"accepted": True, "trace_id": "receipt"}

        def telemetry(row):
            events.append(("tug", row["ts"]))
            return 1 if row["alert_code"] else 0

        with patch("scripts.remote_sender.log") as log:
            send_rows(flights, tug, 5, flight, telemetry, wait=lambda seconds: events.append(("wait", seconds)))
        self.assertEqual(events, [
            event for plan, sample in zip(flights, tug)
            for event in [("wait", 5), ("flight", plan["uld_id"]), ("wait", 5), ("tug", sample["ts"])]
        ])
        self.assertEqual(log.call_count, 98)
        self.assertTrue(any(call.args == ("mqtt_puback",) for call in log.call_args_list))
        self.assertTrue(csv_packet(TUG_FIELDS, tug[0]).startswith(b"case_id,ts,"))

    def test_rejects_unpaired_cases_before_any_send(self):
        wait, send = Mock(), Mock()
        with self.assertRaisesRegex(ValueError, "must align"):
            send_rows([{"case_id": "NORMAL"}], [{"case_id": "OBSTACLE", "tug_id": "T01"}],
                      5, send, send, wait=wait)
        wait.assert_not_called()
        send.assert_not_called()
