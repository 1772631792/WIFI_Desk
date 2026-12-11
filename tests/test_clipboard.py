import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from wd import wd_clipboard


class ClipboardTests(unittest.TestCase):
    def test_file_clipboard_preserves_contents_and_duplicate_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "截图.png"
            other = root / "other"
            other.mkdir()
            second = other / first.name
            first.write_bytes(b"first")
            second.write_bytes(b"")
            cache = root / "received"
            cache.mkdir()
            kind, payload = wd_clipboard.encode_content(("files", [first, second]))
            with patch.object(wd_clipboard.tempfile, "mkdtemp", return_value=str(cache)):
                decoded_kind, files = wd_clipboard.decode_content(kind, payload)
            self.assertEqual(decoded_kind, "files")
            self.assertEqual([item.name for item in files], [first.name, first.name])
            self.assertEqual([item.read_bytes() for item in files], [b"first", b""])
            self.assertNotEqual(files[0], files[1])

    def test_invalid_file_names_or_sizes_are_rejected_before_writing(self):
        for entry in (["..\\outside.png", 1], ["x.png:stream", 1],
                      ["NUL.txt", 1], ["shot.png", -1], ["shot.png", 4]):
            with self.subTest(entry=entry), patch.object(wd_clipboard.tempfile, "mkdtemp") as cache:
                manifest = json.dumps([entry]).encode()
                with self.assertRaises(ValueError):
                    wd_clipboard.decode_content("files", struct.pack(">I", len(manifest)) + manifest + b"x")
                cache.assert_not_called()

    def test_bitmap_round_trip_preserves_pixels(self):
        image = QImage(80, 50, QImage.Format_ARGB32)
        image.fill(QColor(43, 97, 141, 170))
        kind, payload = wd_clipboard.encode_content(("image", image))
        _, decoded = wd_clipboard.decode_content(kind, payload)
        self.assertEqual(decoded.pixelColor(15, 15), image.pixelColor(15, 15))

    def test_files_use_native_file_list_instead_of_text_paths(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "截图.png"
            file.write_bytes(b"screenshot")
            try:
                wd_clipboard.install_content(("files", [file]))
                self.assertEqual(wd_clipboard.read_content(), ("files", [file]))
            finally:
                app.clipboard().clear()
