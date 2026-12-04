import hashlib
import hmac
from base64 import b64decode
from io import BytesIO
import json
import tempfile
import time
import unittest
import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path
from scripts.qq_bridge import Bridge, make_handler
from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness
from urllib.parse import parse_qs, urlsplit
from core.system_coordinator import SystemCoordinator


BOT_ID = 100
PEER_ID = 200


class QQBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = dict(self_id=BOT_ID, peer_id=PEER_ID, event_token="test",
                        qq_token="test", qq_url="http://qq", elysia_url="http://elysia",
                        database=str(Path(self.tmp.name) / "events.db"))
        self.calls = []
        def transport(url, token, payload):
            self.calls.append((url, payload))
            return {"reply": "hello [CQ:at,qq=all]"} if url.endswith("/chat") else {"status": "ok", "retcode": 0}
        self.bridge = Bridge(self.cfg, transport)

    def tearDown(self):
        self.bridge.db.close()
        self.tmp.cleanup()

    def event(self, **changes):
        value = dict(post_type="message", message_type="private", self_id=BOT_ID,
                     user_id=PEER_ID, message_id=123, time=time.time(),
                     message=[{"type": "text", "data": {"text": "hello"}}])
        value.update(changes)
        return json.dumps(value).encode()

    def accept(self, raw):
        signature = "sha1=" + hmac.new(b"test", raw, hashlib.sha1).hexdigest()
        return self.bridge.accept(raw, signature)

    def test_signature_and_scope(self):
        self.assertEqual(self.bridge.accept(self.event(), "wrong"), 403)
        self.assertEqual(self.bridge.accept(self.event(), "é"), 403)
        self.assertEqual(self.accept(b"[]"), 400)
        for changes in [dict(user_id=BOT_ID), dict(user_id=1), dict(self_id=1),
                        dict(message_type="group"), dict(time=time.time()-600),
                        dict(message="[CQ:at,qq=all]"), dict(message=[{"type": "image"}])]:
            self.assertEqual(self.accept(self.event(**changes)), 200)
        self.assertFalse(self.bridge.process_one())
        self.assertEqual(self.calls, [])

    def test_private_image_is_resized_and_stripped_before_upload(self):
        from PIL import Image, UnidentifiedImageError
        from scripts.qq_image import download_image

        source = BytesIO()
        image = Image.new("RGB", (1280, 96), "pink")
        exif = Image.Exif()
        exif[270] = "private metadata"
        image.save(source, "PNG", exif=exif)
        url = "https://multimedia.nt.qq.com.cn/image"
        with patch("scripts.qq_image.image_bytes", return_value=source.getvalue()):
            payload = download_image(url)
        with Image.open(BytesIO(b64decode(payload.split(",", 1)[1]))) as decoded:
            self.assertEqual(max(decoded.size), 1024)
            self.assertFalse(decoded.getexif())
        with patch("scripts.qq_image.image_bytes", return_value=b"\x89PNG\r\n\x1a\n"):
            with self.assertRaises(UnidentifiedImageError):
                download_image(url)

    def test_dedup_route_and_plain_text(self):
        raw = self.event()
        self.accept(raw)
        self.accept(raw)
        self.assertTrue(self.bridge.process_one())
        self.accept(raw)
        self.assertFalse(self.bridge.process_one())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][1]["conversation_id"], f"qq:private:{PEER_ID}")
        self.assertEqual(self.calls[1][1], {"user_id": PEER_ID,
            "message": [{"type": "text", "data": {"text": "hello [CQ:at,qq=all]"}}]})
        self.assertEqual(self.bridge.db.execute("SELECT text,state FROM events").fetchone(), ("", "sent"))

    def test_ambiguous_failure_is_not_retried(self):
        def fail(*args):
            raise TimeoutError()
        self.bridge.transport = fail
        raw = self.event()
        self.accept(raw)
        self.assertTrue(self.bridge.process_one())
        self.accept(raw)
        self.assertFalse(self.bridge.process_one())
        self.assertEqual(self.bridge.db.execute("SELECT state FROM events").fetchone()[0], "failed")

    def test_restart_preserves_dedup(self):
        raw = self.event()
        self.accept(raw)
        self.bridge.process_one()
        self.bridge.db.close()
        self.bridge = Bridge(self.cfg)
        self.accept(raw)
        self.assertFalse(self.bridge.process_one())

    def test_sleep_reply_survives_bridge_restart_and_is_sent_once(self):
        harness = SystemHarness()
        self.addCleanup(harness.close)
        api = ElysiaHTTPServer(system=harness.system)
        sent = []

        def transport(url, token, payload=None, **kwargs):
            path = urlsplit(url)
            if path.path == "/chat":
                return api.handle_chat(**payload)[1]
            if path.path == "/history":
                return api.handle_history(**{k: v[0] for k, v in parse_qs(path.query).items()})[1]
            sent.append(payload["message"][0]["data"]["text"])
            return {"status": "ok", "retcode": 0}

        harness.system.sleep.state_machine.force("LIGHT_SLEEP")
        self.bridge.transport = transport
        self.accept(self.event())
        self.assertTrue(self.bridge.process_one())
        self.assertEqual(len(sent), 1)
        self.bridge.db.close()
        self.bridge = Bridge(self.cfg, transport)
        self.bridge.deliver_waiting()
        self.assertEqual(len(sent), 1)
        self.assertEqual(harness.elysia.wake()["resumed_messages"], 1)
        for index in range(55):
            harness.system.conversation.record_proactive(str(index), self.bridge.conversation_id)
        self.bridge.deliver_waiting()
        self.bridge.deliver_waiting()
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.bridge.db.execute("SELECT state FROM events").fetchone()[0], "sent")

    def test_private_worker_recovers_after_queue_read_error(self):
        with patch.object(self.bridge, "process_one",
                          side_effect=[RuntimeError("temporary"), True, KeyboardInterrupt]) as process, \
                patch("scripts.qq_bridge.time.sleep") as sleep:
            with self.assertRaises(KeyboardInterrupt):
                self.bridge.worker()
        self.assertEqual(process.call_count, 3)
        sleep.assert_called_once_with(3)

    def test_crash_during_chat_submission_recovers_after_both_databases_reopen(self):
        harness = SystemHarness()
        self.addCleanup(harness.close)
        system = harness.system
        api = ElysiaHTTPServer(system=system)
        sent = []
        history_gate = threading.Barrier(2, timeout=5)

        def transport(url, token, payload=None, **kwargs):
            path = urlsplit(url)
            if path.path == "/chat":
                self.assertTrue(api.handle_chat(**payload)[1]["queued"])
                raise KeyboardInterrupt
            if path.path == "/history":
                result = api.handle_history(**{k: v[0] for k, v in parse_qs(path.query).items()})[1]
                history_gate.wait()
                return result
            sent.append(payload)
            return {"status": "ok", "retcode": 0}

        system.sleep.state_machine.force("LIGHT_SLEEP")
        self.bridge.transport = transport
        self.accept(self.event())
        with self.assertRaises(KeyboardInterrupt):
            self.bridge.process_one()
        system.shutdown()
        harness.system = SystemCoordinator(harness.settings)
        harness.system.startup()
        api = ElysiaHTTPServer(system=harness.system)
        if harness.system.sleep.sleeping:
            harness.system.elysia.wake()
        self.bridge.db.close()
        self.bridge = Bridge(self.cfg, transport)

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.bridge.deliver_waiting) for _ in range(2)]
            for job in jobs:
                job.result(timeout=6)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.bridge.db.execute("SELECT state FROM events").fetchone()[0], "sent")

    def test_poll_recovers_only_peer_and_deduplicates_callback(self):
        raw = self.event()
        self.accept(raw)
        events = [json.loads(raw), json.loads(self.event(message_id=124)),
                  json.loads(self.event(message_id=125, user_id=1)),
                  json.loads(self.event(message_id=126, time=time.time()-600))]
        def history(url, token, payload, *, timeout):
            self.assertEqual(payload, {"user_id": PEER_ID, "count": 20})
            self.assertEqual(timeout, 5)
            return {"status": "ok", "retcode": 0, "data": {"messages": events}}
        self.bridge.transport = history
        with patch("scripts.qq_bridge.time.sleep", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.bridge.poll()
        self.assertEqual(self.bridge.db.execute("SELECT id FROM events ORDER BY id").fetchall(),
                         [("123",), ("124",)])

    def test_health_degrades_when_live_poll_stops_making_progress(self):
        self.bridge.workers["poll"] = threading.current_thread()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.bridge))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for age, expected_status, expected_poll in (
                (None, 503, "waiting_for_success"), (30, 503, "stale"), (0, 200, "ok"),
            ):
                self.bridge.last_poll_success = None if age is None else time.monotonic() - age
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    connection.request("GET", "/health")
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected_status)
                    payload = json.load(response)
                    self.assertTrue(payload["workers_ok"])
                    self.assertEqual(payload["private_poll"], expected_poll)
                finally:
                    connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_real_chunked_http_callback(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.bridge))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            raw = self.event()
            sig = "sha1=" + hmac.new(b"test", raw, hashlib.sha1).hexdigest()
            for signature, expected in [(sig, 200), ("wrong", 403)]:
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                connection.request("POST", "/events", body=iter([raw[:17], raw[17:]]),
                                   headers={"X-Signature": signature}, encode_chunked=True)
                response = connection.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
                connection.close()
            self.assertEqual(self.bridge.db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_image_recovery_checks_peer_and_replies_once(self):
        self.cfg["images_enabled"] = True
        url = "https://multimedia.nt.qq.com.cn/image"
        event = json.loads(self.event(time=time.time() - 600, message=[
            {"type": "image", "data": {"url": url}},
            {"type": "text", "data": {"text": "看图"}},
        ]))
        self.bridge.accept_event(event)
        self.assertFalse(self.bridge.process_one())
        self.bridge.accept_event(event, recover_image=True)
        self.bridge.accept_event(event, recover_image=True)
        original_transport = self.bridge.transport

        def transport(endpoint, token, payload):
            if endpoint.endswith("/get_msg"):
                self.assertEqual(payload, {"message_id": 123})
                return {"status": "ok", "retcode": 0, "data": event}
            return original_transport(endpoint, token, payload)

        self.bridge.transport = transport
        with patch("scripts.qq_image.describe_image", return_value="图片回复") as describe:
            self.assertTrue(self.bridge.process_one())
            self.assertFalse(self.bridge.process_one())
            describe.assert_called_once_with(url, "看图", usage_directory=Path(self.cfg["database"]).parent,
                                             trace={"has_quote": False, "quote_found": False, "model_called": False})
        self.assertEqual(self.calls, [("http://qq/send_private_msg", {"user_id": PEER_ID,
            "message": [{"type": "text", "data": {"text": "图片回复"}}]})])


if __name__ == "__main__":
    unittest.main()
