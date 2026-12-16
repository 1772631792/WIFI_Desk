import socket
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wd.wd_diagnostics import InputWorker
from wd.wd_input import encode_event
from wd.wd_media import MediaRx, MediaTx
from wd.wd_session import ClientHandler, ClientSession
from wd.wd_protocol import send_msg
from wd.wd_ui import RemoteWindow
from PySide6.QtWidgets import QApplication


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.worker = InputWorker()
        self.worker.state = Mock()
        self.worker.state.direct_count = 0
        self.worker.state.direct_attempts = 0
        self.worker.state.direct_error = None
        self.worker.state.target = None
        self.worker.thread.start()
        self.handler = ClientHandler(SimpleNamespace(config={}), None, ("127.0.0.1", 0))
        self.handler._remote_input = self.worker

    def tearDown(self):
        self.worker.close()
        self.worker.thread.join(2)
        self.assertFalse(self.worker.thread.is_alive())
        self.worker.state.release.assert_called_once()

    def test_media_and_heartbeat_continue_during_blocked_injection(self):
        entered, unblock, keyframe = threading.Event(), threading.Event(), threading.Event()

        def blocked(event):
            entered.set()
            return unblock.wait(4)

        self.worker.state.apply.side_effect = blocked
        with socket.socket(type=socket.SOCK_DGRAM) as a, socket.socket(type=socket.SOCK_DGRAM) as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            key = b"k" * 16
            tx = MediaTx("127.0.0.1", b.getsockname()[1], key, b"test", sock=a)
            rx = MediaRx(key, b"test", 8, 8, sock=b, peer=a.getsockname())
            tx.start_control(keyframe.set, self.handler._on_udp_input)
            try:
                rx.send_input(encode_event({"a": "down", "button": "left"}), tx.local_port)
                self.assertTrue(entered.wait(1))
                rx.request_keyframe()
                self.assertTrue(keyframe.wait(1))
                self.handler._cursor_sample = ((21, 42), time.monotonic())
                self.handler.alive = True
                with patch("wd.wd_session.HEARTBEAT_INTERVAL", .02), patch.object(
                        self.handler, "_send", side_effect=lambda *a, **kw: setattr(self.handler, "alive", False)) as send:
                    self.handler._heartbeat_loop()
                diag = send.call_args.kwargs["diag"]
                self.assertGreater(diag["busy"], 0)
                self.assertEqual(diag["cursor"], (21, 42))
                self.assertEqual(diag["fps"], 0)
                self.worker.submit({"a": "down", "button": "right"})
                self.worker.close()
            finally:
                unblock.set()
                tx.close()
        self.worker.thread.join(1)
        self.worker.state.apply.assert_called_once()

    def test_failure_does_not_stop_worker_or_count_reset(self):
        self.worker.state.apply.side_effect = [False, OSError(), False, True]
        for action in ("move", "key", "reset", "up"):
            self.worker.submit({"a": action}, wait=True)
        stats = self.worker.sample()
        self.assertEqual((stats["ok"], stats["failed"], stats["queued"]), (1, 2, 0))

    def test_escape_counters_exclude_release_and_other_keys(self):
        self.worker.state.apply.side_effect = [True, True, False, True]
        for vk, down in [(27, True), (27, False), (27, True), (65, True)]:
            self.worker.submit(dict(a="key", vk=vk, down=down), wait=True)
        stats = self.worker.sample()
        self.assertEqual((stats["esc_rx"], stats["esc_ok"]), (2, 1))

    def test_status_panel_receives_heartbeat_without_video(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                pass

        window = TestWindow(client, {"id": "peer"}, None, {"w": 640, "h": 480})
        try:
            window.stats_btn.click()
            a, b = socket.socketpair()
            with a, b:
                client.sock = b
                client.alive = True
                diag = self.worker.sample()
                diag.update(backend="DXGI", cursor=[1085, 923], cursor_age=5,
                            capture=8, frame=1400, fps=0)
                send_msg(a, "PING", diag=diag)
                send_msg(a, "DISCONNECT")
                client._recv_loop()
                app.processEvents()
                self.assertTrue(window.diag_text.isVisible())
                self.assertIn("(1085, 923)", window.diag_text.text())
                self.assertIn("1400 ms", window.diag_text.text())
                self.assertTrue(window.diag_timeout.isActive())
        finally:
            window.close()
