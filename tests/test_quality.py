import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from wd.wd_capture import AdaptiveQuality, PRESETS, ScreenCapture
from wd.wd_codec import H264Decoder, H264Encoder
from wd.wd_session import ClientSession
from wd.wd_ui import RemoteWindow, _display_target


class QualityTests(unittest.TestCase):
    def test_fullscreen_fills_all_uncovered_pixels_black(self):
        class TestWindow(RemoteWindow):
            def _start_key_grab(self):
                pass

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        client = ClientSession(None, {"id": "peer"}, quality="qhd60")
        window = TestWindow(client, {"id": "peer"}, None, {"w": 640, "h": 480})
        try:
            window.toggle_fullscreen()
            app.processEvents()
            for width, height, zoom in ((400, 240, "one"), (480, 1080, "fit")):
                window.zoom = zoom
                window.canvas = QImage(width, height, QImage.Format_RGB32)
                window.canvas.fill(QColor("#306090"))
                window.update_view()
                app.processEvents()
                shot = window.scroll.viewport().grab().toImage()
                y = shot.height() // 2
                self.assertEqual(shot.pixelColor(2, y), QColor("black"))
                self.assertEqual(shot.pixelColor(shot.width() - 3, y), QColor("black"))
                self.assertEqual(shot.pixelColor(shot.width() // 2, y), QColor("#306090"))
        finally:
            window.close()

    def test_qos_distinguishes_stable_latency_from_persistent_congestion(self):
        with patch("wd.wd_capture.time.monotonic", return_value=0) as clock:
            qos = AdaptiveQuality("qhd60")

            def sample(rtt, **kwargs):
                clock.return_value += 1
                return qos.observe(rtt, loss=0.0, **kwargs)

            for _ in range(15):
                self.assertFalse(sample(165))
            self.assertEqual(qos.params["fps"], 60)
            self.assertEqual(qos.rtt_baseline, 165)
            self.assertFalse(sample(245))
            self.assertFalse(sample(165))
            self.assertFalse(sample(245))
            self.assertFalse(sample(245))
            self.assertTrue(sample(245))
            self.assertLess(qos.params["fps"], 60)
            # 4:2:0 档拥塞时会放宽 CRF，但不应低于基础值。
            self.assertGreaterEqual(qos.params["crf"], qos.base["crf"])
            self.assertEqual((qos.params["max_width"], qos.params["max_height"]), (1920, 1080))
            self.assertFalse(sample(165, active=False))
            self.assertFalse(sample(165))
            self.assertFalse(sample(165))
            self.assertTrue(sample(165))

    def test_qos_reacts_to_sustained_video_loss_without_rtt(self):
        with patch("wd.wd_capture.time.monotonic", return_value=0) as clock:
            qos = AdaptiveQuality()
            for index in range(1, 4):
                clock.return_value = index
                changed = qos.observe(0, dropped=3, loss=0.1)
                self.assertEqual(changed, index == 3)
            self.assertFalse(qos.observe(0, loss=0.0))
            self.assertLess(qos.params["fps"], 60)

    def test_display_fit_uses_physical_pixels_and_preserves_native_1080p(self):
        source = QSize(1920, 1080)
        self.assertEqual(_display_target(source, QSize(1280, 720), 1.5, "fit", True), source)
        self.assertEqual(_display_target(source, QSize(1920, 1080), 1.5, "fit", True), source)
        self.assertEqual(_display_target(source, QSize(1200, 640), 1.5, "fit", True),
                         QSize(1706, 960))
        self.assertEqual(_display_target(source, QSize(1000, 700), 1.5, "width"),
                         QSize(1500, 843))

    def test_merged_presets_still_load_old_settings(self):
        self.assertNotIn("pixel", PRESETS)
        self.assertNotIn("sharp", PRESETS)
        self.assertEqual(AdaptiveQuality("sharp").preset, "clarity")
        self.assertEqual(ScreenCapture("pixel").params, PRESETS["office"])

    def test_1080p_preset_preserves_single_pixel_color_edges(self):
        preset = PRESETS["qhd60"]
        self.assertEqual((preset["max_width"], preset["max_height"]), (1920, 1080))
        source = np.empty((180, 320, 3), dtype=np.uint8)
        source[:] = (28, 32, 40)
        source[24:156, 48:272:4] = (230, 70, 120)
        source[24:156, 50:272:4] = (65, 185, 240)
        encoder = H264Encoder(
            320, 180, preset["fps"], preset["bitrate"], codec="libx264rgb",
            crf=preset["crf"], chroma="444",
        )
        decoder = H264Decoder()
        display_decoder = H264Decoder(display_bgra=True)
        try:
            packet = encoder.encode(source).data
            [decoded] = decoder.decode(packet)
            [display] = display_decoder.decode(packet)
            self.assertEqual(decoder.chroma, "4:4:4")
        finally:
            display_decoder.close()
            decoder.close()
            encoder.close()
        edges = np.s_[24:156, 48:272, :]
        error = np.abs(decoded[edges].astype(np.int16) - source[edges]).mean()
        self.assertLess(error, 5)
        np.testing.assert_array_equal(display[:, :, :3], decoded[:, :, ::-1])
        self.assertTrue(np.all(display[:, :, 3] == 255))
