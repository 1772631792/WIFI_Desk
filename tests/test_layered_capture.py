import unittest
import threading
from concurrent.futures import wait
from unittest.mock import Mock, patch

import numpy as np

from wd.wd_capture import ScreenCapture


class LayeredCaptureTests(unittest.TestCase):
    def setUp(self):
        self.screen = ScreenCapture()
        self.addCleanup(self.screen.close)
        self.screen.draw_cursor = False
        self.camera = Mock()
        self.screen._camera = self.camera
        self.base = np.full((64, 64, 3), 128, dtype=np.uint8)
        self.camera.grab.return_value = self.base
        timer = patch("wd.wd_capture.time.monotonic", return_value=10)
        self.clock = timer.start()
        self.addCleanup(timer.stop)
        grab = patch("wd.wd_capture.ImageGrab.grab", return_value=self.base)
        self.gdi = grab.start()
        self.addCleanup(grab.stop)
        self.screen.grab()
        self.camera.grab.return_value = None

    def probe(self, now):
        self.assertIsNone(self.screen.grab(input_at=now))
        job = self.screen._probe_job
        self.assertTrue(wait([job], timeout=1).done)
        return self.screen.grab(input_at=now)

    def test_static_desktop_and_probe_throttle(self):
        self.clock.return_value = 10.1
        self.assertIsNone(self.screen.grab(input_at=10))
        self.clock.return_value = 12
        self.assertIsNone(self.screen.grab())
        self.assertIsNone(self.screen.grab(input_at=10))
        self.gdi.assert_not_called()
        self.assertIsNone(self.probe(12))
        self.clock.return_value = 12.4
        self.assertIsNone(self.screen.grab(input_at=12.4))
        self.gdi.assert_called_once_with(include_layered_windows=True)
        self.assertEqual(self.screen.probe_status, "相同")

    def test_layered_window_changes_then_dxgi_recovers(self):
        self.clock.return_value = 11
        overlay = self.base.copy()
        overlay[1, 1] = 255
        self.gdi.return_value = overlay
        np.testing.assert_array_equal(self.probe(11), overlay)
        self.assertEqual(self.screen.backend, "GDI")
        self.clock.return_value = 11.04
        self.assertIsNone(self.probe(11))
        self.assertEqual(self.gdi.call_count, 2)
        self.camera.grab.return_value = self.base
        np.testing.assert_array_equal(self.screen.grab(input_at=11), self.base)
        self.assertEqual(self.screen.backend, "DXGI")
        self.assertFalse(self.screen.probe_status)

    def test_invalid_fallback_preserves_last_frame(self):
        self.gdi.side_effect = [OSError(), np.zeros_like(self.base), self.base[:32]]
        for now in (11, 12, 13):
            self.clock.return_value = now
            self.assertIsNone(self.probe(now))
            self.assertIs(self.screen._last, self.base)
            self.assertEqual(self.screen.backend, "DXGI")

    def test_dxgi_wins_while_probe_is_blocked(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.gdi.side_effect = lambda **kw: release.wait(2)
        self.clock.return_value = 11
        self.assertIsNone(self.screen.grab(input_at=11))
        job = self.screen._probe_job
        self.assertIsNone(self.screen.grab(input_at=11))
        self.assertIs(job, self.screen._probe_job)
        self.camera.grab.return_value = self.base
        self.assertIs(self.screen.grab(input_at=11), self.base)
        self.assertIsNone(self.screen._probe_job)
