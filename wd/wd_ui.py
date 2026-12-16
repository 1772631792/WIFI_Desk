"""PySide6 主界面：设备发现、配对授权、设置与远程窗口。"""
import collections
import math
import os
import threading
import time

from PySide6.QtCore import Qt, QEvent, QPointF, QRect, QSize, QRectF, Signal, QTimer, QPropertyAnimation, QUrl
from PySide6.QtGui import QImage, QPixmap, QColor, QCursor, QDesktopServices, QGuiApplication, QPainter, QRegion
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QScrollArea, QFrame, QComboBox, QCheckBox, QSpinBox, QLineEdit,
    QDialog, QDialogButtonBox, QTextEdit, QSizePolicy, QMessageBox, QFileDialog, QMenu,
)

from . import wd_theme
from .wd_capture import normalize_preset
from .wd_discovery import DiscoveryWorker, is_lan_ip
from .wd_input import qt_key_to_vk
from .wd_session import ClientSession, ServerSession

QUALITY_PRESETS = ["auto", "office", "clarity", "qhd60", "latency", "power"]
QUALITY_LABELS = ["自动", "清晰办公", "清晰优先", "1080P 超清", "流畅优先", "节能"]
QUALITY_TIPS = [
    "原分辨率 4:2:0 硬件编码，目标 60 FPS，60 Mbps",
    "目标 30 FPS，静止文字用无损图块，滚动切硬件视频",
    "原分辨率软件 4:4:4，目标 30 FPS，彩色边缘最清晰",
    "最高 1920×1080，目标 60 FPS，4:2:0 硬件编码，80 Mbps",
    "目标 60 FPS，硬件编码，低延迟，适合频繁滚动和快速操作",
    "最高 1280×720，15 FPS，低带宽和 CPU 开销",
]
ZOOM_INDEX = {"fit": 0, "width": 1, "one": 2}
TOOLBAR_HEIGHT = 52
DEFAULT_SERVICE_PORT = 47382


def parse_endpoint(value: str, default_port: int = DEFAULT_SERVICE_PORT):
    """解析 host:port / [IPv6]:port；只给 host 时使用默认服务端口。"""
    text = str(value).strip()
    if not text:
        raise ValueError("请填写对端 IP 或主机名")
    host, port = text, int(default_port)
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ValueError("IPv6 地址缺少右括号")
        host = text[1:end]
        rest = text[end + 1:]
        if rest:
            if not rest.startswith(":"):
                raise ValueError("端口格式不正确")
            port = int(rest[1:])
    elif text.count(":") == 1:
        head, tail = text.rsplit(":", 1)
        if not tail.isdigit():
            raise ValueError("端口格式不正确")
        host, port = head, int(tail)
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("主机地址不能为空或包含空格")
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1–65535 之间")
    return host, port


def normalize_fingerprint(value: str) -> str:
    fp = "".join(ch for ch in str(value).lower() if ch in "0123456789abcdef")
    if fp and len(fp) != 64:
        raise ValueError("指纹应为 64 位十六进制；不知道可以留空")
    return fp



class DragBar(QWidget):
    def __init__(self, parent_window, object_name="titleBar"):
        super().__init__(parent_window)
        self.window_ref = parent_window
        self.setObjectName(object_name)
        self.setFixedHeight(52)
        self.dragging = False
        self.origin = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.dragging = True
            self.origin = event.globalPosition().toPoint() - self.window_ref.pos()
            self.setCursor(QCursor(Qt.ClosedHandCursor))

    def mouseMoveEvent(self, event):
        if self.dragging and self.origin is not None:
            self.window_ref.move(event.globalPosition().toPoint() - self.origin)

    def mouseReleaseEvent(self, event):
        self.dragging = False
        self.origin = None
        self.unsetCursor()


class DeviceRow(QWidget):
    connect_requested = Signal(dict)

    def __init__(self, device: dict, paired: bool, can_control: bool):
        super().__init__()
        self.device = dict(device)
        self.setObjectName("deviceRow")
        self.setFixedHeight(76)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 10, 14, 10)
        layout.setSpacing(14)

        name_text = self.device.get("name", "未知设备")
        avatar = QLabel((name_text.strip()[:1] or "?").upper())
        avatar.setObjectName("avatar")
        avatar.setAlignment(Qt.AlignCenter)
        avatar.setFixedSize(36, 36)
        layout.addWidget(avatar)

        info = QVBoxLayout()
        info.setSpacing(3)
        name = QLabel(name_text)
        name.setStyleSheet("font-weight:600; font-size:16px;")
        address = self.device.get("ip", "")
        host = f"[{address}]" if ":" in address else address
        sub = QLabel(f"{host}:{self.device.get('port', '')}")
        sub.setObjectName("subtext")
        info.addWidget(name)
        info.addWidget(sub)
        layout.addLayout(info, 1)

        state = QLabel("已配对" if paired else "未配对")
        state.setObjectName("pillSuccess" if paired else "pillWarn")
        state.setAlignment(Qt.AlignCenter)
        layout.addWidget(state)

        p2p = bool(self.device.get("p2p"))
        if p2p:
            path_label = "P2P"
        elif self.device.get("wifi"):
            path_label = "Wi-Fi · IPv6" if ":" in address else "Wi-Fi"
        else:
            path_label = "局域网"
        scope = QLabel(path_label)
        scope.setObjectName("pill" if p2p else "pillNeutral")
        scope.setAlignment(Qt.AlignCenter)
        layout.addWidget(scope)

        self._idle_text = "连接桌面 →" if paired else "配对连接 →"
        self.button = QPushButton(self._idle_text)
        self.button.setObjectName("primary")
        self.button.setFixedWidth(112)
        self.button.setEnabled(can_control)
        self.button.clicked.connect(lambda: self.connect_requested.emit(self.device))
        layout.addWidget(self.button)

    def set_connecting(self, connecting: bool):
        self.button.setEnabled(not connecting)
        self.button.setText("连接中…" if connecting else self._idle_text)


class P2PDialog(QDialog):
    """按局域网地址或公网端点直接连接。"""

    def __init__(self, default_port: int = DEFAULT_SERVICE_PORT, parent=None):
        super().__init__(parent)
        self.result_data = None
        self.default_port = int(default_port)
        self.setWindowTitle("按地址连接")
        self.setModal(True)
        self.setFixedWidth(480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(8)
        title = QLabel("按地址连接")
        title.setStyleSheet("font-size:18px; font-weight:600;")
        layout.addWidget(title)
        hint = QLabel(
            "填写被控电脑的局域网 IP，或用于 P2P 的公网地址。"
            "只填 IP 时使用默认端口。首次连接请核对双方显示的认证短码。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        layout.addWidget(QLabel("设备名称（可留空）"))
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如：家里电脑")
        layout.addWidget(self.name_edit)

        layout.addWidget(QLabel("对端地址"))
        self.endpoint_edit = QLineEdit()
        self.endpoint_edit.setPlaceholderText("192.168.0.10 或 example.com:47382")
        layout.addWidget(self.endpoint_edit)

        layout.addWidget(QLabel("服务端指纹（可留空）"))
        self.fp_edit = QLineEdit()
        self.fp_edit.setPlaceholderText("64 位十六进制；首次连接会自动记录")
        self.fp_edit.setMaxLength(96)
        layout.addWidget(self.fp_edit)

        self.error_label = QLabel("")
        self.error_label.setObjectName("statusDanger")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("保存并连接")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.endpoint_edit.setFocus()

    def accept(self):
        try:
            host, port = parse_endpoint(self.endpoint_edit.text(), self.default_port)
            fp = normalize_fingerprint(self.fp_edit.text())
        except (TypeError, ValueError) as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
            return
        name = self.name_edit.text().strip() or host
        self.result_data = {"name": name, "host": host, "port": port, "fp": fp}
        super().accept()


class PairDialog(QDialog):
    def __init__(self, info: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("配对请求")
        self.setModal(True)
        self.auto_trusted = False
        self.setFixedWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        title = QLabel(f"{info.get('name')} 请求控制本机")
        title.setStyleSheet("font-size:18px; font-weight:600;")
        layout.addWidget(title)
        layout.addWidget(QLabel(f"来源：{info.get('ip', '')}"))
        layout.addWidget(QLabel("请核对双方显示的认证短码："))
        code = QLabel(info.get("code", ""))
        code.setObjectName("mono")
        layout.addWidget(code)
        self.auto_box = QCheckBox("可信设备：以后免确认自动连接")
        self.auto_box.setEnabled(info.get("auto_available", False))
        layout.addWidget(self.auto_box)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("允许连接")
        buttons.button(QDialogButtonBox.Cancel).setText("拒绝")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        self.auto_trusted = self.auto_box.isChecked()
        super().accept()


class SettingsDialog(QDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("设置")
        self.setFixedWidth(520)
        self._build()
        self._load()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(6)
        layout.addWidget(QLabel("常规"))
        self.role_combo = QComboBox()
        self.role_combo.addItems(["控制端", "被控端", "双向模式"])
        layout.addWidget(QLabel("运行角色"))
        layout.addWidget(self.role_combo)
        self.allow_box = QCheckBox("允许其他电脑控制本机（被控端/双向模式有效）")
        layout.addWidget(self.allow_box)
        self.auth_combo = QComboBox()
        self.auth_combo.addItems(["每次确认（免密码）", "可信设备自动连接", "免密直连（自动信任）"])
        layout.addWidget(QLabel("授权模式"))
        layout.addWidget(self.auth_combo)
        self.auth_hint = QLabel("")
        self.auth_hint.setObjectName("hint")
        self.auth_hint.setWordWrap(True)
        self.auth_combo.currentIndexChanged.connect(self._update_auth_hint)
        layout.addWidget(self.auth_hint)

        layout.addWidget(QLabel("显示与性能"))
        self.quality_combo = QComboBox()
        self.quality_combo.addItems(QUALITY_LABELS)
        for index, tip in enumerate(QUALITY_TIPS):
            self.quality_combo.setItemData(index, tip, Qt.ToolTipRole)
        layout.addWidget(QLabel("性能预设"))
        layout.addWidget(self.quality_combo)
        self.theme_combo = QComboBox()
        self.theme_combo.addItems(["深色", "浅色"])
        layout.addWidget(QLabel("主题"))
        layout.addWidget(self.theme_combo)

        layout.addWidget(QLabel("网络"))
        ports = QHBoxLayout()
        self.discovery_port = QSpinBox()
        self.discovery_port.setRange(1024, 65535)
        self.service_port = QSpinBox()
        self.service_port.setRange(1024, 65535)
        ports.addWidget(QLabel("发现端口"))
        ports.addWidget(self.discovery_port)
        ports.addWidget(QLabel("服务端口"))
        ports.addWidget(self.service_port)
        layout.addLayout(ports)

        layout.addWidget(QLabel("可信设备"))
        self.trusted = QTextEdit()
        self.trusted.setReadOnly(True)
        self.trusted.setFixedHeight(76)
        layout.addWidget(self.trusted)
        revoke_row = QHBoxLayout()
        self.revoke_id = QLineEdit()
        self.revoke_id.setPlaceholderText("输入设备 ID 撤销授权")
        revoke = QPushButton("撤销信任")
        revoke.clicked.connect(self._revoke)
        revoke_row.addWidget(self.revoke_id)
        revoke_row.addWidget(revoke)
        layout.addLayout(revoke_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _load(self):
        c = self.config
        role_map = {"controller": 0, "controlled": 1, "both": 2}
        self.role_combo.setCurrentIndex(role_map.get(c.role, 0))
        self.allow_box.setChecked(bool(c.get("allow_connection")))
        auth_index = {"confirm": 0, "trusted": 1, "auto": 2}.get(c.get("auth_mode"), 0)
        self.auth_combo.setCurrentIndex(auth_index)
        quality_map = {name: index for index, name in enumerate(QUALITY_PRESETS)}
        self.quality_combo.setCurrentIndex(quality_map.get(normalize_preset(c.get("quality", "auto")), 0))
        self.theme_combo.setCurrentIndex(1 if c.get("theme") == "light" else 0)
        self.discovery_port.setValue(int(c.get("discovery_port", 47381)))
        self.service_port.setValue(int(c.get("service_port", 47382)))
        self._update_auth_hint()
        self._refresh_trusted()

    def _update_auth_hint(self):
        hints = [
            "首次连接需被控端点“允许连接”；可保存为可信设备。",
            "首次确认后，勾选自动信任的设备以后无需确认。",
            "只要本机“允许连接”开启，局域网内设备点击即可连，不再弹确认。仅建议在可信 WiFi 使用。",
        ]
        self.auth_hint.setText(hints[self.auth_combo.currentIndex()])

    def _refresh_trusted(self):
        known = self.config.get("known_devices", {})
        lines = []
        for device_id, info in known.items():
            mark = "自动" if info.get("auto") else "每次确认"
            lines.append(f"{info.get('name', '?')}  [{mark}]\n  {device_id}")
        self.trusted.setPlainText("\n".join(lines) if lines else "暂无可信设备")

    def _revoke(self):
        device_id = self.revoke_id.text().strip()
        if device_id:
            self.config.forget(device_id)
            self.revoke_id.clear()
            self._refresh_trusted()

    def accept(self):
        c = self.config
        c.set("role", ["controller", "controlled", "both"][self.role_combo.currentIndex()])
        c.set("allow_connection", self.allow_box.isChecked())
        c.set("auth_mode", ["confirm", "trusted", "auto"][self.auth_combo.currentIndex()])
        c.set("quality", QUALITY_PRESETS[self.quality_combo.currentIndex()])
        c.set("theme", "light" if self.theme_combo.currentIndex() == 1 else "dark")
        c.set("discovery_port", self.discovery_port.value())
        c.set("service_port", self.service_port.value())
        super().accept()


try:  # 只在真正显示画面时才需要，缺了也不该影响主界面启动
    import cv2
    import numpy as np
except Exception:  # pragma: no cover
    cv2 = None
    np = None


def _display_target(source: QSize, viewport: QSize, dpr: float, zoom: str,
                    native_if_fits: bool = False) -> QSize:
    if zoom == "one":
        return source
    width = max(1, int(viewport.width() * dpr))
    height = max(1, int(viewport.height() * dpr))
    if zoom == "width":
        return source.scaled(QSize(min(width, source.width()), source.height()), Qt.KeepAspectRatio)
    if native_if_fits and source.width() <= width and source.height() <= height:
        return source
    return source.scaled(QSize(width, height), Qt.KeepAspectRatio)


def _display_pixmap(img: QImage, target: QSize, dpr: float, sharp: bool = False) -> QPixmap:
    """按物理像素缩放，固定缩放算法以维持文字边缘的一致性。"""
    if target == img.size():
        pix = QPixmap.fromImage(img)
        pix._wd_image = img  # Qt 可在 RGB32 下共享外部像素缓冲
        pix.setDevicePixelRatio(dpr)
        return pix
    shrink = target.width() < img.width() or target.height() < img.height()
    pix = None
    fmt = img.format()
    if shrink and cv2 is not None and np is not None and fmt in (QImage.Format_RGB888, QImage.Format_RGB32):
        try:
            channels = 4 if fmt == QImage.Format_RGB32 else 3
            rows = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(
                img.height(), img.bytesPerLine())
            src = rows[:, : img.width() * channels].reshape(img.height(), img.width(), channels)
            interp = cv2.INTER_AREA if target.width() * 2 < img.width() else cv2.INTER_CUBIC
            small = cv2.resize(src, (target.width(), target.height()), interpolation=interp)
            # 较小窗口的字最容易被缩软。大画布保留单次缩放以减少界面线程开销。
            if sharp and target.width() * target.height() <= 1920 * 1080:
                soft = cv2.GaussianBlur(small, (3, 3), 0)
                small = cv2.addWeighted(small, 1.14, soft, -0.14, 0)
            view = QImage(small.data, target.width(), target.height(),
                          int(small.strides[0]), fmt)
            view._wd_rgb = small
            pix = QPixmap.fromImage(view)
            pix._wd_image = view
        except Exception:
            pix = None
    if pix is None:
        pix = QPixmap.fromImage(img.scaled(target, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
    # 标明物理像素比，避免系统再做一次放大（高 DPI 下这是最常见的发糊原因）。
    pix.setDevicePixelRatio(dpr)
    return pix


def _separator() -> QFrame:
    line = QFrame()
    line.setObjectName("vSeparator")
    line.setFixedWidth(1)
    line.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
    return line


class RemoteView(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.frame = QPixmap()
        self.frame_origin = QPointF()
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.ArrowCursor)

    def enterEvent(self, event):
        self.owner._set_pointer_over_frame(self.owner.native_pos(event.position()) is not None)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.owner._set_pointer_over_frame(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self.owner.mouse_press(event)

    def mouseReleaseEvent(self, event):
        self.owner.mouse_release(event)

    def mouseMoveEvent(self, event):
        self.owner.mouse_move(event)

    def wheelEvent(self, event):
        self.owner.mouse_wheel(event)

    def keyPressEvent(self, event):
        self.owner.key_press(event)

    def keyReleaseEvent(self, event):
        self.owner.key_release(event)

    def focusOutEvent(self, event):
        self.owner._suspend_input()
        super().focusOutEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.owner._update_grab_active()

    def paintEvent(self, event):
        painter = QPainter(self)
        bounds = QRectF(self.frame_origin, self.frame.deviceIndependentSize())
        left, top = math.ceil(bounds.left()), math.ceil(bounds.top())
        drawn = QRect(left, top, max(0, math.floor(bounds.right()) - left),
                      max(0, math.floor(bounds.bottom()) - top))
        borders = event.region().subtracted(QRegion(drawn))
        if not borders.isEmpty():
            painter.setClipRegion(borders)
            painter.fillRect(event.rect(), Qt.black)
            painter.setClipping(False)
        if not self.frame.isNull():
            painter.drawPixmap(self.frame_origin, self.frame)
        self.owner.paint_cursor(painter)
        painter.end()

    def show_frame(self, frame, origin):
        if frame.cacheKey() != self.frame.cacheKey() or origin != self.frame_origin:
            self.frame = frame
            self.frame_origin = origin
            self.update()


class RemoteWindow(QWidget):
    def __init__(self, client: ClientSession, device: dict, config, info: dict, main=None):
        super().__init__()
        self.main = main
        self.client = client
        self.device = device
        self.config = config
        self.canvas = QImage()
        self._rendered_frame = None
        self._rendered_pixmap = QPixmap()
        self._in_view = False
        self._view_timer = QTimer(self)
        self._view_timer.setSingleShot(True)
        self._view_timer.setInterval(0)
        self._view_timer.timeout.connect(self.update_view)
        self.offset = (0, 0)
        self._shown_size = (0, 0)
        self._pointer_over_frame = False
        self._cursor_key = None
        self._cursor_rect = None
        self.zoom = self._saved_zoom()
        self._prev_zoom = self.zoom
        self.remote_size = (1280, 720)
        self._down_vks = set()
        self._down_buttons = set()
        self._input_sent = False
        self._esc_sent = 0
        self._view_only = False
        self._key_queue = collections.deque()
        self._key_lock = threading.Lock()
        self._queue_keys = False
        self._grab = None
        self._key_timer = QTimer(self)
        self._key_timer.setInterval(8)
        self._key_timer.timeout.connect(self._drain_keys)
        self.reconnect_attempts = 0
        self._reconnect_inflight = False
        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setSingleShot(True)
        self.reconnect_timer.timeout.connect(self._try_reconnect)
        self.setWindowTitle(f"WiFiDesk · {device.get('name', '远程桌面')}")
        self.setMinimumSize(980, 560)
        self.setAcceptDrops(True)
        try:
            remote_w = max(320, min(7680, int(info.get("w", 1280))))
            remote_h = max(240, min(4320, int(info.get("h", 720))))
        except (TypeError, ValueError):
            remote_w, remote_h = 1280, 720
        self.remote_size = (remote_w, remote_h)
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        # 窗口尽量开满可用区域：缩放比例越接近 1:1，远处画面就越清楚。
        # 以前固定封顶 1600x1000，1080p 被控端只能缩到 0.8 左右，文字明显发虚。
        toolbar_h, frame_h = TOOLBAR_HEIGHT, 32
        if avail is not None:
            max_w = max(640, avail.width() - 8)
            max_h = max(420, avail.height() - frame_h - 4)
        else:
            max_w, max_h = 1920, 1080
        factor = min(1.0, (max_w - 2) / remote_w, (max_h - toolbar_h) / remote_h)
        factor = max(0.4, factor)
        if factor >= 0.999:
            self.zoom = "one"
        # 窗口模式默认"适应窗口"：必须整屏可见（含远端任务栏）。
        # "适应宽度"会让纵向被截掉，只保留为手动选项。
        win_w = max(980, int(round(remote_w * min(1.0, factor))) + 2)
        win_h = max(600, int(round(remote_h * factor)) + toolbar_h)
        self.resize(win_w, win_h)
        self._build()
        self.view.setFocus()
        self.zoom_combo.setCurrentIndex({"fit": 0, "width": 1, "one": 2}.get(self.zoom, 0))
        self.client.frame_ready.connect(self.set_frame)
        self.client.stats.connect(self.on_stats)
        self.client.diagnostics.connect(self.on_diagnostics)
        self.client.file_progress.connect(self.on_file_progress)
        self.client.cursor_visible.connect(self.on_cursor_visible)
        self.client.cursor_moved.connect(self.on_cursor_moved)
        self.client.connected.connect(self._on_reconnected)
        self.client.disconnected.connect(self._on_disconnected)
        self.show()
        if remote_w >= 1200 and self.zoom != "one":
            # 桌面级分辨率开满窗口，缩放交给"适应窗口"：既整屏可见又不浪费屏幕
            self.showMaximized()
        self._start_key_grab()
        self.set_frame()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ActivationChange, QEvent.WindowStateChange):
            self._update_grab_active()
            if hasattr(self, "view"):
                self._apply_cursor_mode()
        if event.type() == QEvent.WindowStateChange and not self.isMinimized():
            self._schedule_view()

    def hideEvent(self, event):
        self._suspend_input()
        super().hideEvent(event)

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.toolbar = QWidget()
        self.toolbar.setObjectName("toolbar")
        self.toolbar.setFixedHeight(TOOLBAR_HEIGHT)
        bar = QHBoxLayout(self.toolbar)
        bar.setContentsMargins(14, 7, 14, 7)
        bar.setSpacing(8)
        title = QLabel(self.device.get("name", "远程桌面"))
        title.setObjectName("sessionTitle")
        bar.addWidget(title)
        is_p2p = bool(self.device.get("p2p"))
        scope = QLabel("P2P" if is_p2p else "局域网")
        scope.setObjectName("pill" if is_p2p else "pillNeutral")
        bar.addWidget(scope)
        self.mode_label = QLabel("等待首帧")
        self.mode_label.setObjectName("pill")
        bar.addWidget(self.mode_label)
        bar.addWidget(_separator())
        bar.addStretch(1)

        self.quality_combo = QComboBox()
        self.quality_combo.addItems(QUALITY_LABELS)
        for index, tip in enumerate(QUALITY_TIPS):
            self.quality_combo.setItemData(index, tip, Qt.ToolTipRole)
        preset_index = QUALITY_PRESETS.index(self.client.quality) if self.client.quality in QUALITY_PRESETS else 0
        self.quality_combo.setCurrentIndex(preset_index)
        self.quality_combo.currentIndexChanged.connect(self._on_quality_changed)
        self.zoom_combo = QComboBox()
        self.zoom_combo.addItems(["适应窗口", "适应宽度", "1:1"])
        self.zoom_combo.currentIndexChanged.connect(self._on_zoom_changed)

        tool_group = QFrame()
        tool_group.setObjectName("toolGroup")
        tools = QHBoxLayout(tool_group)
        tools.setContentsMargins(8, 3, 8, 3)
        tools.setSpacing(6)
        quality_label = QLabel("画质")
        quality_label.setObjectName("subtext")
        zoom_label = QLabel("缩放")
        zoom_label.setObjectName("subtext")
        tools.addWidget(quality_label)
        tools.addWidget(self.quality_combo)
        tools.addWidget(zoom_label)
        tools.addWidget(self.zoom_combo)
        bar.addWidget(tool_group)
        bar.addWidget(_separator())

        stats_btn = QPushButton("状态")
        self.stats_btn = stats_btn
        stats_btn.setFocusPolicy(Qt.NoFocus)
        stats_btn.setObjectName("ghost")
        stats_btn.setCheckable(True)
        stats_btn.clicked.connect(self.toggle_stats)
        file_btn = QPushButton("发送文件")
        file_btn.setObjectName("ghost")
        file_btn.setToolTip("也可以把文件直接拖进窗口")
        file_btn.clicked.connect(self.pick_files)
        self.transfer_label = QLabel("")
        self.transfer_label.setObjectName("subtext")
        self.transfer_label.hide()
        self.cancel_file_btn = QPushButton("取消")
        self.cancel_file_btn.setObjectName("ghost")
        self.cancel_file_btn.setToolTip("取消当前文件传输")
        self.cancel_file_btn.clicked.connect(lambda: self.client.cancel_files())
        self.cancel_file_btn.hide()
        self.input_btn = QPushButton("只看")
        self.input_btn.setObjectName("ghost")
        self.input_btn.clicked.connect(self._toggle_view_only)
        snapshot_btn = self._snapshot_button()
        snapshot_btn.setObjectName("ghost")
        self.full_btn = QPushButton("全屏")
        self.full_btn.setObjectName("ghost")
        self.full_btn.setToolTip("全屏时系统快捷键发给远端；紧急释放：Ctrl+Alt+Shift+Q")
        self.full_btn.clicked.connect(self.toggle_fullscreen)
        close_btn = QPushButton("断开")
        close_btn.setObjectName("danger")
        close_btn.clicked.connect(self.close)
        for widget in (stats_btn, file_btn, self.transfer_label, self.cancel_file_btn,
                       self.input_btn, snapshot_btn, self.full_btn, close_btn):
            bar.addWidget(widget)
        self.toolbar_timer = QTimer(self)
        self.toolbar_timer.setSingleShot(True)
        self.toolbar_timer.timeout.connect(self._hide_fullscreen_toolbar)
        root.addWidget(self.toolbar)

        self.view = RemoteView(self)
        # 全屏时只留一个会自动隐藏的小胶囊，不再用 48px 长条盖住远端画面顶部。
        self.mini_bar = QFrame(self)
        self.mini_bar.setObjectName("miniBar")
        mini_row = QHBoxLayout(self.mini_bar)
        mini_row.setContentsMargins(12, 3, 6, 3)
        mini_row.setSpacing(4)
        self.mini_label = QLabel("已连接")
        mini_row.addWidget(self.mini_label)
        self.mini_input_btn = QPushButton("只看")
        self.mini_input_btn.clicked.connect(self._toggle_view_only)
        mini_row.addWidget(self.mini_input_btn)
        self.mini_snapshot = self._snapshot_button()
        mini_row.addWidget(self.mini_snapshot)
        mini_exit = QPushButton("退出全屏")
        mini_exit.setToolTip("Esc 已转发给远端；紧急释放键盘：Ctrl+Alt+Shift+Q")
        mini_exit.clicked.connect(self.toggle_fullscreen)
        mini_close = QPushButton("断开")
        mini_close.clicked.connect(self.close)
        mini_row.addWidget(mini_exit)
        mini_row.addWidget(mini_close)
        self.mini_bar.adjustSize()
        self.mini_bar.hide()
        # 1:1 时画面可能比窗口大，用滚动容器让满分辨率画面能平移查看，
        # 而不是被迫缩小（缩小是发糊的头号原因）。
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.view)
        self.scroll.setWidgetResizable(False)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setAlignment(Qt.AlignCenter)
        viewport = self.scroll.viewport()
        viewport.setObjectName("remoteViewport")
        viewport.setAttribute(Qt.WA_StyledBackground, True)
        self.scroll.setStyleSheet("QScrollArea, #remoteViewport { background:#000; border:none; }")
        self.scroll.viewport().installEventFilter(self)
        root.addWidget(self.scroll, 1)
        self.status_overlay = QFrame(self)
        self.status_overlay.setObjectName("statusOverlay")
        overlay_layout = QVBoxLayout(self.status_overlay)
        overlay_layout.setContentsMargins(16, 12, 16, 12)
        self.reconnect_label = QLabel("连接中断")
        self.reconnect_label.setTextFormat(Qt.PlainText)
        self.reconnect_label.setAlignment(Qt.AlignCenter)
        self.reconnect_label.setWordWrap(True)
        self.reconnect_now = QPushButton("立即重连")
        self.reconnect_now.clicked.connect(self._try_reconnect)
        overlay_layout.addWidget(self.reconnect_label)
        overlay_layout.addWidget(self.reconnect_now, 0, Qt.AlignCenter)
        self.status_overlay.hide()

        self.stats_panel = QFrame()
        self.stats_panel.setObjectName("card")
        self.stats_panel.hide()
        box = QVBoxLayout(self.stats_panel)
        self.stat_text = QLabel("FPS 0 · RTT 0 ms · 0 kbps")
        self.stat_text.setObjectName("mono")
        self.stat_text.setWordWrap(True)
        box.addWidget(self.stat_text)
        self.diag_text = QLabel("等待被控端诊断数据，请确认两端都使用诊断版")
        self.diag_text.setTextFormat(Qt.PlainText)
        self.diag_text.setWordWrap(True)
        box.addWidget(self.diag_text)
        self.diag_timeout = QTimer(self)
        self.diag_timeout.setSingleShot(True)
        self.diag_timeout.timeout.connect(
            lambda: self.diag_text.setText("诊断心跳已中断，以下为最后一次采样\n" + self.diag_text.text()))
        root.addWidget(self.stats_panel)

    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport() and event.type() == QEvent.Resize:
            # 合并到下一轮事件循环再重排：滚动条显隐会再次改变视口尺寸，
            # 在 resize 事件里同步重排容易来回触发，窗口一缩放就像卡住。
            self._schedule_view()
        return super().eventFilter(obj, event)

    def _schedule_view(self):
        # 用成员 QTimer 而不是 singleShot(callable)：窗口关闭后定时器随对象一起销毁，
        # 不会回调到已释放的控件上。已排队时不再重启，合并同一轮事件循环里的多帧。
        if not self.isMinimized() and not self._view_timer.isActive():
            self._view_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isFullScreen() and self.mini_bar.isVisible():
            self.mini_bar.move(max(0, (self.width() - self.mini_bar.width()) // 2), 8)
        self._place_overlay()
        self._schedule_view()

    def _place_overlay(self):
        if self.status_overlay.isVisible():
            rect = self.scroll.geometry()
            width = min(420, max(240, rect.width() - 48))
            height = max(108, self.status_overlay.sizeHint().height())
            self.status_overlay.setGeometry(
                rect.x() + (rect.width() - width) // 2,
                rect.y() + (rect.height() - height) // 2,
                width, height,
            )

    def set_frame(self):
        if self.sender() not in (None, self.client):
            return
        img = self.client.take_frame()
        if img is None or img.isNull():
            return
        self.canvas = img
        # 画面更新合并到下一轮事件循环：UI 忙时最多重绘一次，不堆积缩放任务。
        self._schedule_view()

    def _on_quality_changed(self, index):
        preset = QUALITY_PRESETS[index]
        self.client.set_quality(preset)
        # 远程窗口切档也写回配置，否则重启会回到上一次保存的档位。
        if self.config is not None:
            self.config.set("quality", preset)

    def _saved_zoom(self):
        try:
            state = self.config.get("window_state", {}) or {}
            if isinstance(state, dict):
                entry = state.get(str(self.device.get("id", ""))) or {}
                if isinstance(entry, dict) and entry.get("zoom") in ("fit", "width", "one"):
                    return entry["zoom"]
        except Exception:
            pass
        return "fit"

    def _save_window_state(self):
        try:
            state = self.config.get("window_state", {}) or {}
            if not isinstance(state, dict):
                state = {}
            state[str(self.device.get("id", ""))] = {"zoom": self.zoom}
            self.config.set("window_state", state)
        except Exception:
            pass

    def _on_zoom_changed(self, index: int):
        self.zoom = ("fit", "width", "one")[index]
        self._save_window_state()
        if self.zoom != "fit":
            self.scroll.horizontalScrollBar().setValue(0)
            self.scroll.verticalScrollBar().setValue(0)
        self.update_view()

    def update_view(self):
        if self._in_view or self.isMinimized():
            return
        self._in_view = True
        try:
            self._render_view()
        finally:
            self._in_view = False

    def _render_view(self):
        if self.canvas.isNull():
            return
        area = self.scroll.viewport().size()
        if area.width() < 8 or area.height() < 8:
            return
        dpr = max(1.0, self.view.devicePixelRatioF())
        clarity = self.client.quality == "qhd60"
        available = QSize(max(1, self.scroll.width() - 18), area.height()) if self.zoom == "width" else area
        target = _display_target(self.canvas.size(), available, dpr, self.zoom, native_if_fits=clarity)
        want = area if self.zoom == "fit" else QSize(math.ceil(target.width() / dpr),
                                                    math.ceil(target.height() / dpr))
        if self.view.size() != want:
            self.view.setFixedSize(want)
        render_key = (self.canvas.cacheKey(), target.width(), target.height(), dpr, clarity)
        if render_key != self._rendered_frame:
            self._rendered_pixmap = _display_pixmap(self.canvas, target, dpr, sharp=True)
            self._rendered_frame = render_key
        box = self.view.size()
        shown_w = target.width() / dpr
        shown_h = target.height() / dpr
        offset = (math.floor((box.width() * dpr - target.width()) / 2) / dpr,
                  math.floor((box.height() * dpr - target.height()) / 2) / dpr)
        self.view.show_frame(self._rendered_pixmap, QPointF(*offset))
        if (shown_w, shown_h) != self._shown_size or offset != self.offset:
            self._shown_size = (shown_w, shown_h)
            self.offset = offset
            self._pointer_over_frame = (self.view.underMouse()
                                        and self.native_pos(self.view.mapFromGlobal(QCursor.pos())) is not None)
            self._apply_cursor_mode()

    def native_pos(self, pos, clamp=False):
        width, height = self._shown_size
        if not width or not height:
            return None
        x = (pos.x() - self.offset[0]) / width
        y = (pos.y() - self.offset[1]) / height
        if clamp:
            return max(0.0, min(x, 1.0)), max(0.0, min(y, 1.0))
        if not (0 <= x < 1 and 0 <= y < 1):
            return None
        return x, y

    def mouse_press(self, event):
        if not self._accepts_input():
            return
        self.view.setFocus()
        pos = self.native_pos(event.position())
        self._set_pointer_over_frame(pos is not None)
        if not pos:
            return
        nx, ny = pos
        self._send_input({"a": "move", "nx": nx, "ny": ny})
        button = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MiddleButton: "middle"}.get(event.button())
        if button:
            self._down_buttons.add(button)
            self._send_input({"a": "down", "button": button})

    def mouse_release(self, event):
        button = {Qt.LeftButton: "left", Qt.RightButton: "right", Qt.MiddleButton: "middle"}.get(event.button())
        if button in self._down_buttons and self._accepts_input():
            pos = self.native_pos(event.position(), clamp=True)
            if pos is not None:
                self._send_input({"a": "move", "nx": pos[0], "ny": pos[1]})
            self._down_buttons.discard(button)
            self._send_input({"a": "up", "button": button})

    def mouse_move(self, event):
        pos = self.native_pos(event.position())
        self._set_pointer_over_frame(pos is not None)
        if not self._accepts_input():
            return
        # 全屏时只有把指针移到屏幕顶部才浮现小胶囊，平时完全让出画面
        if self.isFullScreen() and event.position().y() <= 4:
            self._peek_toolbar()
        if pos is None and self._down_buttons:
            pos = self.native_pos(event.position(), clamp=True)
        if pos:
            self._send_input({"a": "move", "nx": pos[0], "ny": pos[1]})

    def mouse_wheel(self, event):
        delta = event.angleDelta().y()
        if delta and self._accepts_input():
            # 保留原始滚动量，高精度滚轮（240/360）不再被压成一格。
            self._send_input({"a": "wheel", "delta": int(delta)})

    def key_press(self, event):
        if not self._accepts_keyboard():
            return
        if self._grab is not None and self._grab.active:
            return      # 键盘已由低级钩子接管，避免重复发送
        vk = qt_key_to_vk(event.key(), event.text())
        if vk:
            self._handle_remote_key(vk, True)

    def on_cursor_visible(self, visible: bool):
        self._apply_cursor_mode()

    def on_cursor_moved(self):
        self._apply_cursor_mode()

    def _set_pointer_over_frame(self, over):
        if self._pointer_over_frame != over:
            self._pointer_over_frame = over
            self._apply_cursor_mode()

    def _apply_cursor_mode(self):
        local = self._pointer_over_frame and self._accepts_input()
        sprite = self.client.cursor_sprite if self.client.cursor_on else None
        kind = self.client.cursor_kind if local and self.client.cursor_on else ""
        hot = self.client.cursor_hot
        shape = {
            "text": Qt.IBeamCursor, "cross": Qt.CrossCursor, "hand": Qt.PointingHandCursor,
            "size_we": Qt.SizeHorCursor, "size_ns": Qt.SizeVerCursor,
            "size_nwse": Qt.SizeFDiagCursor, "size_nesw": Qt.SizeBDiagCursor,
        }.get(kind, Qt.ArrowCursor)
        if shape != self._cursor_key:
            self._cursor_key = shape
            self.view.setCursor(shape)

        previous, self._cursor_rect = self._cursor_rect, None
        if not local and sprite is not None and all(self._shown_size) and not self.isMinimized():
            sx = self._shown_size[0] / self.remote_size[0]
            sy = self._shown_size[1] / self.remote_size[1]
            px, py = self.client.cursor_pos
            self._cursor_rect = QRectF(
                self.offset[0] + (px - hot[0]) * sx, self.offset[1] + (py - hot[1]) * sy,
                max(1, sprite.width() * sx), max(1, sprite.height() * sy),
            )
        for rect in (previous, self._cursor_rect):
            if rect is not None:
                self.view.update(rect.toAlignedRect().adjusted(-1, -1, 1, 1))

    def paint_cursor(self, painter):
        sprite = self.client.cursor_sprite
        if self._cursor_rect is None or sprite is None:
            return
        painter.drawImage(self._cursor_rect, sprite)

    def pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发送到被控端的文件")
        if paths:
            self.client.send_files(paths)

    def on_file_progress(self, info):
        name = str(info.get("name", ""))
        size = max(1, int(info.get("size", 1) or 1))
        sent = int(info.get("sent", 0) or 0)
        state = str(info.get("state", ""))
        speed = float(info.get("speed", 0) or 0)
        active = state == "progress" or (not state and sent < size)
        self._transfer_active = active
        if active:
            speed_txt = f" {speed / 1048576:.1f} MB/s" if speed > 0 else ""
            self._transfer_text = f"发送 {name} {sent * 100 // size}%{speed_txt}"
            self.transfer_label.setText(f"{self._transfer_text}（画面降帧）")
            self.cancel_file_btn.show()
        else:
            self.cancel_file_btn.hide()
            self._transfer_text = ""
            if state == "failed":
                self.transfer_label.setText(f"{name} 发送中断")
            else:
                self.transfer_label.setText(f"已发送 {name}")
            QTimer.singleShot(4000, self.transfer_label.hide)
        if self.isFullScreen():
            self.mini_label.setText(self._transfer_text or f"已发送 {name}")
        self.transfer_label.show()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        files = [path for path in paths if os.path.isfile(path)]
        if files:
            event.acceptProposedAction()
            self.client.send_files(files)
        else:
            super().dropEvent(event)

    def key_release(self, event):
        if not self._accepts_keyboard():
            return
        if self._grab is not None and self._grab.active:
            return
        vk = qt_key_to_vk(event.key(), event.text())
        if vk:
            self._handle_remote_key(vk, False)

    def release_all(self):
        self.view.clearFocus()
        self._suspend_input()

    def _toggle_view_only(self):
        self._view_only = not self._view_only
        label = "恢复控制" if self._view_only else "只看"
        self.input_btn.setText(label)
        self.mini_input_btn.setText(label)
        if self._view_only:
            self.release_all()
        else:
            self.view.setFocus()
            self._update_grab_active()
        self._apply_cursor_mode()
        if self.isFullScreen():
            self._peek_toolbar()

    def _snapshot_button(self):
        button = QPushButton("截图")
        menu = QMenu(button)
        menu.addAction("保存远端画面", self.save_snapshot)
        menu.addAction("启动本机截图工具", self._open_local_snipping)
        menu.addSeparator()
        menu.addAction("取回远端剪贴板", lambda: self.client.request_clipboard())
        menu.addAction("发送本机剪贴板", lambda: self.client.push_clipboard())
        button.setMenu(menu)
        return button

    def _open_local_snipping(self):
        self.release_all()
        if not QDesktopServices.openUrl(QUrl("ms-screenclip://capture/image")):
            QMessageBox.information(self, "本机截图", "可先切到「只看」，再使用本机截图快捷键。")

    def save_snapshot(self):
        frame = self.canvas
        if frame.isNull():
            QMessageBox.information(self, "截图", "还没有收到远端画面。")
            return
        suggested = time.strftime("WiFiDesk-%Y%m%d-%H%M%S.png")
        path, _ = QFileDialog.getSaveFileName(self, "保存远端截图", suggested, "PNG 图片 (*.png)")
        if path and not path.lower().endswith(".png"):
            path += ".png"
        if path and not frame.save(path, "PNG"):
            QMessageBox.warning(self, "截图", "截图保存失败，请检查目标位置是否可写。")

    def _send_input(self, event):
        if event.get("a") == "key" and event.get("vk") == 0x1B and event.get("down"):
            self._esc_sent += 1
        self._input_sent = True
        self.client.send_input(event)

    def _suspend_input(self):
        if self._grab is not None:
            self._grab.set_active(False)
        with self._key_lock:
            self._queue_keys = False
            self._key_queue.clear()
        self._key_timer.stop()
        self._down_vks.clear()
        self._down_buttons.clear()
        if self._input_sent:
            self._input_sent = False
            self.client.send_input({"a": "reset"})

    def _accepts_input(self):
        return (not self._view_only and self.isVisible() and not self.isMinimized() and self.isActiveWindow()
                and self.client.alive and self.client.connected_flag)

    def _accepts_keyboard(self):
        view = getattr(self, "view", None)
        return view is not None and view.hasFocus() and self._accepts_input()

    # ---- 键盘抓取 -------------------------------------------------------
    def _start_key_grab(self):
        if self._grab is not None:
            return
        try:
            from .wd_keyhook import KeyboardGrab
            grab = KeyboardGrab(self._enqueue_key)
            if grab.start():
                self._grab = grab
            else:
                grab.stop()
        except Exception:
            self._grab = None
        self._update_grab_active()

    def _enqueue_key(self, vk: int, down: bool, extended: bool) -> bool:
        # 运行在钩子线程：只入队，实际发送在界面线程做
        with self._key_lock:
            if not self._queue_keys:
                return False
            self._key_queue.append((vk, down, extended))
            return True

    def _update_grab_active(self):
        if not self._accepts_keyboard():
            self._suspend_input()
            return
        if self._grab is None:
            return
        if not self.isFullScreen():
            if self._grab.active:
                self._suspend_input()
            return
        with self._key_lock:
            self._queue_keys = True
        self._grab.set_active(True, int(self.winId()))
        if not self._key_timer.isActive():
            self._key_timer.start()

    def _drain_keys(self):
        while self._accepts_keyboard() and self._grab is not None and self._grab.owns_foreground():
            with self._key_lock:
                if not self._key_queue:
                    return
                vk, down, ext = self._key_queue.popleft()
            self._handle_remote_key(vk, down, ext)
        self._suspend_input()

    def _handle_remote_key(self, vk: int, down: bool, ext: bool = False):
        if not vk or (not down and vk not in self._down_vks):
            return
        ctrl = bool(self._down_vks & {0x11, 0xA2, 0xA3})
        # Ctrl+Alt+Shift+Q：本机保留的"松手"组合，退出全屏并释放键盘
        if (down and vk == 0x51 and ctrl
                and self._down_vks & {0x12, 0xA4, 0xA5}
                and self._down_vks & {0x10, 0xA0, 0xA1}):
            if self.isFullScreen():
                self.toggle_fullscreen()
            self.release_all()
            return
        if down:
            if ctrl and vk == 0x56:            # Ctrl+V
                self.client.push_clipboard()
            self._down_vks.add(vk)
        else:
            self._down_vks.discard(vk)
        self._send_input({"a": "key", "vk": vk, "down": down, "ext": ext})
        if down and ctrl and vk in (0x43, 0x58):  # Ctrl+C / Ctrl+X
            self.client.request_clipboard(after_copy=True)

    def _peek_toolbar(self):
        if not self.isFullScreen():
            return
        self.mini_bar.adjustSize()
        self.mini_bar.move(max(0, (self.width() - self.mini_bar.width()) // 2), 8)
        self.mini_bar.show()
        self.mini_bar.raise_()
        self.toolbar_timer.start(2200)

    def _hide_fullscreen_toolbar(self):
        if self.isFullScreen():
            if self.mini_snapshot.menu().isVisible():
                self.toolbar_timer.start(2200)
            else:
                self.mini_bar.hide()

    def _min_canvas_fits(self, width: int, height: int) -> bool:
        if not self.canvas.isNull():
            return self.canvas.width() <= width and self.canvas.height() <= height
        remote_w, remote_h = self.remote_size
        return remote_w <= width and remote_h <= height

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.toolbar_timer.stop()
            self.mini_bar.hide()
            self.showNormal()
            self.toolbar.show()
            self.stats_panel.setVisible(self.stats_btn.isChecked())
            self.full_btn.setText("全屏")
            # 回到窗口模式时恢复进入全屏前的缩放方式
            self.zoom = self._prev_zoom
            self.zoom_combo.setCurrentIndex(ZOOM_INDEX.get(self.zoom, 0))
            self._place_overlay()
            self.update_view()
            return
        self._prev_zoom = self.zoom
        self.showFullScreen()
        self.stats_panel.hide()
        self.toolbar.hide()          # 长条工具栏不进全屏，避免盖住远端画面顶部
        screen = self.screen()
        geo = screen.geometry() if screen else None
        dpr = self.view.devicePixelRatioF()
        fits = self._min_canvas_fits(int(geo.width() * dpr), int(geo.height() * dpr)) if geo else False
        # 全屏就是满屏：放得下就 1:1，放不下整体适应，都不留滚动条
        self.zoom = "one" if fits else "fit"
        self.zoom_combo.setCurrentIndex(ZOOM_INDEX.get(self.zoom, 0))
        self.view.setFocus()
        self.update_view()
        self._peek_toolbar()

    def toggle_stats(self, checked):
        self.stats_panel.setVisible(bool(checked))
        if self._accepts_input():
            self.view.setFocus()

    def on_diagnostics(self, data):
        try:
            ok, failed = int(data["ok"]), int(data["failed"])
            total = ok + failed
            rate = f"{ok / total:.1%}" if total else "—"
            pos = data["cursor"]
            xy = f"({int(pos[0])}, {int(pos[1])})" if pos else "—"
            target = data.get("target")
            goal = f"({int(target[0])}, {int(target[1])})" if target else "—"
            def ms(key):
                return f"{data[key]} ms" if data[key] is not None else "—"
            self.diag_text.setText(
                f'{data["backend"]}  采集 {data["fps"]} FPS    距抓屏返回 {ms("capture")}    '
                f'距新帧 {ms("frame")}    远端鼠标 {xy}（{ms("cursor_age")} 前）\n'
                f'目标 {goal}    本秒移动请求 {data.get("moves", "—")}    '
                f'直接定位成功/尝试 {data.get("direct", "—")}/{data.get("attempts", "—")}    '
                f'错误码 {data.get("direct_error") if data.get("direct_error") is not None else "—"}    '
                f'鼠标位置变化 {data.get("changed", "—")} 次    '
                f'GDI 最近比对 {data.get("probe") or "—"}\n'
                f'注入成功 {ok}/{total}（{rate}）    失败 {failed}    本秒最长 {ms("peak")}    '
                f'执行中 {ms("busy")}    排队 {data["queued"]}    溢出 {data["overflow"]}\n'
                f'键盘焦点 {"画面" if self._accepts_keyboard() else "未捕获"}    '
                f'Esc 按下累计    本机发送 {self._esc_sent}    远端收到 {data.get("esc_rx", "—")}    '
                f'系统注入成功 {data.get("esc_ok", "—")}')
        except (TypeError, ValueError, IndexError, KeyError, OverflowError):
            return
        self.diag_timeout.start(3500)

    def on_stats(self, data: dict):
        qos_pct = int(float(data.get("qos", 1.0)) * 100)
        qf = int(data.get("qf", 0) or 0)
        chroma = str(data.get("chroma", "") or "")
        detail = f" · {chroma}" if chroma else ""
        remote_w, remote_h = int(data.get("w", 0) or 0), int(data.get("h", 0) or 0)
        stream_w, stream_h = int(data.get("sw", 0) or 0), int(data.get("sh", 0) or 0)
        stream = f" · {stream_w}×{stream_h}" if stream_w and stream_h else ""
        scale = ""
        if stream_w and self._shown_size[0]:
            physical_width = self._shown_size[0] * self.view.devicePixelRatioF()
            scale = f" · 显示 {physical_width / stream_w:.0%}"
        self.mode_label.setText(
            f"{data.get('mode', '-')}{detail}{stream} · {data.get('fps', 0)} FPS"
        )
        self.mode_label.setToolTip(
            f"远端 {remote_w}×{remote_h}{scale} · 延迟 {data.get('rtt', 0)} ms · 自适应 {qos_pct}%"
        )
        dec = float(data.get("dec", 0) or 0)
        dec_txt = f"   解码 {dec:.0f} ms" if dec else ""
        input_ack = data.get("input_ack")
        input_txt = f"   点击确认 {input_ack:.1f} ms" if input_ack is not None else ""
        if self.isFullScreen():
            if getattr(self, "_transfer_active", False):
                self.mini_label.setText(getattr(self, "_transfer_text", "传输中"))
            else:
                self.mini_label.setText(
                    f"{data.get('mode', '-')} · {data.get('fps', 0)} FPS · "
                    f"延迟 {data.get('rtt', 0)} ms")
        self.stat_text.setText(
            f"FPS {data.get('fps', 0)}   RTT {data.get('rtt', 0)} ms{input_txt}   "
            f"{data.get('kbps', 0)} kbps{dec_txt}   JPEG 质量 {qf or '-'}   "
            f"自适应 {qos_pct}%   {data.get('mode', '-')}{detail}"
        )

    def _on_reconnected(self, _info=None):
        if self.sender() is not self.client:
            return
        self.reconnect_timer.stop()
        self.reconnect_attempts = 0
        self._reconnect_inflight = False
        self.status_overlay.hide()
        if all(self.client.remote_size):
            self.remote_size = self.client.remote_size
        self._apply_cursor_mode()
        self._update_grab_active()

    def _on_disconnected(self, reason):
        if self.sender() is not self.client or not self.isVisible() or self.client.manual:
            return
        self._suspend_input()
        self._reconnect_inflight = False
        delay_ms = min(2000 * (2 ** min(self.reconnect_attempts, 4)), 30000)
        self.reconnect_attempts += 1
        self.reconnect_label.setText(
            f"连接中断：{reason}\n{delay_ms // 1000} 秒后自动重连…")
        self.reconnect_now.setEnabled(True)
        self.status_overlay.show()
        self.status_overlay.raise_()
        self._place_overlay()
        self.reconnect_timer.start(delay_ms)

    def bind_client(self, client):
        self._suspend_input()
        old = self.client
        for signal, slot in (
            (old.frame_ready, self.set_frame), (old.stats, self.on_stats),
            (old.diagnostics, self.on_diagnostics),
            (old.connected, self._on_reconnected), (old.disconnected, self._on_disconnected),
            (old.file_progress, self.on_file_progress), (old.cursor_visible, self.on_cursor_visible),
            (old.cursor_moved, self.on_cursor_moved),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        old.stop()
        self.client = client
        client.frame_ready.connect(self.set_frame)
        client.stats.connect(self.on_stats)
        self.diag_timeout.stop()
        self._esc_sent = 0
        self.diag_text.setText("等待被控端诊断数据，请确认两端都使用诊断版")
        client.diagnostics.connect(self.on_diagnostics)
        client.connected.connect(self._on_reconnected)
        client.disconnected.connect(self._on_disconnected)
        client.file_progress.connect(self.on_file_progress)
        client.cursor_visible.connect(self.on_cursor_visible)
        client.cursor_moved.connect(self.on_cursor_moved)

    def _try_reconnect(self):
        if (not self.isVisible() or self.client.manual or self.client.connected_flag
                or self._reconnect_inflight):
            return
        self.reconnect_timer.stop()
        self._reconnect_inflight = True
        self.reconnect_now.setEnabled(False)
        self.reconnect_label.setText("正在重连…")
        if self.main is not None:
            if not self.main.reconnect_client(self.device, self.client):
                self._reconnect_inflight = False
                self.reconnect_label.setText("这个会话已被替换，请从设备列表重新连接。")
        else:
            client = ClientSession(self.config, self.device, self.client.quality,
                                   resume_token=self.client.resume_token)
            self.bind_client(client)
            client.start()

    def closeEvent(self, event):
        self.reconnect_timer.stop()
        self._view_timer.stop()
        self._suspend_input()
        if self._grab is not None:
            self._grab.stop()
            self._grab = None
        self.client.stop()
        super().closeEvent(event)


class MainWindow(QWidget):

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.setWindowTitle("WiFiDesk")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowSystemMenuHint)
        self.setWindowOpacity(0.0)
        self._fade_anim = None
        self.resize(880, 600)
        self.setMinimumSize(760, 500)
        self.devices = {}
        self.remote_windows = []
        self.client = None
        self.connecting_id = None
        self._load_p2p_devices()
        self.discovery = DiscoveryWorker(config)
        self.server = ServerSession(config)
        self._build()
        self._wire()
        self.apply_role()
        self.discovery.start()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        bar = DragBar(self)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(12, 0, 12, 0)
        icon_label = QLabel()
        app_icon = QApplication.instance().windowIcon()
        if not app_icon.isNull():
            icon_label.setPixmap(app_icon.pixmap(26, 26))
        bar_layout.addWidget(icon_label)
        brand = QLabel("WiFiDesk")
        brand.setObjectName("brand")
        bar_layout.addWidget(brand)
        bar_layout.addStretch(1)
        self.net_label = QLabel("●  局域网检测中…")
        self.net_label.setObjectName("statusOk")
        bar_layout.addWidget(self.net_label)
        settings = QPushButton("⚙  设置")
        settings.setObjectName("windowButton")
        settings.setToolTip("角色、授权与性能设置")
        settings.clicked.connect(self.open_settings)
        bar_layout.addWidget(settings)
        minimize = QPushButton("─")
        minimize.setObjectName("windowButton")
        minimize.clicked.connect(self.showMinimized)
        bar_layout.addWidget(minimize)
        close = QPushButton("×")
        close.setObjectName("windowButtonClose")
        close.clicked.connect(self.close)
        bar_layout.addWidget(close)
        root.addWidget(bar)

        info = QFrame()
        info.setObjectName("heroCard")
        info_layout = QHBoxLayout(info)
        info_layout.setContentsMargins(18, 14, 18, 14)
        info_layout.setSpacing(16)
        local = QVBoxLayout()
        local.setSpacing(4)
        eyebrow = QLabel("本机 · 局域网直连")
        eyebrow.setObjectName("eyebrow")
        local.addWidget(eyebrow)
        name_row = QHBoxLayout()
        dot = QLabel("●")
        dot.setObjectName("statusOk")
        dot.setStyleSheet("font-size:12px;")
        name_row.addWidget(dot)
        name_label = QLabel(self.config.device_name)
        name_label.setStyleSheet("font-weight:600; font-size:17px;")
        name_row.addWidget(name_label)
        name_row.addStretch(1)
        local.addLayout(name_row)
        self.state_label = QLabel("未允许远控 · 仅可连接其他设备")
        self.state_label.setObjectName("subtext")
        local.addWidget(self.state_label)
        info_layout.addLayout(local, 1)
        role_label = QLabel("角色")
        role_label.setObjectName("subtext")
        info_layout.addWidget(role_label)
        self.role_combo = QComboBox()
        self.role_combo.addItems(["控制端", "被控端", "双向模式"])
        self.role_combo.setFixedWidth(108)
        info_layout.addWidget(self.role_combo)
        self.allow_button = QPushButton("允许连接：关")
        self.allow_button.setCheckable(True)
        self.allow_button.setFixedWidth(122)
        info_layout.addWidget(self.allow_button)
        root.addWidget(info)

        head = QHBoxLayout()
        title = QLabel("附近设备")
        title.setObjectName("sectionTitle")
        head.addWidget(title)
        self.count_label = QLabel("0 台在线")
        self.count_label.setObjectName("pill")
        head.addWidget(self.count_label)
        head.addStretch(1)
        add_p2p = QPushButton("按地址连接")
        add_p2p.setObjectName("ghost")
        add_p2p.setToolTip("服务器打洞后，添加对端公网地址")
        add_p2p.clicked.connect(self.add_p2p_device)
        head.addWidget(add_p2p)
        refresh = QPushButton("刷新")
        refresh.setObjectName("ghost")
        refresh.clicked.connect(self.discovery.probe_now)
        head.addWidget(refresh)
        root.addLayout(head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.list_widget = QWidget()
        self.list_layout = QVBoxLayout(self.list_widget)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.list_widget)
        root.addWidget(self.scroll, 1)

        foot = QHBoxLayout()
        diag = QPushButton("网络诊断")
        diag.setObjectName("ghost")
        diag.setCheckable(True)
        diag.toggled.connect(self.toggle_diagnostics)
        foot.addWidget(diag)
        foot.addStretch(1)
        root.addLayout(foot)
        self.diag_text = QTextEdit()
        self.diag_text.setReadOnly(True)
        self.diag_text.setFixedHeight(110)
        self.diag_text.document().setMaximumBlockCount(600)
        self.diag_text.hide()
        root.addWidget(self.diag_text)

    def _load_p2p_devices(self):
        items = self.config.get("p2p_devices", [])
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                host = str(item.get("host", "")).strip()
                port = int(item.get("port", DEFAULT_SERVICE_PORT))
                if not host or not 1 <= port <= 65535:
                    continue
                fp = normalize_fingerprint(str(item.get("fp", "") or ""))
            except (TypeError, ValueError):
                continue
            device_id = str(item.get("id") or f"p2p:{host.lower()}:{port}")
            self.devices[device_id] = {
                "id": device_id,
                "name": str(item.get("name") or host),
                "ip": host,
                "port": port,
                "fp": fp,
                "p2p": not is_lan_ip(host),
                "manual": True,
                "seen": time.monotonic(),
            }

    def _save_p2p_devices(self):
        items = []
        for device in self.devices.values():
            if device.get("manual"):
                items.append({
                    "id": device.get("id", ""),
                    "name": device.get("name", ""),
                    "host": device.get("ip", ""),
                    "port": int(device.get("port", 0) or 0),
                    "fp": device.get("fp", ""),
                })
        self.config.set("p2p_devices", items)

    def add_p2p_device(self):
        dialog = P2PDialog(int(self.config.get("service_port", DEFAULT_SERVICE_PORT)), self)
        if dialog.exec() != QDialog.Accepted or not dialog.result_data:
            return
        data = dialog.result_data
        host, port = data["host"], data["port"]
        device_id = f"p2p:{host.lower()}:{port}"
        device = {
            "id": device_id,
            "name": data["name"],
            "ip": host,
            "port": port,
            "fp": data["fp"],
            "p2p": not is_lan_ip(host),
            "manual": True,
            "seen": time.monotonic(),
        }
        self.devices[device_id] = device
        self._save_p2p_devices()
        self.refresh_devices()
        self.append_log(f"已添加设备 {device['name']} @ {host}:{port}")
        self.on_connect(device)

    def _wire(self):
        role_map = {"controller": 0, "controlled": 1, "both": 2}
        self.role_combo.setCurrentIndex(role_map.get(self.config.role, 0))
        self.allow_button.setChecked(bool(self.config.get("allow_connection")))
        self._update_allow_text()
        self.role_combo.currentIndexChanged.connect(self.on_role_changed)
        self.allow_button.toggled.connect(self.on_allow_toggled)
        self.discovery.device_found.connect(self.on_device_found)
        self.discovery.device_lost.connect(self.on_device_lost)
        self.discovery.network_changed.connect(self._show_network)
        self.discovery.log.connect(self.append_log)
        self.server.auth_required.connect(self.on_auth_required)
        self.server.session_started.connect(self.on_session_started)
        self.server.session_ended.connect(self.on_session_ended)
        self.server.stats.connect(self.on_server_stats)
        self.server.log.connect(self.append_log)

    def append_log(self, text):
        self.diag_text.append(str(text))

    def _show_network(self, text, details):
        self.net_label.setText("●  " + text)
        self.net_label.setToolTip(details)
        if details != text:
            self.append_log(details)

    def on_device_found(self, device):
        device = dict(device)
        device["p2p"] = bool(device.get("p2p")) or not is_lan_ip(str(device.get("ip", "")))
        self.devices[device["id"]] = device
        self.refresh_devices()

    def on_device_lost(self, device_id):
        self.devices.pop(device_id, None)
        self.refresh_devices()

    def refresh_devices(self):
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                # deleteLater 要等事件循环，先移出布局/隐藏，避免旧空状态残留一帧。
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        known = self.config.get("known_devices", {})
        nearby_fps = {device["fp"] for device in self.devices.values()
                      if not device.get("manual") and device.get("fp")}
        visible = (device for device in self.devices.values()
                   if not device.get("manual") or device.get("fp") not in nearby_fps)
        devices = sorted(visible,
                         key=lambda d: (d["id"] not in known, d.get("name", "").lower()))
        can_control = self.config.may_control()
        for device in devices:
            paired = (bool(device.get("fp")) if (device.get("p2p") or device.get("manual"))
                      else device["id"] in known)
            row = DeviceRow(device, paired, can_control)
            if self.connecting_id == device["id"]:
                row.set_connecting(True)
            row.connect_requested.connect(self.on_connect)
            self.list_layout.insertWidget(self.list_layout.count() - 1, row)
        self.count_label.setText(f"{len(devices)} 台在线")
        if not devices:
            empty = QFrame()
            empty.setObjectName("emptyState")
            empty.setMaximumWidth(560)
            empty.setMinimumHeight(150)
            empty_layout = QVBoxLayout(empty)
            empty_layout.setContentsMargins(26, 22, 26, 22)
            empty_layout.setAlignment(Qt.AlignCenter)
            empty_layout.setSpacing(8)
            icon = QLabel("◎")
            icon.setObjectName("emptyIcon")
            icon.setAlignment(Qt.AlignCenter)
            title = QLabel("附近还没有设备")
            title.setStyleSheet("font-size:17px; font-weight:600;")
            title.setAlignment(Qt.AlignCenter)
            hint = QLabel("请确认被控端已打开“允许连接”。\n如果知道对端 IP，可点「按地址连接」直接连接。")
            hint.setObjectName("hint")
            hint.setAlignment(Qt.AlignCenter)
            hint.setWordWrap(True)
            empty_layout.addWidget(icon)
            empty_layout.addWidget(title)
            empty_layout.addWidget(hint)
            empty_row = QWidget()
            row_layout = QHBoxLayout(empty_row)
            row_layout.setContentsMargins(0, 8, 0, 8)
            row_layout.addStretch(1)
            row_layout.addWidget(empty)
            row_layout.addStretch(1)
            self.list_layout.insertWidget(0, empty_row)

    def on_connect(self, device, window=None, resume_token=None):
        if self.client:
            self.client.stop()
        self.connecting_id = device["id"]
        quality = window.client.quality if window else self.config.get("quality", "auto")
        token = resume_token if resume_token is not None else (
            window.client.resume_token if window else "")
        client = ClientSession(self.config, device, quality, resume_token=token)
        self.client = client
        client.connected.connect(self.on_connected)
        client.disconnected.connect(self.on_disconnected)
        client.state.connect(self.append_log)
        client.log.connect(self.append_log)
        if window:
            window.bind_client(client)
        client.start()
        if (device.get("p2p") or device.get("manual")) and not device.get("fp"):
            self.append_log("首次按地址连接，握手成功后会记录服务端指纹")
        self.append_log(f"正在连接 {device.get('name')} …")
        self.refresh_devices()

    def on_connected(self, info):
        if self.sender() is not self.client:
            return
        self.connecting_id = None
        device = self.client.device
        if (device.get("p2p") or device.get("manual")) and info.get("fp"):
            saved = self.devices.get(device.get("id", ""))
            if saved is not None and not saved.get("fp"):
                saved["fp"] = str(info["fp"])
                self._save_p2p_devices()
                self.append_log(f"已记录服务端指纹 {str(info['fp'])[:12]}…")
        self.refresh_devices()
        if any(w.client is self.client and w.isVisible() for w in self.remote_windows):
            return
        window = RemoteWindow(self.client, self.client.device, self.config, info, self)
        self.remote_windows.append(window)

    def reconnect_client(self, device, old_client):
        if self.client is not old_client:
            return False
        latest = self.devices.get(device["id"])
        if latest and latest.get("fp") == device.get("fp"):
            device = latest
        for window in self.remote_windows:
            if window.client is old_client and window.isVisible():
                self.on_connect(device, window, resume_token=old_client.resume_token)
                return True
        return False

    def on_disconnected(self, reason):
        if self.sender() is not self.client:
            return
        self.connecting_id = None
        self.append_log(f"连接断开：{reason}")
        self.refresh_devices()

    def on_auth_required(self, info):
        dialog = PairDialog(info, self)
        result = dialog.exec()
        self.server.resolve_auth(info["token"], result == QDialog.Accepted, dialog.auto_trusted)

    def on_session_started(self, info):
        scope = "P2P · " if info.get("p2p") else ""
        self.state_label.setText(f"●  {scope}正在被 {info.get('name')} 控制")
        self.state_label.setObjectName("statusDanger")
        self.state_label.style().polish(self.state_label)
        suffix = "（安全重连）" if info.get("resumed") else ""
        self.append_log(f"已授权 {info.get('name')} @ {info.get('ip')}，短码 {info.get('code')}{suffix}")

    def on_session_ended(self, reason):
        self.state_label.setText("未允许远控 · 仅可连接其他设备")
        self.state_label.setObjectName("subtext")
        self.state_label.style().polish(self.state_label)
        self.append_log(reason)

    def on_server_stats(self, data):
        codec = str(data.get("codec", "") or "")
        detail = f" · {codec}" if codec else ""
        enc = float(data.get("enc", 0) or 0)
        cap = float(data.get("cap", 0) or 0)
        scale = int(data.get("scale", 100) or 100)
        extra = ""
        if cap:
            extra += f" · 采集 {cap:.0f}ms"
        if enc:
            extra += f" · 编码 {enc:.0f}ms"
        if scale < 100:
            extra += f" · 编码 {scale}%"
        bitrate = int(data.get("bitrate", 0) or 0)
        if bitrate:
            extra += f" · 目标 {bitrate // 1_000_000}M"
        self.state_label.setText(
            f"正在被控 · {data.get('mode')}{detail} · {data.get('fps')} FPS · {data.get('kbps')} kbps"
            f"{extra} · 自适应 {int(float(data.get('qos', 1.0)) * 100)}%"
        )

    def on_role_changed(self, index):
        role = ["controller", "controlled", "both"][index]
        self.config.set("role", role)
        self.apply_role()

    def on_allow_toggled(self, checked):
        self.config.set("allow_connection", checked)
        self._update_allow_text()
        self.apply_role()

    def _update_allow_text(self):
        checked = self.allow_button.isChecked()
        self.allow_button.setText(f"允许连接：{'开' if checked else '关'}")
        self.allow_button.setObjectName("primary" if checked else "")
        self.allow_button.style().polish(self.allow_button)

    def apply_role(self):
        role_map = {"controller": 0, "controlled": 1, "both": 2}
        self.role_combo.blockSignals(True)
        self.role_combo.setCurrentIndex(role_map.get(self.config.role, 0))
        self.role_combo.blockSignals(False)
        self.allow_button.setEnabled(self.config.may_be_controlled())
        if self.config.may_be_controlled() and self.config.get("allow_connection"):
            self.server.start()
        else:
            self.server.stop()
            self.state_label.setText("未允许远控 · 仅可连接其他设备")
        self.discovery.probe_now()
        self.refresh_devices()

    def open_settings(self):
        dialog = SettingsDialog(self.config, self)
        if dialog.exec() == QDialog.Accepted:
            wd_theme.apply_theme(QApplication.instance(), str(self.config.get("theme", "dark")))
            self.allow_button.setChecked(bool(self.config.get("allow_connection")))
            self._update_allow_text()
            self.apply_role()
            self.append_log("设置已保存")

    def toggle_diagnostics(self, checked):
        self.diag_text.setVisible(bool(checked))

    def showEvent(self, event):
        super().showEvent(event)
        if self._fade_anim is None:
            self._fade_anim = QPropertyAnimation(self, b"windowOpacity")
            self._fade_anim.setDuration(160)
            self._fade_anim.setStartValue(0.0)
            self._fade_anim.setEndValue(1.0)
            self._fade_anim.start()

    def closeEvent(self, event):
        if self.client:
            self.client.stop()
        for window in list(self.remote_windows):
            window.close()
        self.server.stop()
        self.discovery.stop()
        super().closeEvent(event)
