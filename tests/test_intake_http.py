"""收带公报动作的 HTTP 契约与并发出刊。"""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from concurrent.futures import ThreadPoolExecutor
import unittest

from service.application import Application
from service.domain import workflow
from service.http_api import ApiServer


class IntakeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.app = Application(Path(directory.name) / "intake-api.sqlite3", workflow.configure,
                              workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def request(self, action, body, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", f"/v1/actions/{action}", json.dumps(body),
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_intake_actions_are_discoverable(self):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/actions")
        actions = json.loads(conn.getresponse().read())["actions"]
        for name in ("register-tape-intake", "publish-intake-gazette",
                     "read-tape-intake-totals", "read-intake-gazette",
                     "compare-intake-batch-issues"):
            self.assertIn(name, actions)

    def test_register_publish_and_read_gazette_over_http(self):
        batch = "http-batch"
        status, body = self.request("register-tape-intake", {
            "batch": batch, "issue": 1,
            "tapes": [
                {"station": "shore-fm", "language": "zh", "tape": "z1"},
                {"station": "shore-fm", "language": "zh", "tape": "z2"},
                {"station": "shore-fm", "language": "zh", "tape": "z3"},
                {"station": "shore-fm", "language": "es", "tape": "e1"},
            ]})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["accepted"], 4)
        headers = {"Idempotency-Key": "gazette-http-1"}
        first_status, first = self.request("publish-intake-gazette", {
            "batch": batch, "issue": 1, "stations": ["shore-fm"]}, headers)
        again_status, again = self.request("publish-intake-gazette", {
            "batch": batch, "issue": 1, "stations": ["shore-fm"]}, headers)
        self.assertEqual((first_status, again_status), (200, 200))
        self.assertFalse(first["replayed"])
        self.assertTrue(again["replayed"])
        entry = first["result"]["stations"][0]
        self.assertTrue(entry["total_suppressed"])
        self.assertIsNone(entry["total"])
        self.assertEqual(entry["language_counts"], {"zh": 3})
        status, published = self.request("read-intake-gazette", {
            "batch": batch, "issue": 1, "stations": ["shore-fm"]})
        self.assertEqual(status, 200)
        self.assertEqual(published["result"]["stations"], [entry])
        status, internal = self.request("read-tape-intake-totals", {
            "batch": batch, "issue": 1, "stations": ["shore-fm"]})
        self.assertEqual(status, 200)
        self.assertEqual(internal["result"]["stations"][0]["language_counts"],
                         {"es": 1, "zh": 3})

    def test_concurrent_gazette_publication_over_http(self):
        batch = "http-concurrent"
        self.request("register-tape-intake", {
            "batch": batch, "issue": 1,
            "tapes": [{"station": "pier-am", "language": "en", "tape": f"t-{n}"} for n in range(4)]})
        payload = {"batch": batch, "issue": 1, "stations": ["pier-am"]}

        def publish(editor):
            return self.request("publish-intake-gazette", payload,
                                {"Idempotency-Key": f"http-editor-{editor}"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(publish, range(4)))
        self.assertEqual({status for status, _ in responses}, {200})
        orders = sum(body["result"]["created"] for _, body in responses)
        self.assertEqual(orders, 1)
        with self.app.storage.connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM intake_gazettes WHERE batch=?", (batch,)).fetchone()[0], 1)

    def test_unknown_gazette_returns_404(self):
        status, body = self.request("read-intake-gazette", {
            "batch": "http-batch", "issue": 9, "stations": ["shore-fm"]})
        self.assertEqual((status, body["error"]["code"]), (404, "gazette_unknown"))
