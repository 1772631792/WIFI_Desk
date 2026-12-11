import unittest

import numpy as np
from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from wd.wd_cursor import _sprite_from_backgrounds
from wd.wd_session import ClientSession
from wd.wd_ui import RemoteWindow


class CursorTests(unittest.TestCase):
    def test_invert_cursor_gets_contrasting_outline(self):
        black = np.zeros((5, 5, 4), np.uint8)
        white = np.full((5, 5, 4), 255, np.uint8)
        black[2, 2, :3] = 255
        white[2, 2, :3] = 0
        sprite = _sprite_from_backgrounds(black, white)
        self.assertEqual(tuple(sprite[2, 2]), (0, 0, 0, 255))
        self.assertEqual(tuple(sprite[2, 1]), (255, 255, 255, 255))
        self.assertEqual(sprite[0, 0, 3], 0)

    def test_native_text_cursor_and_scaled_remote_overlay(self):
        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                pass

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"})
        client.connected_flag = True
        window = TestWindow(client, {"id": "peer"}, None, {"w": 2560, "h": 1440})
        try:
            window.activateWindow()
            app.processEvents()
            window._shown_size = (960, 540)
            window.offset = (10, 20)
            client.cursor_on = True
            client.cursor_kind = "text"
            window._set_pointer_over_frame(True)
            self.assertEqual(window.view.cursor().shape(), Qt.IBeamCursor)
            self.assertIsNone(window._cursor_rect)
            self.assertEqual(window.native_pos(QPointF(490, 290)), (0.5, 0.5))

            client.cursor_kind = ""
            window.on_cursor_moved()
            self.assertEqual(window.view.cursor().shape(), Qt.ArrowCursor)

            client.cursor_sprite = QImage(32, 32, QImage.Format_ARGB32)
            client.cursor_pos = (1280, 720)
            window._set_pointer_over_frame(False)
            self.assertEqual((window._cursor_rect.x(), window._cursor_rect.y()), (490, 290))
        finally:
            window.close()
