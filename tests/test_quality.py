import unittest

import numpy as np

from wd.wd_capture import AdaptiveQuality, PRESETS, ScreenCapture
from wd.wd_codec import H264Decoder, H264Encoder


class QualityTests(unittest.TestCase):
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
        finally:
            decoder.close()
            encoder.close()
        edges = np.s_[24:156, 48:272, :]
        error = np.abs(decoded[edges].astype(np.int16) - source[edges]).mean()
        self.assertLess(error, 5)
