import io
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from core.heartbeat import Heartbeat
from server.http_api import ElysiaHTTPServer, ws_read_frame
from tests.test_ws_server import _client_frame


class AuditFixTests(unittest.TestCase):
    def test_close_does_not_close_database_when_heartbeat_is_busy(self):
        server = ElysiaHTTPServer.__new__(ElysiaHTTPServer)
        server.system = Mock()
        server._owns_system = True
        server._http = None
        server._shutdown_lock = threading.Lock()
        server._shutdown_started = False
        server._shutdown_complete = threading.Event()
        server.heartbeat = Mock()
        release = threading.Event()
        stop_attempts = iter((False, True))

        def stop(timeout):
            if not next(stop_attempts):
                raise TimeoutError("busy")
            release.wait()

        server.heartbeat.stop.side_effect = stop
        try:
            server.close()
            server.system.shutdown.assert_not_called()
        finally:
            release.set()
        self.assertTrue(server._shutdown_complete.wait(2))
        server.system.shutdown.assert_called_once()

    def test_invalid_client_frames_rejected(self):
        for frame in (b'\x81\x02{}', b'\x09\x80', b'\xc1\x80', b'\x89\xfe'):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                ws_read_frame(io.BytesIO(frame), require_mask=True)

    def test_business_error_is_redacted_and_connection_continues(self):
        server = ElysiaHTTPServer.__new__(ElysiaHTTPServer)
        server._ws_sessions_lock = threading.Lock()
        server._ws_sessions = {}
        server.handle_chat = Mock(side_effect=RuntimeError('secret-content'))
        server._ws_send_json = Mock()
        handler = Mock()
        handler.rfile = io.BytesIO(
            _client_frame(json.dumps({'type': 'chat', 'message': 'hi', 'client_message_id': 'c1'}).encode())
            + _client_frame(b'{"type":"ping"}')
        )
        server._ws_receive(handler)
        responses = [call.args[1] for call in server._ws_send_json.call_args_list]
        self.assertEqual(responses[0]['type'], 'error')
        self.assertEqual(responses[0]['client_message_id'], 'c1')
        self.assertNotIn('secret-content', str(responses))
        self.assertEqual(responses[1], {'type': 'pong'})

    def test_invalid_utf8_closes_before_dispatch(self):
        server = ElysiaHTTPServer.__new__(ElysiaHTTPServer)
        server._ws_send_frame = Mock()
        server._ws_dispatch = Mock()
        server._ws_receive(SimpleNamespace(rfile=io.BytesIO(_client_frame(b'\xff'))))
        server._ws_dispatch.assert_not_called()
        self.assertEqual(server._ws_send_frame.call_args.args[1:], (b'\x03\xef', 8))

    def test_stop_timeout_is_bounded_and_retry_succeeds(self):
        settings = SimpleNamespace(heartbeat_tick_seconds=1, heartbeat_decay_interval_seconds=0,
                                   proactive_interval_seconds=0, heartbeat_research_interval_seconds=0)
        beat = Heartbeat(SimpleNamespace(settings=settings))
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        def task():
            with beat._tick_lock:
                entered.set()
                release.wait(3)
        worker = threading.Thread(target=task)
        worker.start()
        self.assertTrue(entered.wait(1))
        errors = []
        def stop():
            try:
                beat.stop(timeout=0.01)
            except TimeoutError as exc:
                errors.append(exc)
            finally:
                returned.set()
        stopper = threading.Thread(target=stop)
        stopper.start()
        try:
            self.assertTrue(returned.wait(1))
            self.assertEqual(len(errors), 1)
            self.assertTrue(beat._stop.is_set())
        finally:
            release.set()
            worker.join(3)
            stopper.join(3)
        beat.stop(timeout=1)
