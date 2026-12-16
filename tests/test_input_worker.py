import socket
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wd.wd_input_worker import InputWorker
from wd.wd_input import encode_event
from wd.wd_media import MediaRx, MediaTx
from wd.wd_session import ClientHandler


class InputWorkerTests(unittest.TestCase):
    def setUp(self):
        self.worker = InputWorker()
        self.worker.state = Mock()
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
                self.handler.alive = True
                with patch("wd.wd_session.foreground_elevated", return_value=True), patch(
                        "wd.wd_session.HEARTBEAT_INTERVAL", .02), patch.object(
                        self.handler, "_send", side_effect=lambda *a, **kw: setattr(self.handler, "alive", False)) as send:
                    self.handler._heartbeat_loop()
                self.assertEqual(send.call_args.args, ("PING",))
                self.assertTrue(send.call_args.kwargs["elevated_target"])
                self.worker.submit({"a": "down", "button": "right"})
                self.worker.close()
            finally:
                unblock.set()
                tx.close()
        self.worker.thread.join(1)
        self.worker.state.apply.assert_called_once()

    def test_input_failure_does_not_stop_worker(self):
        self.worker.state.apply.side_effect = [OSError(), False, True]
        for expected in (False, False, True):
            self.assertEqual(self.worker.submit({"a": "move"}, wait=True), expected)
