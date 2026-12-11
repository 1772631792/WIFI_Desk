"""Windows 剪贴板及其跨设备传输格式。"""
import ctypes
import json
import shutil
import struct
import tempfile
import time
from ctypes import wintypes
from pathlib import Path, PureWindowsPath

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QMimeData, QUrl
from PySide6.QtGui import QGuiApplication, QImage

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
CLIPBOARD_VERSION = 2
MAX_BYTES = 16 * 1024 * 1024
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_FILES = 32
_FILE_HEADER = struct.Struct(">I")

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None

if _kernel32:
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]

if _user32:
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD


def sequence_number():
    return int(_user32.GetClipboardSequenceNumber()) if _user32 else 0


def read_content():
    """在 GUI 线程读取剪贴板，优先保留文件和图片格式。"""
    clipboard = QGuiApplication.clipboard()
    mime = clipboard.mimeData() if clipboard else None
    if not mime:
        return None
    urls = mime.urls() if mime.hasUrls() else []
    files = [Path(url.toLocalFile()) for url in urls if url.isLocalFile()]
    if files:
        return "files", files
    if mime.hasImage():
        image = clipboard.image()
        if not image.isNull():
            return "image", image
    if mime.hasFormat("image/png"):
        return "image", QImage.fromData(mime.data("image/png"), "PNG")
    if mime.hasText() and mime.text():
        return "text", mime.text()
    return None


def _valid_filename(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 255:
        return False
    return (not name.endswith((" ", ".")) and not PureWindowsPath(name).is_reserved()
            and not any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name))


def encode_content(content):
    kind, value = content
    if kind == "text":
        payload = value.encode("utf-8")
        if len(payload) > MAX_TEXT_BYTES:
            raise ValueError("剪贴板文本超过 4 MB")
        return kind, payload
    if kind == "image":
        output = QByteArray()
        buffer = QBuffer(output)
        if not buffer.open(QIODevice.WriteOnly) or not value.save(buffer, "PNG"):
            raise ValueError("无法编码剪贴板图片")
        buffer.close()
        if len(output) > MAX_BYTES:
            raise ValueError("剪贴板图片超过 16 MB")
        return kind, bytes(output)
    if kind != "files" or not 0 < len(value) <= MAX_FILES:
        raise ValueError("每次可共享 1 至 32 个文件")
    files, parts = [], []
    left = MAX_BYTES
    for path in value:
        if not _valid_filename(path.name) or not path.is_file():
            raise ValueError("剪贴板只支持普通文件")
        if path.stat().st_size > left:
            raise ValueError("剪贴板文件合计超过 16 MB")
        with path.open("rb") as handle:
            data = handle.read(left + 1)
        if len(data) > left:
            raise ValueError("剪贴板文件合计超过 16 MB")
        files.append((path.name, len(data)))
        parts.append(data)
        left -= len(data)
    names = json.dumps(files, ensure_ascii=False).encode("utf-8")
    return kind, b"".join((_FILE_HEADER.pack(len(names)), names, *parts))


def decode_content(kind, payload):
    if kind == "text" and len(payload) <= MAX_TEXT_BYTES:
        return kind, payload.decode("utf-8")
    if kind == "image" and 24 <= len(payload) <= MAX_BYTES and payload.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = struct.unpack_from(">II", payload, 16)
        if 0 < width * height <= 40_000_000:
            image = QImage.fromData(payload, "PNG")
            if not image.isNull():
                return kind, image
    if kind != "files" or not _FILE_HEADER.size <= len(payload) <= MAX_BYTES + 64 * 1024:
        raise ValueError("剪贴板内容无效")
    header_size, = _FILE_HEADER.unpack_from(payload)
    offset = _FILE_HEADER.size + header_size
    if not 0 < header_size <= 64 * 1024 or offset > len(payload):
        raise ValueError("剪贴板文件清单无效")
    manifest = json.loads(payload[_FILE_HEADER.size:offset])
    if not isinstance(manifest, list) or not 0 < len(manifest) <= MAX_FILES or len(payload) - offset > MAX_BYTES:
        raise ValueError("剪贴板文件清单无效")
    for item in manifest:
        if (not isinstance(item, list) or len(item) != 2 or not _valid_filename(item[0])
                or type(item[1]) is not int or item[1] < 0):
            raise ValueError("剪贴板文件条目无效")
    if sum(size for _, size in manifest) != len(payload) - offset:
        raise ValueError("剪贴板文件长度不符")
    # 缓存文件保留在系统临时目录，剪贴板在会话结束后仍可粘贴。
    folder = Path(tempfile.mkdtemp(prefix="WiFiDesk-clipboard-"))
    files = []
    try:
        for index, (name, size) in enumerate(manifest):
            path = folder / str(index) / name
            path.parent.mkdir()
            path.write_bytes(memoryview(payload)[offset:offset + size])
            files.append(path)
            offset += size
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return kind, files


def install_content(content):
    """在 GUI 线程安装已解码的剪贴板内容。"""
    kind, value = content
    mime = QMimeData()
    if kind == "files":
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in value])
        mime.setData('application/x-qt-windows-mime;value="Preferred DropEffect"',
                     struct.pack("<I", 1))  # DROPEFFECT_COPY，粘贴不移动缓存文件
    elif kind == "image":
        mime.setImageData(value)
    else:
        mime.setText(value)
    QGuiApplication.clipboard().setMimeData(mime)


def get_text() -> str:
    """读出本机剪贴板里的 Unicode 文本；不是文本或暂时被占用时返回空串。"""
    if _user32 is None or _kernel32 is None:
        return ""
    opened = False
    for _ in range(10):
        if _user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        return ""
    try:
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = _kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.wstring_at(pointer)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def set_text(text: str) -> bool:
    """把文本写入本机剪贴板；被其它程序占用时短暂重试。"""
    if _user32 is None or _kernel32 is None or not text:
        return False
    data = text.encode("utf-16-le") + b"\x00\x00"
    handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        return False
    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        _kernel32.GlobalFree(handle)
        return False
    try:
        ctypes.memmove(pointer, data, len(data))
    finally:
        _kernel32.GlobalUnlock(handle)

    opened = False
    for _ in range(10):
        if _user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        _kernel32.GlobalFree(handle)
        return False
    try:
        _user32.EmptyClipboard()
        if not _user32.SetClipboardData(CF_UNICODETEXT, handle):
            _kernel32.GlobalFree(handle)
            return False
        return True  # 句柄所有权已交给系统
    finally:
        _user32.CloseClipboard()
