import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import URLError

from backend.replay import build_command_message, build_task_messages
from device.virtual_esp32 import ACK_FIELDS, DeviceReplay, read_message
from scripts.replay_aws import run
from scripts.replay_demo import ROOT, demo_events, http_sender


class DeviceReplayTests(unittest.TestCase):
    def test_flight_retry_resends_the_identical_row(self):
        with (
            patch("scripts.replay_demo.urlopen", side_effect=[
                URLError(ConnectionResetError("transient reset")), BytesIO(b'{"accepted": true}'),
            ]) as send,
            patch("scripts.replay_demo.sleep"),
        ):
            sender = http_sender("https://local.example", "fixture", attempts=2)
            self.assertTrue(sender("flight", "fixture row")["accepted"])
        self.assertEqual(send.call_count, 2)
        self.assertEqual([call.args[0].data for call in send.call_args_list], [b"fixture row"] * 2)

    def test_start_waits_for_route_and_stop_resume_preserves_position(self):
        published = []
        device = DeviceReplay(lambda *message: published.append(message))
        task = {"task_id": "TASK002", "uld_uid": "04A1B206", "tug_id": "T01", "stand": "A2"}

        def command(action):
            device.receive("command", build_command_message(task, action)["payload"])

        command("START")
        self.assertEqual(read_message(published[-1][1], ACK_FIELDS)["ack"], "ROUTE_REQUIRED")
        for step in build_task_messages(task, (ROOT / "routes.csv").read_text()):
            device.receive("task", step["payload"])
        command("START")
        self.assertEqual(read_message(published[-1][1], ACK_FIELDS)["ack"], "STARTED")
        self.assertEqual(device.emit_next()["alert_code"], "ULD_MISMATCH")
        self.assertEqual(published[-1][2], 1)
        command("STOP")
        self.assertIsNone(device.emit_next())
        command("RESUME")
        resumed = device.emit_next()
        self.assertEqual((resumed["rfid_uid"], resumed["dist_mm"]), ("04A1B206", "806"))
        self.assertEqual(published[-1][2], 0)
        for _ in range(3):
            device.emit_next()
        command("START")
        self.assertIsNone(device.emit_next())

    def test_external_scheduler_drives_t01_assignments_through_device(self):
        messages = []
        accepted = []
        device = DeviceReplay(lambda *message: messages.append(message))
        gateway = Mock()
        gateway.publish.side_effect = lambda **kwargs: device.receive(
            kwargs["topic"].rsplit("/", 1)[-1], kwargs["payload"].decode())
        session = Mock()
        session.client.return_value = gateway

        class ControlledTug:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def emit_task_sample(self, task):
                self.assert_active(task)
                device.emit_next()

            @staticmethod
            def assert_active(task):
                assert device.active == task

        def play(data_dir, send):
            for _, kind, _, payload in demo_events(data_dir):
                send(kind, payload)

        outputs = {"IotEndpoint": "local.example", "FlightApiUrl": "https://local.example/api/flights"}
        with (
            patch("scripts.replay_aws.VirtualESP32", return_value=ControlledTug()),
            patch("scripts.replay_aws.stack_info", return_value=(outputs, {"FlightTokenParameter": "/local"})),
            patch("scripts.replay_aws.flight_sender", return_value=lambda _, payload: accepted.append(payload)),
            patch("scripts.replay_aws.replay_events", side_effect=play),
        ):
            run(session, "local", ROOT)
        self.assertEqual(len(accepted), 49)
        self.assertEqual(gateway.publish.call_count, 13)
        self.assertEqual(len([item for item in messages if item[0] == "ack"]), 3)
        self.assertEqual(len([item for item in messages if item[0] == "data"]), 18)
