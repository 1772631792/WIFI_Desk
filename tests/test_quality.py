import unittest

import numpy as np
from PySide6.QtCore import QSize

from wd.wd_capture import AdaptiveQuality, PRESETS, ScreenCapture
from wd.wd_codec import H264Decoder, H264Encoder
from wd.wd_ui import _display_target


class QualityTests(unittest.TestCase):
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
            320, 180, preset["fps"], preset["bitrate"], codec=preset["codec"],
            crf=preset["crf"], chroma=preset["chroma"],
        )
        decoder = H264Decoder()
        try:
            [decoded] = decoder.decode(encoder.encode(source).data)
            self.assertEqual(decoder.chroma, "4:4:4")
        finally:
            decoder.close()
            encoder.close()
        edges = np.s_[24:156, 48:272, :]
        error = np.abs(decoded[edges].astype(np.int16) - source[edges]).mean()
        self.assertLess(error, 5)
