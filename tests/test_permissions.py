import socket
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from wd import wd_permissions
from wd.wd_protocol import send_msg
from wd.wd_session import ClientSession
from wd.wd_ui import RemoteWindow


class PermissionTests(unittest.TestCase):
    @unittest.skipIf(wd_permissions._kernel is None, "Windows only")
    def test_only_confirmed_mismatch_warns_and_handles_close(self):
        with (patch.object(wd_permissions, "_kernel") as kernel,
              patch.object(wd_permissions, "_user") as user,
              patch.object(wd_permissions, "_own_elevation") as own,
              patch.object(wd_permissions, "_elevated") as target):
            user.GetForegroundWindow.return_value = 12
            kernel.OpenProcess.return_value = 42
            for local, remote, expected in [(True, True, False), (None, True, False),
                                            (False, None, False), (False, False, False),
                                            (False, True, True)]:
                own.return_value, target.return_value = local, remote
                self.assertEqual(wd_permissions.foreground_elevated(), expected)
            self.assertEqual(kernel.CloseHandle.call_count, 3)
            kernel.OpenProcess.return_value = None
            self.assertFalse(wd_permissions.foreground_elevated())
            self.assertEqual(kernel.CloseHandle.call_count, 3)

    def test_warning_is_transient_and_does_not_take_focus(self):
        class Window(RemoteWindow):
            def _start_key_grab(self):
                pass

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        client.connected_flag = True
        window = Window(client, {"id": "peer"}, None, {"w": 640, "h": 480})
        try:
            window.activateWindow()
            app.processEvents()
            seen = []
            client.permission_warning.connect(lambda _: seen.append(window.permission_tip.isVisible()))
            a, b = socket.socketpair()
            with a, b:
                client.sock = b
                client.alive = True
                send_msg(a, "PING", elevated_target=True)
                send_msg(a, "PING", elevated_target=True)
                send_msg(a, "PING")
                send_msg(a, "DISCONNECT")
                client._recv_loop()
            self.assertEqual(seen, [True, False])
            self.assertTrue(window.view.hasFocus())
            self.assertTrue(window.permission_tip.testAttribute(Qt.WA_TransparentForMouseEvents))
        finally:
            window.close()
