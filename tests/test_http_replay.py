import threading
import unittest
from urllib.error import HTTPError

from backend.http_server import create_server
from backend.replay import MemoryStore
from scripts.replay_demo import ROOT, demo_events, http_sender, replay_events


class HttpReplayTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        routes = (ROOT / "routes.csv").read_text(encoding="utf-8")
        self.server = create_server(("127.0.0.1", 0), self.store, routes, token="demo-test")
        worker = threading.Thread(target=self.server.serve_forever)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def test_sender_posts_all_rows_to_receiver(self):
        elapsed = 0

        def advance(delay):
            nonlocal elapsed
            elapsed += delay

        replay_events(ROOT / "data", http_sender(self.url, "demo-test"),
                      clock=lambda: elapsed, wait=advance, output=lambda line: None)
        self.assertEqual(elapsed, 195)
        self.assertEqual(len(self.store.records("Flights")), 49)
        self.assertEqual(len(self.store.records("Telemetry")), 49)
        self.assertEqual([task["status"] for task in self.store.records("Tasks")],
                         ["DONE", "DONE", "RETURNING", "FAULT", "DONE", "DONE", "DONE", "DONE"])

    def test_receiver_rejects_unauthorized_or_premature_rows(self):
        events = list(demo_events(ROOT / "data"))
        with self.assertRaises(HTTPError) as unauthenticated:
            http_sender(self.url)("flight", events[0][3])
        self.assertEqual(unauthenticated.exception.code, 401)
        unauthenticated.exception.close()
        send = http_sender(self.url, "demo-test")
        with self.assertRaises(HTTPError) as premature:
            send("tug", events[1][3])
        self.assertEqual(premature.exception.code, 400)
        premature.exception.close()
        self.assertEqual(send("flight", events[0][3])["messages_staged"], 4)
        self.assertFalse(send("tug", events[1][3])["duplicate"])
        self.assertTrue(send("tug", events[1][3])["duplicate"])
