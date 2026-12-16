"""Windows SendInput 注入；仅在远程窗口获得焦点时调用。"""
import ctypes
import struct
import threading
import time
from ctypes import wintypes

LONG = ctypes.c_long
DWORD = wintypes.DWORD
WORD = wintypes.WORD
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_SCANCODE = 0x0008


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD),
                ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD),
                ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


_user32 = ctypes.WinDLL("user32", use_last_error=True) if hasattr(ctypes, "WinDLL") else None
if _user32:
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT


def _send(*inputs):
    if not _user32:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    return _user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def screen_size():
    if not _user32:
        return 1920, 1080
    return _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)


def mouse_move(nx: float, ny: float, dragging: bool = False):
    i = INPUT(type=INPUT_MOUSE)
    i.mi.dx = int(max(0.0, min(1.0, nx)) * 65535)
    i.mi.dy = int(max(0.0, min(1.0, ny)) * 65535)
    i.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
    if dragging:
        i.mi.dwFlags |= MOUSEEVENTF_MOVE_NOCOALESCE
    return _send(i)


def _position_cursor(x, y):
    if not _user32:
        return False
    ctypes.set_last_error(0)
    return bool(_user32.SetCursorPos(x, y))


def mouse_button(button: str, down: bool):
    flags = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(button)
    if not flags:
        return 0
    i = INPUT(type=INPUT_MOUSE)
    i.mi.dwFlags = flags[0] if down else flags[1]
    return _send(i)


def mouse_wheel(delta: int):
    i = INPUT(type=INPUT_MOUSE)
    i.mi.mouseData = DWORD(int(delta) & 0xFFFFFFFF)
    i.mi.dwFlags = MOUSEEVENTF_WHEEL
    return _send(i)


def key(vk: int, down: bool, extended: bool = False):
    if not vk:
        return 0
    i = INPUT(type=INPUT_KEYBOARD)
    i.ki.wVk = WORD(vk & 0xFF)
    flags = 0 if down else KEYEVENTF_KEYUP
    if vk == 0x1B:
        # Esc 按下和松开使用同一物理扫描码，供按扫描码处理快捷键的窗口识别。
        i.ki.wVk = 0
        i.ki.wScan = 0x01
        flags |= KEYEVENTF_SCANCODE
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    i.ki.dwFlags = flags
    return _send(i)


def inject(event: dict):
    action = event.get("a")
    if action == "move":
        return mouse_move(float(event.get("nx", 0)), float(event.get("ny", 0)))
    if action == "down":
        return mouse_button(event.get("button", "left"), True)
    if action == "up":
        return mouse_button(event.get("button", "left"), False)
    if action == "wheel":
        return mouse_wheel(int(event.get("delta", 0)))
    if action == "key":
        return key(int(event.get("vk", 0)), bool(event.get("down", True)),
                   bool(event.get("ext", False)))
    if action == "reset":
        for b in ("left", "middle", "right"):
            mouse_button(b, False)
        for vk in (0x10, 0x11, 0x12, 0x1B):
            key(vk, False)
        return 1
    return 0


class SessionInput:
    """记录当前会话按住的键和鼠标键，失焦或断线时按原样释放。"""

    def __init__(self):
        self.keys = set()
        self.buttons = set()
        self._lock = threading.RLock()
        self.cursor_sample = None
        self.target = None
        self._stuck = None
        self._direct_until = 0.0
        self.direct_count = 0
        self.direct_attempts = 0
        self.direct_error = None

    def _move(self, nx, ny):
        # 用上一条指令和独立采样的实际位置判断，避免紧跟 SendInput 读到旧坐标。
        now = time.monotonic()
        width, height = screen_size()
        target = (min(width - 1, max(0, int(nx * width))),
                  min(height - 1, max(0, int(ny * height))))
        previous, self.target = self.target, target
        sample = self.cursor_sample
        if sample and previous and now - sample[1] < 0.1:
            pos, sampled = sample
            if max(abs(a - b) for a, b in zip(pos, previous)) <= 2:
                self._stuck = None
            elif not self._stuck or self._stuck[0] != pos or sampled - self._stuck[1] > 0.5:
                self._stuck = (pos, sampled)
            elif sampled - self._stuck[1] >= 0.05:
                self._direct_until = now + 2
                self._stuck = None
        else:
            self._stuck = None
        if now < self._direct_until:
            self.direct_attempts += 1
            if _position_cursor(*target):
                self.direct_count += 1
                self.direct_error = None
                self._direct_until = now + 2
                return True
            self.direct_error = ctypes.get_last_error() if _user32 else 0
        return bool(mouse_move(nx, ny, dragging=bool(self.buttons)))

    def apply(self, event):
        with self._lock:
            action = event.get("a")
            if action == "reset":
                self.release()
                return False
            if action == "move":
                return self._move(float(event.get("nx", 0)), float(event.get("ny", 0)))
            if not inject(event):
                return False
            if action == "key":
                identity = (int(event["vk"]), bool(event.get("ext", False)))
                if event.get("down", True):
                    self.keys.add(identity)
                else:
                    self.keys.discard(identity)
            elif action == "down":
                self.buttons.add(event["button"])
            elif action == "up":
                self.buttons.discard(event["button"])
            return True

    def release(self):
        with self._lock:
            self.target = self._stuck = None
            self._direct_until = 0.0
            for vk, extended in self.keys:
                key(vk, False, extended)
            for button in self.buttons:
                mouse_button(button, False)
            self.keys.clear()
            self.buttons.clear()


def qt_key_to_vk(key: int, text: str = "") -> int:
    from PySide6.QtCore import Qt
    # 字母/数字键：Qt 的键值本身就是 ASCII（Key_A == 0x41）。
    # 必须先按 key 判断——按住 Ctrl 时 event.text() 是控制字符（如 \x03），
    # 旧实现靠 text 取字符会返回 0，导致 Ctrl+C/V/A/Z 这类快捷键全部失效。
    if Qt.Key_A <= key <= Qt.Key_Z:
        return int(key)
    if Qt.Key_0 <= key <= Qt.Key_9:
        return int(key)
    special = {
        Qt.Key_Escape: 0x1B, Qt.Key_Tab: 0x09, Qt.Key_Backspace: 0x08,
        Qt.Key_Return: 0x0D, Qt.Key_Enter: 0x0D, Qt.Key_Shift: 0x10,
        Qt.Key_Control: 0x11, Qt.Key_Alt: 0x12, Qt.Key_Meta: 0x5B,
        Qt.Key_CapsLock: 0x14, Qt.Key_Space: 0x20, Qt.Key_PageUp: 0x21,
        Qt.Key_PageDown: 0x22, Qt.Key_End: 0x23, Qt.Key_Home: 0x24,
        Qt.Key_Left: 0x25, Qt.Key_Up: 0x26, Qt.Key_Right: 0x27, Qt.Key_Down: 0x28,
        Qt.Key_Insert: 0x2D, Qt.Key_Delete: 0x2E, Qt.Key_Menu: 0x5D,
        Qt.Key_Print: 0x2C, Qt.Key_ScrollLock: 0x91, Qt.Key_Pause: 0x13,
        Qt.Key_F1: 0x70, Qt.Key_F2: 0x71, Qt.Key_F3: 0x72, Qt.Key_F4: 0x73,
        Qt.Key_F5: 0x74, Qt.Key_F6: 0x75, Qt.Key_F7: 0x76, Qt.Key_F8: 0x77,
        Qt.Key_F9: 0x78, Qt.Key_F10: 0x79, Qt.Key_F11: 0x7A, Qt.Key_F12: 0x7B,
        Qt.Key_Semicolon: 0xBA, Qt.Key_Equal: 0xBB, Qt.Key_Comma: 0xBC,
        Qt.Key_Minus: 0xBD, Qt.Key_Period: 0xBE, Qt.Key_Slash: 0xBF,
        Qt.Key_BracketLeft: 0xDB, Qt.Key_Backslash: 0xDC, Qt.Key_BracketRight: 0xDD,
        Qt.Key_QuoteLeft: 0xC0, Qt.Key_Plus: 0xBB,
    }
    return special.get(key, 0)


_MOUSE_BUTTON_ID = {"left": 0, "middle": 1, "right": 2}


def encode_event(event: dict) -> bytes:
    """紧凑二进制输入：比 JSON 少一半字节，解析成本几乎为零。"""
    action = event.get("a")
    if action == "move":
        x = int(max(0.0, min(1.0, float(event.get("nx", 0.0)))) * 65535)
        y = int(max(0.0, min(1.0, float(event.get("ny", 0.0)))) * 65535)
        return b"M" + struct.pack(">HH", x, y)
    if action in ("down", "up"):
        button = _MOUSE_BUTTON_ID.get(str(event.get("button", "left")), 0)
        return b"B" + bytes((button, 1 if action == "down" else 0))
    if action == "wheel":
        delta = max(-32768, min(32767, int(event.get("delta", 0))))
        return b"W" + struct.pack(">h", delta)
    if action == "key":
        vk = int(event.get("vk", 0)) & 0xFF
        down = 1 if event.get("down", True) else 0
        # 扩展键单独用一个类型字节：老版本收到不认识的 "E" 只会忽略该键，
        # 不会因为解析错位导致远端按键卡住。
        kind = b"E" if event.get("ext") else b"K"
        return kind + bytes((vk, down))
    if action == "reset":
        return b"R"
    return b""


def decode_event(data: bytes) -> dict:
    if not data:
        return {}
    kind = data[:1]
    if kind == b"M" and len(data) == 5:
        x, y = struct.unpack(">HH", data[1:])
        return {"a": "move", "nx": x / 65535.0, "ny": y / 65535.0}
    if kind == b"B" and len(data) == 3:
        name = ("left", "middle", "right")[data[1]] if data[1] < 3 else "left"
        return {"a": "down" if data[2] else "up", "button": name}
    if kind == b"W" and len(data) == 3:
        return {"a": "wheel", "delta": struct.unpack(">h", data[1:])[0]}
    if kind in (b"K", b"E") and len(data) == 3:
        return {"a": "key", "vk": data[1], "down": bool(data[2]),
                "ext": kind == b"E"}
    if kind == b"R":
        return {"a": "reset"}
    return {}
