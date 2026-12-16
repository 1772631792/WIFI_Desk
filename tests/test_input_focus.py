import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from wd import wd_input
from wd.wd_protocol import MessageSender, recv_msg
from wd.wd_session import ClientHandler, ClientSession
from wd.wd_ui import RemoteWindow


class InputFocusTests(unittest.TestCase):
    def test_status_click_keeps_escape_forwarding(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                pass

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        client.connected_flag = True
        window = TestWindow(client, {"id": "peer"}, None, {"w": 640, "h": 480})
        try:
            window.activateWindow()
            app.processEvents()
            with patch.object(client, "send_input") as sent:
                QTest.mouseClick(window.stats_btn, Qt.LeftButton)
                app.processEvents()
                self.assertTrue(window.view.hasFocus())
                QTest.keyClick(app.focusWidget(), Qt.Key_Escape)
                self.assertEqual([call.args[0] for call in sent.call_args_list], [
                    dict(a="key", vk=27, down=True, ext=False),
                    dict(a="key", vk=27, down=False, ext=False)])
        finally:
            window.close()

    def test_escape_uses_matching_scan_codes(self):
        with patch.object(wd_input, "_send", return_value=1) as send:
            wd_input.key(27, True)
            wd_input.key(27, False)
            keys = [call.args[0].ki for call in send.call_args_list]
            self.assertEqual([(k.wVk, k.wScan, k.dwFlags) for k in keys], [(0, 1, 8), (0, 1, 10)])

    def test_drag_uses_uncoalesced_windows_movements_until_release(self):
        state = wd_input.SessionInput()
        with patch.object(wd_input, "_send", return_value=1) as send:
            move = {"a": "move", "nx": 0.5, "ny": 0.5}
            state.apply(move)
            self.assertFalse(send.call_args.args[0].mi.dwFlags & wd_input.MOUSEEVENTF_MOVE_NOCOALESCE)
            state.apply({"a": "down", "button": "left"})
            state.apply(move)
            self.assertTrue(send.call_args.args[0].mi.dwFlags & wd_input.MOUSEEVENTF_MOVE_NOCOALESCE)
            state.apply({"a": "up", "button": "left"})
            state.apply(move)
            self.assertFalse(send.call_args.args[0].mi.dwFlags & wd_input.MOUSEEVENTF_MOVE_NOCOALESCE)

    def test_session_controls_pause_input_save_source_frame_and_retry_once(self):
        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                pass

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        client.connected_flag = True
        main = SimpleNamespace(reconnect_client=lambda *_: True)
        window = TestWindow(client, {"id": "peer"}, None, {"w": 640, "h": 480}, main)
        try:
            window.activateWindow()
            app.processEvents()
            with patch.object(client, "send_input") as sent:
                self.assertTrue(window._accepts_input())
                window._handle_remote_key(0x41, True)
                window.input_btn.click()
                self.assertFalse(window._accepts_input())
                self.assertFalse(window._accepts_keyboard())
                sent.assert_called_with({"a": "reset"})
                window.input_btn.click()
                self.assertTrue(window._accepts_keyboard())
                window._handle_remote_key(0x41, True)

                def launch(uri):
                    self.assertFalse(window._accepts_keyboard())
                    sent.assert_called_with({"a": "reset"})
                    self.assertEqual(uri.scheme(), "ms-screenclip")
                    return True

                with patch("wd.wd_ui.QDesktopServices.openUrl", side_effect=launch) as opened:
                    window._open_local_snipping()
                opened.assert_called_once()

            window.canvas = QImage(640, 480, QImage.Format_RGB32)
            window.canvas.fill(QColor("#306090"))
            with tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / "capture.png")
                with patch("wd.wd_ui.QFileDialog.getSaveFileName", return_value=(path, "")):
                    window.save_snapshot()
                shot = QImage(path)
                self.assertEqual(shot.size(), window.canvas.size())
                self.assertEqual(shot.pixelColor(0, 0), QColor("#306090"))

            client.connected_flag = False
            client.disconnected.emit("test")
            self.assertTrue(window.reconnect_timer.isActive())
            with patch.object(main, "reconnect_client", return_value=True) as retry:
                window.reconnect_now.click()
                window._try_reconnect()
                retry.assert_called_once()
                self.assertFalse(window.reconnect_timer.isActive())
        finally:
            window.close()

    def test_click_wakes_capture_and_echoes_probe_without_waking_on_hover(self):
        handler = ClientHandler(SimpleNamespace(config={}), None, ("127.0.0.1", 0))
        with patch.object(handler, "_send") as sender:
            handler._on_input_applied({"a": "move"}, {})
            self.assertFalse(handler._capture_wake.is_set())
            sender.assert_not_called()
            handler._on_input_applied({"a": "up", "button": "right"}, {"probe": 123})
            self.assertTrue(handler._capture_wake.is_set())
            sender.assert_called_once_with("INPUT_ACK", priority=True, probe=123)

    def test_pointer_moves_coalesce_without_crossing_clicks(self):
        outgoing, incoming = socket.socketpair()
        with outgoing, incoming:
            sender = MessageSender(outgoing)
            incoming.settimeout(1)
            for item in (b"M1", b"M2", b"click", b"M3", b"M4", b"key"):
                sender.send_input(item)
            sender.start()
            try:
                self.assertEqual([recv_msg(incoming)[2] for _ in range(4)],
                                 [b"M2", b"click", b"M4", b"key"])
            finally:
                sender.stop()

    def test_reset_replaces_unsent_input_and_stays_in_order(self):
        outgoing, incoming = socket.socketpair()
        with outgoing, incoming:
            incoming.settimeout(1)
            sender = MessageSender(outgoing)
            sender.send_input(b"stale down")
            sender.send_input(b"stale up")
            sender.send_input(b"reset", reset=True)
            sender.send_input(b"new down")
            sender.send_input(b"new up")
            sender.start()
            try:
                self.assertEqual([recv_msg(incoming)[2] for _ in range(3)],
                                 [b"reset", b"new down", b"new up"])
            finally:
                sender.stop()

    def test_receiver_releases_exact_keys_and_buttons(self):
        state = wd_input.SessionInput()
        with (patch.object(wd_input, "key", return_value=1) as key,
              patch.object(wd_input, "mouse_button", return_value=1) as button):
            state.apply({"a": "key", "vk": 0xA3, "down": True, "ext": True})
            state.apply({"a": "key", "vk": 0x41, "down": True})
            state.apply({"a": "key", "vk": 0x41, "down": False})
            state.apply({"a": "down", "button": "left"})
            key.reset_mock()
            button.reset_mock()
            state.apply({"a": "reset"})
            state.release()
            key.assert_called_once_with(0xA3, False, True)
            button.assert_called_once_with("left", False)

    def test_minimize_discards_queued_keys_and_releases_forwarded_input(self):
        class TestGrab:
            active = False

            def set_active(self, active, window_handle=None):
                self.active = active

            def owns_foreground(self):
                return True

            def stop(self):
                self.active = False

        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                self._grab = TestGrab()
                self._update_grab_active()

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        client.connected_flag = True
        with patch.object(client, "send_input") as sent:
            window = TestWindow(client, {"id": "peer"}, None, {"w": 640, "h": 480})
            try:
                window.activateWindow()
                window.view.setFocus()
                app.processEvents()
                self.assertTrue(window._accepts_keyboard())
                self.assertFalse(window._grab.active)
                window.toggle_fullscreen()
                app.processEvents()
                self.assertTrue(window._grab.active)
                window._handle_remote_key(0x41, True)
                window._handle_remote_key(0x41, False)
                self.assertTrue(window._enqueue_key(0x42, True, False))
                window.showMinimized()
                app.processEvents()
                window._drain_keys()
                self.assertFalse(window._accepts_keyboard())
                self.assertFalse(window._grab.active)
                self.assertFalse(window._enqueue_key(0x43, True, False))
                self.assertEqual([item.args[0] for item in sent.call_args_list], [
                    {"a": "key", "vk": 0x41, "down": True, "ext": False},
                    {"a": "key", "vk": 0x41, "down": False, "ext": False},
                    {"a": "reset"},
                ])
                window.showNormal()
                window.activateWindow()
                window.view.setFocus()
                app.processEvents()
                self.assertTrue(window._accepts_keyboard())
            finally:
                window.close()
