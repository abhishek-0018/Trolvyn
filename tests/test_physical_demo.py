import unittest
from unittest.mock import patch

from backend.physical_demo import CloudPhysicalDemo, DEVICE, HardwareRun


class PhysicalDemoTests(unittest.TestCase):
    def setUp(self):
        self.published = []
        self.run = HardwareRun(lambda cmd: self.published.append(cmd) or True)
        self.run.online = True
        self.run.start({"collection": "BHS01", "stand": "A1", "uld_id": "ULD01", "flight_id": "FL101"})
        self.task = self.published[0]["task_id"]

    def event(self, name, seq, **extra):
        self.run.receive({"device_id": DEVICE, "task_id": self.task, "event": name, "seq": seq, **extra})

    def test_obstacle_and_full_delivery_timeline(self):
        self.event("TASK_ACCEPTED", 1)
        self.event("TO_PICKUP", 2)
        self.event("OBSTACLE_STOP", 3, front_mm=90)
        self.assertIn("90 mm", self.run.snapshot()["task"]["status"])
        self.run.action("RESUME")
        self.event("RESUMED", 4)
        self.event("AT_COLLECTION", 5)
        self.event("TO_STAND", 6)
        with patch("backend.physical_demo.time.time", return_value=100):
            self.event("AT_STAND", 7)
            self.assertEqual(self.run.snapshot()["task"]["status"], "Unloading (simulated)")
        with patch("backend.physical_demo.time.time", return_value=104):
            self.assertEqual(self.run.snapshot()["task"]["event"], "COMPLETE")
        self.assertIn("Loading complete (simulated)", self.run.snapshot()["events"])

    def test_cancel_waits_for_device_and_ignores_late_progress(self):
        self.event("TASK_ACCEPTED", 1)
        self.run.action("CANCEL")
        self.assertEqual(self.published[-1]["command"], "CANCEL")
        self.event("TO_PICKUP", 2)
        self.assertTrue(self.run.snapshot()["task"]["cancel_pending"])
        self.event("CANCELED", 3)
        self.assertEqual(self.run.snapshot()["task"]["status"], "Canceled — tug confirmed")
        with self.assertRaises(ValueError):
            self.run.action("RESUME")
        self.run.action("RESET")
        self.event("READY", 4)
        self.assertEqual(self.run.snapshot()["task"]["event"], "READY")

    def test_progress_events_can_arrive_out_of_order(self):
        self.event("TO_PICKUP", 2)
        self.assertEqual(self.run.snapshot()["task"]["event"], "")
        self.event("TASK_ACCEPTED", 1)
        self.assertEqual(self.run.snapshot()["task"]["event"], "TO_PICKUP")

    def test_ack_timeout_is_recorded_once_and_resolves_on_late_acknowledgment(self):
        deadline = self.run.task["ack_deadline"]
        with patch("backend.physical_demo.time.time", return_value=deadline - 0.001):
            self.assertNotIn("alerts", self.run.snapshot()["task"])
        with patch("backend.physical_demo.time.time", return_value=deadline):
            for _ in range(2):
                alerts = self.run.snapshot()["task"]["alerts"]
                self.assertEqual([item["code"] for item in alerts], ["TUG_ACK_TIMEOUT"])
                self.assertNotIn("resolved_at", alerts[0])
            self.event("TASK_ACCEPTED", 1)
        self.assertIn("resolved_at", self.run.snapshot()["task"]["alerts"][0])

    def test_readiness_timeout_is_distinct_and_resolves_on_probe_reply(self):
        self.run.task.update(event="PREPARING", probe_deadline=112)
        with patch("backend.physical_demo.time.time", return_value=111.999):
            self.assertNotIn("alerts", self.run.snapshot()["task"])
        with patch("backend.physical_demo.time.time", return_value=112):
            for _ in range(2):
                alerts = self.run.snapshot()["task"]["alerts"]
                self.assertEqual([a["code"] for a in alerts], ["TUG_READY_TIMEOUT"])
                self.assertNotIn("resolved_at", alerts[0])
            self.event("READY_TO_START", 1)
        task = self.run.snapshot()["task"]
        self.assertEqual(task["event"], "READY_TO_START")
        self.assertIn("resolved_at", task["alerts"][0])

    def test_cloud_launch_requires_fresh_readiness_and_persists_cancel(self):
        try:
            import boto3
            from moto import mock_aws
        except ImportError:
            self.skipTest("Install infra/requirements-test.txt for DynamoDB emulation")
        with mock_aws():
            client = boto3.client("dynamodb", region_name="ap-south-1")
            client.create_table(
                TableName="physical-demo", BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            )
            published = []
            web = CloudPhysicalDemo(client, "physical-demo", published.append)
            iot = CloudPhysicalDemo(client, "physical-demo")
            task = web.prepare({"collection": "BHS01", "stand": "A1", "uld_id": "ULD01", "flight_id": "FL101"})
            self.assertEqual(published[-1]["command"], "PROBE")
            with self.assertRaisesRegex(ValueError, "readiness"):
                web.launch(task)

            def event(name, seq):
                iot.update(lambda run: run.receive({"device_id": DEVICE, "task_id": task, "event": name, "seq": seq}))

            event("READY_TO_START", 1)
            web.launch(task)
            self.assertEqual(published[-1]["command"], "START_TASK")
            with self.assertRaisesRegex(ValueError, "return it to the start"):
                web.begin_reset()
            event("TASK_ACCEPTED", 2)
            event("TO_PICKUP", 3)
            event("OBSTACLE_STOP", 4)
            acknowledgment = web.acknowledge(task, 4, {"name": "Lab Operator"})
            self.assertEqual(acknowledgment["acknowledged_by"], "Lab Operator")
            saved_alert = web.update(lambda run: run.snapshot())["task"]["alerts"][0]
            self.assertEqual(saved_alert["acknowledged_by"], "Lab Operator")
            self.assertIsNone(saved_alert.get("resolved_at"))
            with self.assertRaisesRegex(ValueError, "no longer active"):
                web.control("cancel", "LAB-old")
            web.control("cancel", task)
            self.assertEqual(published[-1]["command"], "CANCEL")
            event("TO_PICKUP", 5)
            event("CANCELED", 6)
            state = web.update(lambda run: run.snapshot())
            self.assertEqual(state["task"]["event"], "CANCELED")
            self.assertFalse(state["task"]["cancel_pending"])
            web.control("reset", task)
            event("READY", 7)
            web.update(lambda run: run.history.append({"id": "LAB-previous"}))
            web.begin_reset()
            state = web.update(lambda run: run.snapshot())
            self.assertIsNone(state["task"])
            self.assertEqual(state["history"], [])
            with self.assertRaisesRegex(ValueError, "reset is in progress"):
                web.prepare({})
            web.finish_reset()
            pending = web.prepare({"collection": "BHS01", "stand": "A1", "uld_id": "ULD01", "flight_id": "FL101"})
            web.control("cancel", pending)
            self.assertTrue(web.update(lambda run: run.snapshot())["task"]["cancel_pending"])
            web.begin_reset()
            self.assertIsNone(web.update(lambda run: run.snapshot())["task"])
            web.finish_reset()
