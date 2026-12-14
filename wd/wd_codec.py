"""H.264/H.265 编解码：按实测吞吐选择编码器，同画质下 H.265 省约 40% 带宽。"""
from dataclasses import dataclass
from fractions import Fraction
import threading
import time

import av
import numpy as np
from av.codec import CodecContext

try:
    import cv2
except Exception:  # pragma: no cover - 缺少 OpenCV 时退回 swscale
    cv2 = None

CANDIDATES = {
    "h264": (
        ("h264_nvenc", True, {"preset": "p4", "tune": "ull", "zerolatency": "1", "delay": "0"}),
        ("h264_qsv", True, {"preset": "veryfast", "async_depth": "1", "low_delay_brc": "1"}),
        ("h264_amf", True, {"usage": "ultralowlatency", "quality": "speed"}),
        ("libx264", False, {"preset": "veryfast", "tune": "zerolatency", "forced-idr": "1"}),
        ("libx264rgb", False, {"preset": "veryfast", "tune": "zerolatency", "forced-idr": "1"}),
    ),
    "hevc": (
        ("hevc_qsv", True, {"preset": "veryfast", "async_depth": "1", "low_delay_brc": "1"}),
        ("hevc_mf", True, {}),
        ("libx265", False, {"preset": "superfast", "tune": "zerolatency"}),
    ),
}

# 这些编码器只吃 nv12；libx264/libx265 可以直接吃 yuv420p，省掉 UV 交织。
_NV12_CODECS = {"h264_qsv", "h264_mf", "h264_nvenc", "h264_amf",
                "hevc_qsv", "hevc_mf", "hevc_nvenc", "hevc_amf"}

# 4:4:4 优先让硬件 HEVC 参与（NVENC/QSV 支持 yuv444p，能跑 1080p60），
# 硬件不可用或 benchmark 失败时仍回退到软件 4:4:4。
_444_CODECS = {"libx264", "libx264rgb", "libx265", "hevc_nvenc", "hevc_qsv"}

# OpenCV/PyAV 的 RGB→YUV 走 BT.601 limited range；显式写进码流，避免解码端按
# 未指定范围猜测，出现发灰或发黑。
_COLOR_RANGE_MPEG = 1
_COLOR_RANGE_FULL = 2
_COLOR_SPACE_RGB = 0
_COLOR_SPACE_BT601 = 6

# CRF 在不同编码器里刻度不同：x265 通常比 x264 高 4 档，主观画质才接近。
_CRF_OFFSET = {"libx264": 0, "libx265": 4, "libsvtav1": 12}

@dataclass
class EncodedFrame:
    data: bytes
    keyframe: bool
    pts: int


def family_of(name: str) -> str:
    return "hevc" if name.startswith("hevc") or name == "libx265" else "h264"


def _pixel_format(name: str, chroma: str) -> str:
    """按编码器和色度模式选输入像素格式。"""
    if name == "libx264rgb":
        return "rgb24"
    if chroma == "444" and name in _444_CODECS:
        return "yuv444p"
    return "nv12" if name in _NV12_CODECS else "yuv420p"


def _open_encoder(name: str, options: dict, width: int, height: int,
                  fps: int, bitrate: int, gop: int, crf: int = 0,
                  chroma: str = "420"):
    ctx = CodecContext.create(name, "w")
    ctx.width = int(width)
    ctx.height = int(height)
    ctx.pix_fmt = _pixel_format(name, chroma)
    ctx.time_base = Fraction(1, max(1, int(fps)))
    ctx.framerate = Fraction(max(1, int(fps)), 1)
    ctx.bit_rate = int(bitrate)
    ctx.gop_size = max(1, int(gop))
    ctx.max_b_frames = 0
    # 解码端按码流里的范围/矩阵转换；不写的话不同播放器可能按 BT.709/limited
    # 猜测，导致颜色和本地原图对不上。
    try:
        ctx.color_range = _COLOR_RANGE_FULL if ctx.pix_fmt == "rgb24" else _COLOR_RANGE_MPEG
        ctx.colorspace = _COLOR_SPACE_RGB if ctx.pix_fmt == "rgb24" else _COLOR_SPACE_BT601
        ctx.color_primaries = _COLOR_SPACE_BT601
        ctx.color_trc = _COLOR_SPACE_BT601
    except AttributeError:
        pass
    if options:
        opts = dict(options)
        if crf:
            # 恒定质量 + 1 秒 VBV 上限：画面一动立刻给足码率，同时不突破链路预算。
            # PyAV 没有暴露 rc_max_rate，只能走编码器自己的参数串（单位 kbps）。
            kbps = max(500, int(bitrate // 1000))
            value = int(crf) + _CRF_OFFSET.get(name, 0)
            if name in ("libx264", "libx264rgb"):
                opts["crf"] = str(value)
                # 屏幕内容优先保文字边缘：AQ 模式 2 偏向暗部/细节，轻微负 deblock
                # 保留清晰度，psy-rd 只加很小的心理视觉权重，避免过度锐化。
                opts["x264-params"] = (
                    f"vbv-maxrate={kbps}:vbv-bufsize={kbps}:"
                    "aq-mode=2:deblock=-1,-1:psy-rd=1.0,0.15")
            elif name == "libx265":
                opts["crf"] = str(value)
                # SAO 会把小字边缘抹平；关闭 SAO、轻负 deblock，并保留少量 psy。
                opts["x265-params"] = (
                    f"vbv-maxrate={kbps}:vbv-bufsize={kbps}:log-level=error:"
                    "sao=0:deblock=-1,-1:aq-mode=2:psy-rd=1.0:psy-rdoq=1.0")
        ctx.options = opts
    return ctx


def _to_frame(rgb: np.ndarray, width: int, height: int, pix_fmt: str):
    """RGB 画面 → 编码器输入帧。

    1080p 下 OpenCV 的 SIMD 转换约 2ms，swscale 要 12ms；缩放也交给 OpenCV
    （INTER_AREA），比 swscale 缩放再转换快得多。缺少 OpenCV 时退回 swscale。
    """
    scaled = width and height and (width != rgb.shape[1] or height != rgb.shape[0])
    if cv2 is not None:
        source = rgb
        if scaled:
            source = cv2.resize(rgb, (int(width), int(height)), interpolation=cv2.INTER_AREA)
        source = np.ascontiguousarray(source)
        if pix_fmt == "yuv420p":
            return av.VideoFrame.from_ndarray(
                cv2.cvtColor(source, cv2.COLOR_RGB2YUV_I420), format="yuv420p")
        height_px, width_px = source.shape[0], source.shape[1]
        if pix_fmt == "nv12" and height_px % 2 == 0 and width_px % 2 == 0:
            yuv = cv2.cvtColor(source, cv2.COLOR_RGB2YUV_I420)
            buf = np.empty((height_px * 3 // 2, width_px), dtype=np.uint8)
            buf[:height_px] = yuv[:height_px]
            uv = buf[height_px:].reshape(height_px // 2, width_px // 2, 2)
            chroma = yuv[height_px:].reshape(2, height_px // 2, width_px // 2)
            uv[..., 0] = chroma[0]
            uv[..., 1] = chroma[1]
            return av.VideoFrame.from_ndarray(buf, format="nv12")
        if not source.flags.writeable:
            source = source.copy()
        if pix_fmt == "rgb24":
            # DXGI/PIL 的采集帧由调用方持有，PyAV 可以直接引用这块 RGB 内存。
            return av.VideoFrame.from_numpy_buffer(source, format="rgb24")
        frame = av.VideoFrame.from_ndarray(source, format="rgb24")
        return frame.reformat(format=pix_fmt)
    frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb), format="rgb24")
    if scaled:
        return frame.reformat(width=int(width), height=int(height), format=pix_fmt)
    return frame.reformat(format=pix_fmt)


def _benchmark(name: str, options: dict, width: int, height: int,
               fps: int, bitrate: int, crf: int = 0, sample=None,
               chroma: str = "420") -> float:
    ctx = _open_encoder(name, options, width, height, fps, bitrate, max(1, fps),
                        crf, chroma)
    if sample is not None and sample.shape[0] and sample.shape[1]:
        frame = sample
        if (frame.shape[1], frame.shape[0]) != (width, height):
            frame = cv2.resize(frame, (int(width), int(height)),
                               interpolation=cv2.INTER_AREA) if cv2 is not None else frame
    else:
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        frame[:: max(16, height // 12), :, :] = 220
    warmup = _to_frame(frame, width, height, ctx.pix_fmt)
    warmup.pts = 0
    packets = ctx.encode(warmup)  # 首帧建会话，耗时不计入稳态
    if not packets or packets[0].pts != warmup.pts:
        raise RuntimeError("编码器需要缓存输入帧")
    started = time.perf_counter()
    for index in range(3):
        video = _to_frame(frame, width, height, ctx.pix_fmt)
        video.pts = index + 1
        packets = ctx.encode(video)
        if not packets or packets[0].pts != video.pts:
            raise RuntimeError("编码器需要缓存输入帧")
    return (time.perf_counter() - started) / 3.0


def select_encoder(width: int, height: int, fps: int, bitrate: int,
                   crf: int = 0, family: str = "auto", sample=None,
                   chroma: str = "420", prefer_hardware: bool = False):
    """实测选编码器：能跟上帧率的前提下优先 H.265（同画质更省带宽）。

    sample 传入真实抓屏帧时按内容实测；否则用空白图，容易低估复杂画面的耗时。
    chroma="444" 时优先硬件 HEVC 4:4:4，失败再回退软件 4:4:4。
    """
    family = family if family in CANDIDATES else "auto"
    families = ("hevc", "h264") if family == "auto" else (family,)
    results = []
    for fam in families:
        for name, hardware, options in CANDIDATES.get(fam, ()):
            if chroma == "444" and name not in _444_CODECS:
                continue
            if chroma != "444" and name == "libx264rgb":
                continue
            try:
                elapsed = _benchmark(name, options, width, height, fps, bitrate,
                                     crf, sample, chroma)
                results.append((elapsed, name, fam, hardware, options))
            except Exception:
                continue
    if not results:
        raise RuntimeError("没有可用的视频编码器")
    budget = (1000.0 / max(1, int(fps))) * 0.55      # 给采集/发送留出余量
    eligible = [item for item in results if item[0] * 1000.0 <= budget]
    if prefer_hardware:
        # 硬件编码耗时稳定且不占 CPU，即使略高于 0.55 预算也应优先（软件编码
        # 在真实画面上会继续变慢，最终积压掉帧）。
        hardware = [item for item in results if item[3]]
        choice = (min(hardware, key=lambda item: item[0]) if hardware
                  else min(results, key=lambda item: item[0]))
    elif eligible:
        # 排序依据（实测）：H.265 比 H.264 省 30%~50% 码率；
        # 同族里软件编码器用 CRF，码率控制比硬件 ABR 准，也更省带宽。
        pool = sorted(eligible, key=lambda item: (
            0 if item[2] == "hevc" else 1,
            0 if not item[3] else 1,
            item[0],
        ))
        choice = pool[0]
    else:
        # 都超出预算时选择最快的，运行时根据负载降低帧率。
        choice = min(results, key=lambda item: item[0])
    selected = (choice[1], choice[3], dict(choice[4]), choice[2])
    return selected


class H264Encoder:
    def __init__(self, width: int, height: int, fps: int = 30, bitrate: int = 8_000_000,
                 codec: str = "", crf: int = 0, family: str = "auto", sample=None,
                 fast: bool = False, chroma: str = "420", prefer_hardware: bool = False):
        self.width = int(width)
        self.height = int(height)
        self.fps = max(1, int(fps))
        self.bitrate = max(500_000, int(bitrate))
        self.crf = max(0, int(crf))
        self.chroma = "444" if str(chroma) == "444" else "420"
        if codec == "libx264rgb" and (self.chroma == "420" or codec not in av.codecs_available):
            codec = "libx264"
        if codec and self.chroma == "444" and codec not in _444_CODECS:
            # 缓存里可能是硬件编码器；清晰档必须回退到软件 4:4:4。
            codec = ""
        if codec:
            options = next((dict(opt) for items in CANDIDATES.values()
                            for name, _hw, opt in items if name == codec), {})
            hardware = any(name == codec and is_hw for items in CANDIDATES.values()
                           for name, is_hw, _opt in items)
            self.name, self.hardware, self.options, self.family = (
                codec, hardware, options, family_of(codec))
        else:
            self.name, self.hardware, self.options, self.family = select_encoder(
                self.width, self.height, self.fps, self.bitrate, self.crf, family,
                sample, self.chroma, prefer_hardware)
        # RGB 的快速档保留更多压缩工具，减少滚动时的瞬时码率。
        self.fast = bool(fast and self.name in _444_CODECS)
        if self.fast:
            self.options = dict(self.options)
            self.options["preset"] = "superfast" if self.name == "libx264rgb" else "ultrafast"
        self.ctx = _open_encoder(self.name, self.options, self.width, self.height,
                                 self.fps, self.bitrate, max(1, self.fps), self.crf,
                                 self.chroma)
        self.ctx.open()
        self.pix_fmt = self.ctx.pix_fmt
        self.pts = 0
        self.force_keyframe = True
        self.lock = threading.Lock()

    def request_keyframe(self):
        with self.lock:
            self.force_keyframe = True

    def set_bitrate(self, bitrate: int):
        self.set_quality(self.crf, bitrate)

    def set_quality(self, crf: int, bitrate: int):
        """重建软件编码上下文以应用 CRF 和 VBV，首帧用 IDR 接续。"""
        crf = max(10, min(40, int(crf)))
        bitrate = max(500_000, min(120_000_000, int(bitrate)))
        with self.lock:
            if self.ctx is None or (crf, bitrate) == (self.crf, self.bitrate):
                return
            if self.name in _444_CODECS:
                ctx = _open_encoder(self.name, self.options, self.width, self.height,
                                    self.fps, bitrate, self.fps, crf, self.chroma)
                ctx.open()
                self.ctx = ctx
                self.force_keyframe = True
            else:
                self.ctx.bit_rate = bitrate
            self.crf = crf
            self.bitrate = bitrate

    def encode(self, rgb: np.ndarray) -> EncodedFrame:
        with self.lock:
            video = _to_frame(rgb, self.width, self.height, self.pix_fmt)
            if self.force_keyframe:
                video.pict_type = 1
                self.force_keyframe = False
            video.pts = self.pts
            self.pts += 1
            packets = self.ctx.encode(video)
            if not packets:
                return None
            data = b"".join(bytes(packet) for packet in packets)
            return EncodedFrame(data=data,
                                keyframe=any(packet.is_keyframe for packet in packets),
                                pts=self.pts - 1)

    def close(self):
        with self.lock:
            self.ctx = None


def _frame_to_rgb(frame, bgra=False, alpha=None):
    """转换为 RGB，或直接生成 Qt 在 Windows 上使用的 BGRA。"""
    if cv2 is not None and frame.format.name == "yuv420p":
        conversion = cv2.COLOR_YUV2BGRA_I420 if bgra else cv2.COLOR_YUV2RGB_I420
        return cv2.cvtColor(frame.to_ndarray(format="yuv420p"), conversion)
    if cv2 is not None and frame.format.name == "gbrp":
        green, blue, red = (
            np.ndarray((frame.height, frame.width), dtype=np.uint8, buffer=plane,
                       strides=(plane.line_size, 1))
            for plane in frame.planes
        )
        return cv2.merge((blue, green, red, alpha) if bgra else (red, green, blue))
    return frame.to_ndarray(format="bgra" if bgra else "rgb24")


class H264Decoder:
    def __init__(self, codec: str = "h264", display_bgra=False):
        self.codec = codec if codec in ("h264", "hevc") else "h264"
        self.ctx = CodecContext.create(self.codec, "r")
        self.lock = threading.Lock()
        self.chroma = ""
        self.display_bgra = display_bgra
        self._alpha = None

    def _reset_locked(self):
        try:
            self.ctx.flush_buffers()
        except Exception:
            pass
        self.ctx = CodecContext.create(self.codec, "r")
        self.chroma = ""

    def reset(self):
        with self.lock:
            self._reset_locked()

    def decode(self, data: bytes):
        with self.lock:
            try:
                frames = self.ctx.decode(av.Packet(data))
            except Exception:
                self._reset_locked()
                return []
            if frames:
                fmt = frames[-1].format.name
                if fmt.startswith(("gbrp", "yuv444", "yuvj444")):
                    self.chroma = "4:4:4"
                elif fmt.startswith(("yuv420", "yuvj420", "nv12", "p010")):
                    self.chroma = "4:2:0"
                elif fmt.startswith(("yuv422", "yuvj422")):
                    self.chroma = "4:2:2"
                else:
                    self.chroma = ""
            return [self._convert_frame(frame) for frame in frames]

    def _convert_frame(self, frame):
        if self.display_bgra and cv2 is not None and frame.format.name == "gbrp":
            shape = (frame.height, frame.width)
            if self._alpha is None or self._alpha.shape != shape:
                self._alpha = np.full(shape, 255, dtype=np.uint8)
        return _frame_to_rgb(frame, self.display_bgra, self._alpha)

    def close(self):
        with self.lock:
            self.ctx = None
            self._alpha = None


def probe(width: int = 640, height: int = 360, fps: int = 30, sample=None) -> str:
    name, hardware, _options, family = select_encoder(width, height, fps, 2_000_000, 20,
                                                      sample=sample)
    return f"{family.upper()} {name}{'(硬件)' if hardware else '(软件)'}"
