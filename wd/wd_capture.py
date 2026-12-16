"""屏幕采集与分块差异检测。

优先使用 DXGI Desktop Duplication（dxcam），它能正确采集浏览器、Electron、
视频播放器等硬件加速窗口；不可用时回退 PIL/GDI。分块比较仍用 NumPy，
不逐像素 Python 循环。
"""
import threading
import time
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from math import isfinite

import cv2
import numpy as np
from PIL import ImageGrab

from .wd_cursor import draw as _draw_cursor

# dxcam 的 Duplicator 是进程级单例，多会话并发抓屏会触发原生崩溃。
_CAMERA_LOCK = threading.Lock()

# 参考 RustDesk 的预设分层：清晰档优先保文字边缘，低延迟档优先保帧率。
# dynamic_ratio 是切换到整帧 JPEG 的阈值，越高越偏向无损瓦片。
# crf 为 H.264 恒定质量：ABR 在画面突然变化时会先糊一段，CRF 立刻按内容给足码率。
PRESETS = {
    "auto": {"tile": 96, "fps": 60, "quality": 96, "dynamic_ratio": 0.55,
             "full_chroma": False, "zlib_level": 1, "bitrate": 60_000_000, "crf": 16,
             "hybrid": False, "chroma": "420", "prefer_hardware": True},
    "office": {"tile": 64, "fps": 30, "quality": 96, "dynamic_ratio": 0.85,
               "full_chroma": False, "zlib_level": 1, "bitrate": 40_000_000, "crf": 16,
               "hybrid": True, "chroma": "420", "prefer_hardware": True},
    # 清晰优先：固定软件 4:4:4，保留 ClearType 彩色边缘；CPU 负载高于硬件档。
    "clarity": {"tile": 64, "fps": 30, "quality": 98, "dynamic_ratio": 0.55,
                "full_chroma": True, "zlib_level": 1, "bitrate": 50_000_000, "crf": 14,
                "hybrid": False, "chroma": "444", "codec": "libx264rgb"},
    # 1080P 超清（内部 key 保留 qhd60 兼容旧配置）：最高 1080p、目标 60 FPS。
    # 硬件 4:2:0 稳定 60 FPS；要 4:4:4 请选「清晰优先」。
    "qhd60": {"tile": 64, "fps": 60, "quality": 96, "dynamic_ratio": 0.55,
              "full_chroma": False, "zlib_level": 1, "bitrate": 80_000_000, "crf": 16,
              "hybrid": False, "chroma": "420", "prefer_hardware": True,
              "max_width": 1920, "max_height": 1080},
    # 流畅优先：固定 1080p + 60 FPS 硬件编码，参数比超清更轻，优先保帧率。
    "latency": {"tile": 96, "fps": 60, "quality": 92, "dynamic_ratio": 0.55,
                "full_chroma": False, "zlib_level": 1, "bitrate": 60_000_000, "crf": 18,
                "hybrid": False, "chroma": "420", "prefer_hardware": True,
                "max_width": 1920, "max_height": 1080},
    "power": {"tile": 192, "fps": 15, "quality": 75, "dynamic_ratio": 0.55,
              "full_chroma": False, "zlib_level": 1, "bitrate": 6_000_000, "crf": 26,
              "hybrid": False, "chroma": "420", "codec": "libx264", "fast": True,
              "max_width": 1280, "max_height": 720},
}

_LEGACY_PRESETS = {"sharp": "clarity", "pixel": "office"}


def normalize_preset(preset):
    return _LEGACY_PRESETS.get(preset, preset)


class AdaptiveQuality:
    """结合本次连接的基础 RTT 与连续拥塞信号调整画质。"""

    def __init__(self, preset: str = "auto"):
        preset = normalize_preset(preset)
        self.preset = preset if preset in PRESETS else "auto"
        self.base = dict(PRESETS[self.preset])
        self.params = dict(self.base)
        self.level = 1.0
        self._rtt_samples = deque(maxlen=45)
        self.rtt_baseline = 0.0
        self.rtt_excess = None
        self._bad_samples = self._good_samples = 0
        self.last_change = time.monotonic()
        self._set_floors()

    def _set_floors(self):
        self.keep_detail = self.base["chroma"] == "444"
        self.floor_quality = 90 if self.keep_detail else 55
        self.floor_fps = max(15, self.base["fps"] // 2)

    def set_preset(self, preset: str):
        preset = normalize_preset(preset)
        self.preset = preset if preset in PRESETS else "auto"
        self.base = dict(PRESETS[self.preset])
        self.params = dict(self.base)
        self.level = 1.0
        self._bad_samples = self._good_samples = 0
        self.last_change = time.monotonic()
        self._set_floors()

    def observe(self, rtt_ms: float = 0.0, pending: int = 0, dropped: int = 0,
                loss=None, active: bool = True) -> bool:
        rtt = float(rtt_ms or 0.0)
        self.rtt_excess = None
        if rtt > 0 and isfinite(rtt):
            self._rtt_samples.append(rtt)
            ordered = sorted(self._rtt_samples)
            self.rtt_baseline = ordered[(len(ordered) - 1) // 5]
            self.rtt_excess = max(0.0, rtt - self.rtt_baseline)
        if not active:
            self._bad_samples = self._good_samples = 0
            return False

        delayed = self.rtt_excess is not None and self.rtt_excess >= (55 if loss is not None else 45)
        losing_frames = dropped > 0 if loss is None else dropped >= 2 and loss > 0.05
        bad = delayed or pending >= 2 or losing_frames
        if self.rtt_excess is None and not bad:
            return False
        good = (self.rtt_excess is not None and self.rtt_excess < 18
                and pending == 0 and dropped == 0 and (loss is None or loss < 0.01))
        self._bad_samples = min(3, self._bad_samples + 1) if bad else 0
        self._good_samples = min(3, self._good_samples + 1) if good else 0
        now = time.monotonic()
        if now - self.last_change < 2.0:
            return False
        if self._bad_samples == 3:
            target = max(0.55, self.level - 0.15)
        elif self._good_samples == 3:
            target = min(1.0, self.level + 0.05)
        else:
            return False
        if abs(target - self.level) < 0.01:
            return False
        self.level = target
        self._apply()
        self._bad_samples = self._good_samples = 0
        self.last_change = now
        return True

    def _apply(self):
        base = self.base
        fps = int(round(base["fps"] * (self.level if self.keep_detail else 0.7 + 0.3 * self.level)))
        fps = max(self.floor_fps, min(base["fps"], fps))
        quality = int(round(base["quality"] - (1.0 - self.level) * 22))
        quality = max(self.floor_quality, min(base["quality"], quality))
        self.params.update(base)
        self.params["fps"] = fps
        self.params["quality"] = quality
        self.params["dynamic_ratio"] = min(0.95, base["dynamic_ratio"] + (1.0 - self.level) * 0.25)
        self.params["zlib_level"] = 1 if self.level < 0.8 else base["zlib_level"]
        self.params["bitrate"] = max(1_500_000, int(base["bitrate"] * (0.55 + 0.45 * self.level)))
        # 链路变差时放宽 CRF（牺牲细节换码率），而不是一刀切降分辨率。
        # 幅度要克制：CRF 一涨，静态文字就整片发糊，而远程桌面绝大部分时间看的正是静态字。
        if not self.keep_detail:
            self.params["crf"] = int(round(min(30, base.get("crf", 20) + (1.0 - self.level) * 4)))


class ScreenCapture:
    def __init__(self, preset: str = "auto"):
        self.params = dict(PRESETS.get(normalize_preset(preset), PRESETS["auto"]))
        self.prev = None
        self.black = False
        self.backend = "PIL"
        self.backend_error = ""
        self._camera = None
        self._camera_retry_at = 0.0
        self._last_dxgi = 0.0
        self._probe_at = 0.0
        self._gdi_active_until = 0.0
        self._probe_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wd-gdi")
        self._probe_job = None
        self.probe_status = ""
        self._last = None
        self._closed = False
        self._first = True
        self._last_cursor_visible = False
        self.cursor_visible = True
        # 主控端支持本地画指针时置 False：指针由主控端按原生分辨率绘制，
        # 既不糊，也不会因为指针移动而整片图块重传。
        self.draw_cursor = True

    def set_preset(self, preset: str):
        self.params = dict(PRESETS.get(normalize_preset(preset), PRESETS["auto"]))
        self.prev = None
        self.black = False

    def frame_size(self):
        """不启动 DXGI 的尺寸探测，供握手阶段使用。"""
        try:
            image = ImageGrab.grab()
            return image.height, image.width
        except Exception:
            return 1080, 1920

    def _ensure_camera(self):
        if self._camera is not None or self._closed:
            return self._camera
        if time.monotonic() < self._camera_retry_at:
            return None
        try:
            import dxcam
            self._camera = dxcam.create(output_color="RGB")
            self.backend = "DXGI"
            self.backend_error = ""
        except Exception as exc:
            self.backend = "PIL"
            self.backend_error = f"{type(exc).__name__}: {exc}"
            self._camera_retry_at = time.monotonic() + 10.0
        return self._camera

    def _drop_camera(self, reason: str):
        self.backend = "PIL"
        self.backend_error = reason
        camera, self._camera = self._camera, None
        if camera is not None:
            try:
                camera.release()
            except Exception:
                pass
        self._last = None
        self._first = True
        self._camera_retry_at = time.monotonic() + 10.0

    @staticmethod
    def _read_layered():
        return np.asarray(ImageGrab.grab(include_layered_windows=True))

    def _probe_layered(self, input_at):
        """DXGI 没有新帧时按需检查分层窗口。静止桌面不持续抓 GDI。"""
        now = time.monotonic()
        if self._closed or self._last is None:
            return None
        if self._probe_job is None:
            if (not input_at or now - input_at > 1.0
                    or now - self._last_dxgi < 0.25 or now < self._probe_at):
                return None
            try:
                self._probe_job = self._probe_pool.submit(self._read_layered)
            except RuntimeError:
                return None
            self._probe_at = now + 0.5
            return None
        if not self._probe_job.done():
            return None
        job, self._probe_job = self._probe_job, None
        try:
            cur = job.result()
            if cur.shape != self._last.shape or cur.dtype != self._last.dtype:
                self.probe_status = "尺寸不符"
                return None
            if self._is_black(cur):
                self.probe_status = "黑帧"
                return None
            changed = cv2.norm(cur, self._last, cv2.NORM_INF) != 0
        except Exception as exc:
            self.probe_status = type(exc).__name__
            return None
        self.probe_status = "有变化" if changed else "相同"
        if changed:
            self._gdi_active_until = now + 0.35
        if now < self._gdi_active_until:
            self._probe_at = now
        if not changed:
            return None
        self.backend = "GDI"
        self.black = False
        self._last = cur
        return cur

    def grab(self, input_at=0.0):
        """取一帧；桌面没有变化时返回 None，调用方据此跳过编码与发送。"""
        camera = self._ensure_camera()
        if camera is not None:
            try:
                with _CAMERA_LOCK:
                    frame = camera.grab(new_frame_only=not self._first)
            except Exception as exc:
                self._drop_camera(f"{type(exc).__name__}: {exc}")
                frame = None
            if frame is not None:
                cur = np.asarray(frame)
                if cur.ndim == 3 and cur.shape[2] == 3:
                    self._last_dxgi = time.monotonic()
                    if self._probe_job is not None:
                        self._probe_job.cancel()
                        self._probe_job = None
                    self._gdi_active_until = self._probe_at = 0.0
                    self.backend = "DXGI"
                    self.probe_status = ""
                    self._first = False
                    self._last = cur
                    if self.draw_cursor:
                        try:
                            self.cursor_visible = bool(_draw_cursor(cur))
                        except Exception:
                            self.cursor_visible = False
                    else:
                        self.cursor_visible = False
                    self.black = self._is_black(cur)
                    return cur
            if self._camera is not None and not self._first:
                return self._probe_layered(input_at)
        cur = np.array(ImageGrab.grab(include_layered_windows=True))
        self._first = False
        if self.draw_cursor:
            try:
                self.cursor_visible = bool(_draw_cursor(cur))
            except Exception:
                self.cursor_visible = False
        else:
            self.cursor_visible = False
        if (self._last is not None and cur.shape == self._last.shape
                and self.cursor_visible == self._last_cursor_visible
                and cv2.norm(cur, self._last, cv2.NORM_INF) == 0):
            return None
        self._last = cur
        self._last_cursor_visible = self.cursor_visible
        self.black = self._is_black(cur)
        return cur

    @staticmethod
    def _is_black(cur: np.ndarray) -> bool:
        # 锁屏/切换用户/安全桌面时可能抓到全黑，先标记避免把黑帧发出去。
        return bool(cur.size and cur[::16, ::16].mean() < 2.0)

    def close(self):
        # dxcam.create 是进程内单例；重连时旧会话若 release，会让新会话
        # 拿到已失效的相机。这里只断开引用，让下一次连接复用同一个相机。
        self._closed = True
        self._probe_pool.shutdown(wait=False, cancel_futures=True)
        self._camera = None
        self._last = None
        self._first = True

    def _store_prev(self, cur: np.ndarray):
        """复用上一帧缓冲区，避免每帧分配/释放 6MB 图像。"""
        if (self.prev is None or self.prev.shape != cur.shape
                or self.prev.dtype != cur.dtype):
            self.prev = cur.copy()
        else:
            np.copyto(self.prev, cur)

    def diff(self, cur: np.ndarray):
        """按行带找变化区域，返回合并后的矩形列表。

        以前逐块调用 np.array_equal，1080p 要 500 多次 Python 调用（约 9ms）；
        现在整帧比较一次再按行带合并（含 prev 拷贝约 6ms），而且矩形数从几百
        降到个位数，后面 zlib 的调用次数和体积都更小。矩形是任意尺寸，协议不用改。
        """
        h, w = cur.shape[:2]
        tile = int(self.params["tile"])
        if self.prev is None or self.prev.shape != cur.shape:
            return self.snapshot(cur), 1.0
        prev = self.prev
        # 逐通道取"或"：整帧一次向量化比较约 4.6ms，比逐块 array_equal 快一倍，
        # 而且单通道 1 级变化也不会漏（用灰度差值会漏掉蓝通道的极小变化）。
        mask = prev[:, :, 0] != cur[:, :, 0]
        for channel in (1, 2):
            mask |= prev[:, :, channel] != cur[:, :, channel]
        changed = []
        area = 0
        for y in range(0, h, tile):
            y2 = min(tile, h - y)
            cols = mask[y:y + y2].any(axis=0)
            if not cols.any():
                continue
            idx = np.flatnonzero(cols)
            # 间隔小于一个图块的变化合并成一条，减少压缩调用
            cuts = np.flatnonzero(np.diff(idx) >= tile)
            starts = np.r_[idx[0], idx[cuts + 1]]
            ends = np.r_[idx[cuts], idx[-1]]
            for start, end in zip(starts, ends):
                width = int(end - start + 1)
                changed.append((int(start), y, width, y2))
                area += width * y2
        self._store_prev(cur)
        return changed, (area / float(h * w) if h and w else 0.0)

    def snapshot(self, cur: np.ndarray):
        """整帧刷新按行带切分：一次压缩的数据量更大、调用更少，比逐块快一半。"""
        h, w = cur.shape[:2]
        band = max(64, min(256, int(self.params["tile"]) * 4))
        tiles = [(0, y, w, min(band, h - y)) for y in range(0, h, band)]
        self._store_prev(cur)
        return tiles

    def pack_tiles(self, cur: np.ndarray, tiles, level: int = None):
        parts = []
        meta = []
        if level is None:
            level = int(self.params.get("zlib_level", 1))
        for x, y, tw, th in tiles:
            raw = cur[y:y + th, x:x + tw].tobytes()
            comp = zlib.compress(raw, level)
            meta.append([x, y, tw, th, len(comp), len(raw)])
            parts.append(comp)
        return meta, b"".join(parts)

    @staticmethod
    def resize(cur: np.ndarray, size) -> np.ndarray:
        if (cur.shape[1], cur.shape[0]) == size:
            return cur
        return cv2.resize(cur, size, interpolation=cv2.INTER_AREA)

    @staticmethod
    def encode_jpeg(cur: np.ndarray, quality: int, full_chroma: bool = False) -> bytes:
        bgr = cv2.cvtColor(cur, cv2.COLOR_RGB2BGR)
        options = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        if full_chroma:
            options.extend([int(cv2.IMWRITE_JPEG_SAMPLING_FACTOR), int(cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444)])
        ok, buf = cv2.imencode(".jpg", bgr, options)
        if not ok:
            raise RuntimeError("JPEG 编码失败")
        return buf.tobytes()
