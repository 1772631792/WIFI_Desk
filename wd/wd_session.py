"""被控端监听与主控端会话：认证、混合传输、输入与遥测。"""
import ipaddress
import json
import os
import secrets
import select
import socket
import struct
import threading
import time
import zlib

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter

from . import wd_clipboard, wd_config, wd_crypto, wd_input
from .wd_discovery import is_lan_ip
from .wd_diagnostics import InputWorker
from .wd_protocol import MEDIA_DIRECT, MessageSender, recv_msg, send_msg

AUTH_WAIT_SECONDS = 60
HEARTBEAT_INTERVAL = 1.0
RESUME_TTL = 120.0
TILES_PER_MESSAGE = 128  # 留在现有协议的 8 KiB 消息头限制内
MEDIA_GRACE = 5.0        # 首帧送达前允许的协商时间
MEDIA_ACK_TIMEOUT = 3.0  # 超过该时长没有媒体确认就回退图块
MEDIA_ACTIVE_GAP = 1.5  # 静止后重新开始发送时，给媒体确认一个完整的观察周期
INPUT_CAPTURE_WINDOW = 0.080
INPUT_CAPTURE_INTERVAL = 1.0 / 60
# 仅混合档在连续静止后恢复无损图块。
REFINE_IDLE = 0.45
CURSOR_INTERVAL = 0.008   # 指针位置查询间隔（约 125Hz，只发变化）
# 无损档的静止/运动切换阈值（按变化面积占比）：大范围变化交给视频保帧率，
# 回落后补一张无损全帧把文字重新变实。
HYBRID_MOTION = 0.45
FILE_CHUNK_SIZE = 128 * 1024
FILE_WINDOW = 2 * 1024 * 1024    # 发送队列最多积压 2MB，避免大文件把内存顶爆
FILE_MAX_BYTES = 8 * 1024 ** 3
_FINE_TIMER = False


def resolve_server_fingerprint(expected: str, server_pem: str,
                               allow_tofu: bool = False):
    """校验服务端证书指纹；P2P 手动端点首次连接允许 TOFU。

    返回 (指纹, 是否首次记录)。发现设备永远带指纹，走严格校验；只有用户
    手动添加的 P2P/局域网端点才允许空指纹。
    """
    if not server_pem:
        raise ValueError("服务端证书缺失")
    actual = wd_crypto.fingerprint(server_pem)
    expected = str(expected or "").strip().lower()
    if expected:
        if actual != expected:
            raise ValueError("服务端身份与发现/配置信息不一致，已中止")
        return actual, False
    if not allow_tofu:
        raise ValueError("发现信息缺少服务端指纹")
    return actual, True


def enable_fine_timer() -> bool:
    """Windows 默认 15.6ms 定时器粒度会让 30/60 FPS 的睡眠节拍失真。"""
    global _FINE_TIMER
    if _FINE_TIMER or os.name != "nt":
        return _FINE_TIMER
    try:
        import ctypes
        _FINE_TIMER = ctypes.windll.winmm.timeBeginPeriod(1) == 0
    except Exception:
        _FINE_TIMER = False
    return _FINE_TIMER


def _capture():
    """按需加载采集模块，避免启动时加载 cv2/numpy/PIL。"""
    from . import wd_capture
    return wd_capture


def _cursor_image(payload):
    image = QImage.fromData(payload)
    if image.isNull():
        return None
    if image.hasAlphaChannel():
        alpha = image.convertToFormat(QImage.Format_Alpha8)
        if not any(max(alpha.constScanLine(row)[:alpha.width()]) >= 32
                   for row in range(alpha.height())):
            return None
    return image


def _tune_tcp(sock):
    """关掉 Nagle：键鼠是高频小包，攒包会让远端操作明显发涩。"""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


class ServerSession(QObject):
    auth_required = Signal(dict)
    session_started = Signal(dict)
    session_ended = Signal(str)
    stats = Signal(dict)
    log = Signal(str)
    _clipboard_requested = Signal(object)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.running = False
        self.listener = None
        self.active = None
        self.pending = {}
        self.lock = threading.Lock()
        self.resume_tokens = {}
        self._clipboard_requested.connect(self._run_clipboard_request, Qt.QueuedConnection)

    def _run_clipboard_request(self, request):
        call, done, result = request
        if done.is_set():
            return
        try:
            result.append(call())
        except Exception as exc:
            result.append(exc)
        finally:
            done.set()

    def clipboard_call(self, call):
        done = threading.Event()
        result = []
        self._clipboard_requested.emit((call, done, result))
        if not done.wait(1.0):
            done.set()
            raise ValueError("本机剪贴板暂时不可用")
        value = result[0]
        if isinstance(value, Exception):
            raise value
        return value

    def start(self):
        if self.running:
            return
        enable_fine_timer()
        self.running = True
        port = int(self.config.get("service_port", 47382))
        dualstack = socket.has_dualstack_ipv6()
        try:
            sock = socket.create_server(
                ("::", port) if dualstack else ("0.0.0.0", port),
                family=socket.AF_INET6 if dualstack else socket.AF_INET,
                backlog=4, dualstack_ipv6=dualstack,
            )
        except OSError as exc:
            self.running = False
            self.log.emit(f"远控监听端口不可用：{exc}")
            return
        sock.settimeout(0.4)
        self.listener = sock
        threading.Thread(target=self._accept_loop, daemon=True, name="wd-accept").start()
        self.log.emit("被控监听已启动")

    def stop(self):
        self.running = False
        if self.listener:
            try:
                self.listener.close()
            except OSError:
                pass
        if self.active:
            self.active.stop()
        self.listener = None

    def _accept_loop(self):
        while self.running and self.listener:
            try:
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self.active and self.active.alive:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            if len(addr) == 4:
                mapped = ipaddress.IPv6Address(addr[0]).ipv4_mapped
                if mapped:
                    addr = (str(mapped), addr[1])
            handler = ClientHandler(self, conn, addr)
            with self.lock:
                self.active = handler
            threading.Thread(target=handler.run, daemon=True, name="wd-client-handler").start()

    def resolve_auth(self, token: str, approve: bool, auto: bool = False):
        pending = self.pending.get(token)
        if pending:
            pending["approved"] = bool(approve)
            pending["auto"] = bool(auto)
            pending["event"].set()

    def issue_resume(self, device_id: str, fingerprint: str) -> str:
        """签发短时重连凭据，避免 Wi-Fi 抖动后每次都要人工授权。"""
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.lock:
            for key, entry in list(self.resume_tokens.items()):
                if entry["expires"] <= now:
                    self.resume_tokens.pop(key, None)
            self.resume_tokens[token] = {
                "id": device_id, "fp": fingerprint, "expires": now + RESUME_TTL,
            }
        return token

    def check_resume(self, token: str, device_id: str, fingerprint: str) -> bool:
        if not token:
            return False
        with self.lock:
            entry = self.resume_tokens.get(token)
            if not entry:
                return False
            now = time.monotonic()
            if entry["expires"] <= now or entry["id"] != device_id or entry["fp"] != fingerprint:
                self.resume_tokens.pop(token, None)
                return False
            entry["expires"] = now + RESUME_TTL
            return True

    def revoke_resume(self, token: str):
        if token:
            with self.lock:
                self.resume_tokens.pop(token, None)

    def unregister(self, handler):
        with self.lock:
            if self.active is handler:
                self.active = None


def _pack_tiles(messages):
    """把一帧图块/JPEG 消息打包成一个 UDP 载荷。"""
    parts = [struct.pack(">H", len(messages))]
    for typ, payload, meta in messages:
        blob = json.dumps(meta, ensure_ascii=False).encode("utf-8")
        kind = 0 if typ == "FRAME_TILES" else 1
        parts.append(struct.pack(">BII", kind, len(blob), len(payload)))
        parts.append(blob)
        parts.append(payload)
    return b"".join(parts)


class ClientHandler:
    def __init__(self, server: ServerSession, conn, addr):
        self.server = server
        self.raw_conn = conn
        self.addr = addr
        self.sock = None
        self.alive = True
        self.send_lock = threading.Lock()
        self.sender = None
        self.heartbeat_thread = None
        quality = _capture().normalize_preset(server.config.get("quality", "latency"))
        if quality not in _capture().PRESETS:
            quality = "latency"
        self.quality = quality
        # 混合档走图块通道；视频通道保留但不发帧，切回其它档位能立刻恢复。
        self.tile_mode = bool(_capture().PRESETS[quality].get("hybrid", False))
        self.hybrid_video = False
        self.capture = _capture().ScreenCapture(quality)
        self.qos = _capture().AdaptiveQuality(quality)
        self.capture.params = self.qos.params
        self.capture_lock = threading.Lock()
        self._black_notified = False
        self._input_blocked_at = 0.0
        self.clipboard_v2 = False
        self._copy_sequence = 0
        self.resume_token = ""
        self.peer_rtt = 0.0
        self.peer_rtt_at = 0.0
        self._sampled_rtt_at = 0.0
        self.epoch = 1
        self.seq = 0
        self.frames = 0
        self.bytes_frame = 0
        self.last_dropped = 0
        self.last_stat = time.monotonic()
        self.mode = "TILE"
        self._backend_logged = False
        self.media_tx = None
        self.media_ok = False
        self.media_epoch = 1
        self.media_started = 0.0
        self.media_acked = 0.0
        self.media_acked_once = False
        self.media_last_send = 0.0
        self.media_progress = 0.0
        self.media_frame_id = 0
        self.encoder = None
        self._encoder_preset = None
        self.codec_name = ""
        self.force_codec = ""
        self.family = "h264"
        self._uploads = {}
        self.transfer_active = False
        self._last_tiles = 0
        # 采集线程与发送线程之间的单帧交接（覆盖式，永远只保留最新一帧）
        self.frame_lock = threading.Lock()
        self._grab_frame = None
        self._grab_serial = 0
        self._grab_returned = self._grab_updated = 0
        self._cursor_sample = None
        self._cursor_changes = 0
        self._grab_black = False
        self._grab_backend = ""
        self._grab_backend_error = ""
        self._frame_ready = threading.Event()
        self._remote_input = None
        self._capture_wake = threading.Event()
        self._refresh = threading.Event()
        self.media_lost = 0
        self.media_err = 0
        self.media_frames = 0
        self._media_bad_last = 0
        self._media_frames_last = 0
        # 编码吃力时优先降帧率而不是降分辨率：糊了比掉几帧更难受。
        self.fps_cap = 0        # 0 = 跟随预设，运行时按实测负载下调
        self.encode_fast = False
        self.enc_ema = 0.0
        self.send_ema = 0.0
        self.grab_ema = 0.0
        self._stream_preset = None
        self._slow_streak = 0
        self._fast_streak = 0
        self._last_active_at = 0.0
        # 切档时后台预建编码器：旧编码器继续出画，新编码器就绪后无缝切换。
        self._pending_encoder = None
        self._pending_preset = ""
        self._encoder_lock = threading.Lock()
        self._building_encoder = False

    def stop(self):
        self.alive = False
        if self.sender:
            self.sender.stop()
        self._release_media()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _on_send_error(self, exc):
        self.server.log.emit(f"被控发送失败：{type(exc).__name__}: {exc}")
        self.alive = False

    def _send(self, typ, payload=b"", video=False, priority=False, **meta):
        if not self.alive or not self.sock:
            return False
        if self.sender:
            return self.sender.send(typ, payload, video=video, priority=priority, **meta)
        with self.send_lock:
            try:
                send_msg(self.sock, typ, payload, **meta)
                return True
            except OSError as exc:
                self._on_send_error(exc)
                return False

    def _heartbeat_loop(self):
        previous, serial = time.monotonic(), self._grab_serial
        moves = changes = direct = attempts = 0
        while self.alive:
            time.sleep(HEARTBEAT_INTERVAL)
            if self.alive:
                now = time.monotonic()
                current = self._grab_serial
                worker = self._remote_input
                diag = worker.sample() if worker else {}
                def age(stamp):
                    return max(0, round((now - stamp) * 1000)) if stamp else None
                cursor = self._cursor_sample
                received, observed = diag.get("moves", 0), self._cursor_changes
                if worker:
                    count = worker.state.direct_count
                    total = worker.state.direct_attempts
                    diag.update(target=worker.state.target, direct=count - direct,
                                attempts=total - attempts, direct_error=worker.state.direct_error)
                    attempts = total
                    direct = count
                diag.update(moves=received - moves, changed=observed - changes,
                            probe=self.capture.probe_status)
                moves, changes = received, observed
                diag.update(fps=round((current - serial) / (now - previous), 1),
                            backend=self._grab_backend, capture=age(self._grab_returned),
                            frame=age(self._grab_updated),
                            cursor=cursor[0] if cursor else None,
                            cursor_age=age(cursor[1]) if cursor else None)
                previous, serial = now, current
                self._send("PING", t=now, priority=True, diag=diag)

    def _apply_preset(self, preset: str) -> bool:
        preset = _capture().normalize_preset(preset)
        if preset not in _capture().PRESETS:
            return False
        if preset != self.quality:
            self.force_codec = ""
        self.quality = preset
        self.capture.set_preset(preset)
        self.qos.set_preset(preset)
        self.capture.params = self.qos.params
        self._refresh.set()
        self._frame_ready.set()
        want_tiles = bool(self.capture.params.get("hybrid", False))
        if want_tiles:
            # 切到混合档：停发视频帧，图块通道先补一张完整画面。
            # 视频通道不拆，切回其它档位能立刻恢复，不用重新协商。
            self.tile_mode = True
            self.hybrid_video = False
        elif not want_tiles and self.tile_mode:
            self.tile_mode = False
            self.hybrid_video = False
            self._on_key_request()
        return True

    def _release_media(self):
        tx, self.media_tx = self.media_tx, None
        if tx:
            try:
                tx.close()
            except OSError:
                pass
        encoder, self.encoder = self.encoder, None
        if encoder:
            try:
                encoder.close()
            except Exception:
                pass
        self.media_ok = False
        self.codec_name = ""
        self.enc_ema = 0.0
        self.send_ema = 0.0
        self._slow_streak = self._fast_streak = 0
        self._media_frames_last = self.media_frames
        self._media_bad_last = self.media_lost + self.media_err

    def _media_off(self, reason: str):
        was_on = self.media_ok or self.media_tx is not None
        self._release_media()
        if not was_on:
            return
        with self.capture_lock:
            self.capture.prev = None
            self.hybrid_video = False
        self._refresh.set()
        self._frame_ready.set()
        if self.alive:
            self._send("MEDIA_OFF", reason=reason, priority=True)
            self.server.log.emit(f"已回退图块通道：{reason}")

    def _media_alive(self) -> bool:
        tx = self.media_tx
        if not self.media_ok or not tx:
            return False
        now = time.monotonic()
        if not tx.sent_frames:
            return True
        if not self.media_acked_once:
            if now - self.media_started > MEDIA_GRACE:
                self._media_off("对端未收到视频首帧")
                return False
            return True
        if now - self.media_acked > MEDIA_ACK_TIMEOUT:
            self._media_off("视频通道超时无确认")
            return False
        if (now - self.media_last_send <= MEDIA_ACTIVE_GAP
                and now - self.media_progress > MEDIA_ACK_TIMEOUT):
            self._media_off("对端持续未收到新视频帧")
            return False
        return True

    def _encode_size(self, width: int, height: int):
        """按档位限制编码尺寸，4:2:0 的宽高需要为偶数。"""
        max_w = int(self.qos.params.get("max_width", 0) or 0)
        max_h = int(self.qos.params.get("max_height", 0) or 0)
        scale = min(1.0, max_w / width, max_h / height) if max_w and max_h else 1.0
        align = 1 if self.qos.params.get("chroma") == "444" else 2
        return (max(align, int(width * scale) // align * align),
                max(align, int(height * scale) // align * align))

    def _start_media(self, peer_port: int, size, sample=None, direct=False) -> dict:
        """在已认证的 TLS 信道上协商 UDP 视频及其一次性密钥。"""
        if int(peer_port) <= 0:
            return {}
        tx = None
        try:
            from . import wd_codec, wd_media
            key = secrets.token_bytes(16)
            prefix = secrets.token_bytes(4)
            self.media_epoch = secrets.randbelow(0x7FFFFFFF) + 1
            tx = wd_media.MediaTx(self.addr[0], int(peer_port), key, prefix,
                                  self.media_epoch,
                                  bitrate=int(self.qos.params.get("bitrate", 8_000_000)),
                                  scope_id=self.addr[3] if len(self.addr) == 4 else 0,
                                  direct=direct)
            tx.start_control(self._on_key_request, self._on_udp_input)
            # 编码器在握手阶段就建好：既能把编码格式告诉主控端，也省掉首帧的选型延迟。
            fps = max(1, int(self.qos.base["fps"]))
            bitrate = int(self.qos.params["bitrate"])
            crf = int(self.qos.params.get("crf", 20))
            chroma = str(self.qos.params.get("chroma", "420"))
            codec_hint = str(self.qos.params.get("codec", "") or "")
            prefer_hardware = bool(self.qos.params.get("prefer_hardware"))
            fast = bool(self.qos.params.get("fast"))
            ew, eh = self._encode_size(size[1], size[0])
            family = str(self.server.config.get("codec", "auto") or "auto").lower()
            # 选型要逐个实测编码器，QSV 光建会话就要 0.8~0.9 秒，全跑一遍 2 秒多。
            # 记住上次选中的编码器，重连直接用它，避免每次连上都先卡两秒。
            cache_key = "encoder_latency" if prefer_hardware else "encoder"
            cached = codec_hint or str(self.server.config.get(cache_key, "") or "")
            encoder = None
            if cached and (codec_hint or family == "auto" or wd_codec.family_of(cached) == family):
                try:
                    encoder = wd_codec.H264Encoder(ew, eh, fps, bitrate, crf=crf,
                                                   codec=cached, family=family,
                                                   chroma=chroma, fast=fast)
                except Exception:
                    encoder = None
                    if not codec_hint:
                        self.server.config.set(cache_key, "")
            if encoder is None:
                encoder = wd_codec.H264Encoder(ew, eh, fps, bitrate, crf=crf,
                                               family=family, sample=sample,
                                               chroma=chroma, fast=fast,
                                               prefer_hardware=prefer_hardware)
                if not codec_hint:
                    self.server.config.set(cache_key, encoder.name)
            self.encoder = encoder
            self._encoder_preset = self.quality
            self.family = encoder.family
            chroma_label = "·4:4:4" if encoder.chroma == "444" else ""
            self.codec_name = (f"{encoder.name}{'(硬件)' if encoder.hardware else '(软件)'}"
                               f"{chroma_label}")
            self.server.log.emit(f"视频编码：{self.codec_name} {ew}x{eh}@{fps}（{encoder.family}）")
        except Exception as exc:
            if tx is not None:
                tx.close()
            self.server.log.emit(f"视频通道启动失败：{type(exc).__name__}: {exc}")
            return {}
        self.media_tx = tx
        self.media_ok = True
        self.media_started = time.monotonic()
        self.media_acked = 0.0
        self.media_acked_once = False
        self.media_last_send = 0.0
        self.media_progress = self.media_started
        return {"port": tx.local_port, "input_port": tx.local_port,
                "key": key.hex(), "nonce": prefix.hex(),
                "epoch": self.media_epoch, "codec": self.family,
                "mode": MEDIA_DIRECT if direct else "aes-gcm"}

    def _on_key_request(self):
        encoder = self.encoder
        if encoder:
            encoder.request_keyframe()
            self._refresh.set()
            self._frame_ready.set()

    def _on_udp_input(self, blob):
        """媒体线程收到明文 UDP 输入后立即注入，绕开 TCP 控制通道的排队。"""
        remote_input = self._remote_input
        if remote_input is None:
            return
        try:
            event = wd_input.decode_event(blob)
        except Exception:
            return
        if event:
            try:
                remote_input.submit(event)
            except Exception:
                pass

    def _reply_clipboard(self, after_copy=False, sequence=0):
        if self.clipboard_v2:
            try:
                if after_copy:
                    for _ in range(10):
                        time.sleep(0.04)
                        if not sequence or wd_clipboard.sequence_number() != sequence:
                            break
                    else:
                        return
                content = self.server.clipboard_call(wd_clipboard.read_content)
                if content:
                    kind, data = wd_clipboard.encode_content(content)
                    self._send("CLIP_CONTENT", data, priority=True, kind=kind)
            except (OSError, ValueError) as exc:
                self.server.log.emit(f"剪贴板发送失败：{exc}")
            return
        # 对端按下 Ctrl+C 后，被控端的应用程序写入剪贴板是异步的：分几次重读。
        text = ""
        for delay in (0.06, 0.08, 0.12, 0.2):
            time.sleep(delay)
            try:
                text = wd_clipboard.get_text()
            except Exception:
                text = ""
            if text:
                break
        if text:
            self._send("CLIP_TEXT", text.encode("utf-8"), priority=True)

    def _make_encoder(self, ew, eh, fps, bitrate, crf, chroma,
                      codec_hint, prefer_hardware, fast, sample):
        """创建编码器；硬件不可用时回退软件。可在发送线程或后台预建线程调用。"""
        from . import wd_codec
        cached = ""
        if prefer_hardware:
            cached = str(self.server.config.get("encoder_latency", "") or "")
        family = str(self.server.config.get("codec", "auto") or "auto").lower()
        options = dict(crf=crf, family=family, fast=fast, chroma=chroma,
                       sample=sample, prefer_hardware=prefer_hardware)
        try:
            encoder = wd_codec.H264Encoder(ew, eh, fps, bitrate,
                                           codec=codec_hint or cached, **options)
        except Exception:
            if not prefer_hardware or codec_hint or not cached:
                raise
            encoder = wd_codec.H264Encoder(ew, eh, fps, bitrate, codec="libx264", **options)
            cached = ""
        if prefer_hardware and not codec_hint and not cached:
            self.server.config.set("encoder_latency", encoder.name)
        return encoder

    def _start_encoder_build(self, ew, eh, fps, bitrate, crf, chroma,
                             codec_hint, prefer_hardware, fast, preset, sample):
        """后台预建新编码器；旧编码器继续出画，建好后由发送线程无缝切换。"""
        if self._building_encoder:
            return
        self._building_encoder = True

        def worker():
            try:
                encoder = self._make_encoder(ew, eh, fps, bitrate, crf, chroma,
                                             codec_hint, prefer_hardware, fast, sample)
            except Exception as exc:
                self.server.log.emit(f"预建编码器失败：{type(exc).__name__}: {exc}")
                return
            finally:
                self._building_encoder = False
            with self._encoder_lock:
                old = self._pending_encoder
                self._pending_encoder = encoder
                self._pending_preset = preset
            if old:
                try:
                    old.close()
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True, name="wd-enc-build").start()

    def _send_video(self, screen, cur) -> bool:
        with self.capture_lock:
            preset = self.quality
            fps = max(1, int(self.qos.base["fps"]))
            bitrate = int(self.qos.params["bitrate"])
            crf = int(self.qos.params.get("crf", 20))
            chroma = str(self.qos.params.get("chroma", "420"))
            codec_hint = str(self.qos.params.get("codec", "") or "")
            prefer_hardware = bool(self.qos.params.get("prefer_hardware"))
            fast = self.encode_fast or bool(self.qos.params.get("fast"))
            ew, eh = self._encode_size(cur.shape[1], cur.shape[0])
        codec_hint = codec_hint or self.force_codec
        try:
            # 后台建好的新编码器就绪后无缝切换，旧编码器在切换前继续出画。
            with self._encoder_lock:
                pending = self._pending_encoder
                pending_preset = self._pending_preset
                if pending is not None:
                    self._pending_encoder = None
            if pending is not None:
                old = self.encoder
                previous = self.family
                self.encoder = pending
                self._encoder_preset = pending_preset
                self.family = pending.family
                if old:
                    try:
                        old.close()
                    except Exception:
                        pass
                if pending.family != previous:
                    self._send("MEDIA_CODEC", codec=pending.family, priority=True)
                chroma_label = "·4:4:4" if pending.chroma == "444" else ""
                self.codec_name = (f"{pending.name}"
                                   f"{'(硬件)' if pending.hardware else '(软件)'}"
                                   f"{chroma_label}")
                self.server.log.emit(
                    f"视频编码：{self.codec_name} {pending.width}x{pending.height}"
                    f"@{self._effective_fps()}")
            stale = (self.encoder is None
                     or self._encoder_preset != preset
                     or self.encoder.width != ew
                     or self.encoder.height != eh
                     or self.encoder.fps != fps
                     or self.encoder.chroma != chroma
                     or (not self.encoder.hardware and self.encoder.fast != fast))
            if stale:
                if self.encoder is not None:
                    # 有旧编码器：后台建新编码器，旧编码器继续出画，建好后无缝切换。
                    self._start_encoder_build(ew, eh, fps, bitrate, crf, chroma,
                                              codec_hint, prefer_hardware, fast, preset, cur)
                else:
                    # 首次连接没有旧画面可保留，同步建。
                    previous = self.family
                    encoder = self._make_encoder(ew, eh, fps, bitrate, crf, chroma,
                                                 codec_hint, prefer_hardware, fast, cur)
                    self.encoder = encoder
                    self._encoder_preset = preset
                    self.family = encoder.family
                    if encoder.family != previous:
                        self._send("MEDIA_CODEC", codec=encoder.family, priority=True)
                    chroma_label = "·4:4:4" if encoder.chroma == "444" else ""
                    self.codec_name = (f"{encoder.name}"
                                       f"{'(硬件)' if encoder.hardware else '(软件)'}"
                                       f"{chroma_label}")
                    self.server.log.emit(
                        f"视频编码：{self.codec_name} {ew}x{eh}@{self._effective_fps()}")
            encoder = self.encoder
            if encoder is None:
                return True
            # 后台预建期间不要动旧编码器，避免它被重建造成卡顿。
            if not (self._building_encoder or self._pending_encoder is not None):
                if abs(bitrate - encoder.bitrate) > max(300_000, encoder.bitrate * 0.12):
                    encoder.set_quality(crf, bitrate)
                elif abs(crf - encoder.crf) >= 2:
                    encoder.set_quality(crf, bitrate)
            started = time.perf_counter()
            encoded = encoder.encode(cur)
            if encoded is None:
                raise RuntimeError("编码器仍在缓存画面")
            spent = (time.perf_counter() - started) * 1000.0
            self.enc_ema = spent if self.enc_ema <= 0 else self.enc_ema * 0.8 + spent * 0.2
        except Exception as exc:
            encoder = self.encoder
            if encoder is not None and encoder.hardware and self.force_codec != "libx264":
                # 硬件编码在驱动/会话层面出错时自动退回软件编码，不必整条通道降级。
                self.force_codec = "libx264"
                self.encoder = None
                try:
                    encoder.close()
                except Exception:
                    pass
                self.server.log.emit(f"硬件编码异常，改用软件编码：{exc}")
                self._refresh.set()
                self._frame_ready.set()
                return True
            self._media_off(f"编码失败：{type(exc).__name__}: {exc}")
            return True
        self.media_frame_id = (self.media_frame_id + 1) & 0xFFFFFFFF
        tx = self.media_tx
        if tx is None:
            return True
        try:
            now = time.monotonic()
            if not tx.sent_frames:
                self.media_started = now
            if now - self.media_last_send > MEDIA_ACTIVE_GAP:
                self.media_progress = now
            self.media_last_send = now
            started = time.perf_counter()
            tx.send(encoded.data, keyframe=encoded.keyframe,
                    frame_id=self.media_frame_id,
                    cursor=getattr(screen, "cursor_visible", True))
        except (OSError, ValueError) as exc:
            self._media_off(f"视频发送失败：{exc}")
            return True
        spent = (time.perf_counter() - started) * 1000.0
        self.send_ema = spent if self.send_ema <= 0 else self.send_ema * 0.8 + spent * 0.2
        encoder = self.encoder
        if encoder is not None:
            self.mode = f"H.{265 if encoder.family == 'hevc' else 264}·{encoder.name}"
        self.frames += 1
        self.bytes_frame += len(encoded.data)
        return True

    def _send_tiles(self, screen, cur, jpeg_active: bool):
        want_video = False
        with self.capture_lock:
            params = screen.params
            if not self.media_ok and params.get("max_width"):
                cur = screen.resize(cur, self._encode_size(cur.shape[1], cur.shape[0]))
            full_frame = screen.prev is None or screen.prev.shape != cur.shape
            if self.tile_mode and self.media_ok and self.hybrid_video and not full_frame:
                return True, jpeg_active, True
            tiles, ratio = screen.diff(cur)
            force_full = False
            if self.tile_mode and self.media_ok and not full_frame and ratio >= HYBRID_MOTION:
                self.hybrid_video = True
                if self.encoder:
                    self.encoder.request_keyframe()
                want_video = True
            # 强制整帧时（从视频切回无损）不要用 JPEG，否则刚变实的文字又被压一遍。
            use_jpeg = (not full_frame and not force_full
                        and ratio >= params["dynamic_ratio"])
            if jpeg_active and not use_jpeg and not full_frame:
                # 还原 JPEG 压过、但最近没有变化的像素。
                tiles = screen.snapshot(cur)
                force_full = True
        if want_video:
            return True, jpeg_active, True
        self._last_tiles = len(tiles)
        if not tiles:
            return True, jpeg_active, False
        messages = []
        if use_jpeg:
            jpeg = screen.encode_jpeg(cur, params["quality"], params["full_chroma"])
            self.seq = (self.seq + 1) & 0xFFFFFFFF
            messages.append(("FRAME_JPEG", jpeg, {
                "w": cur.shape[1], "h": cur.shape[0], "epoch": self.epoch,
                "after_media": self.media_frame_id,
                "seq": self.seq, "mode": "JPEG兼容",
                "qos": round(self.qos.level, 2), "qf": int(self.qos.params["quality"]),
            }))
            self.mode = "JPEG兼容"
            size = len(jpeg)
        else:
            size = 0
            for start in range(0, len(tiles), TILES_PER_MESSAGE):
                meta, blob = screen.pack_tiles(cur, tiles[start:start + TILES_PER_MESSAGE])
                self.seq = (self.seq + 1) & 0xFFFFFFFF
                messages.append(("FRAME_TILES", blob, {
                    "tiles": meta, "w": cur.shape[1], "h": cur.shape[0],
                    "after_media": self.media_frame_id,
                    "epoch": self.epoch, "seq": self.seq, "mode": "TILE无损",
                    "full": bool(full_frame or force_full),
                    "qos": round(self.qos.level, 2), "qf": int(self.qos.params["quality"]),
                }))
                size += len(blob)
            self.mode = "TILE无损"
        # 媒体通道已建立时图块也走明文 UDP；否则回退 TCP。
        if self.media_ok and self.media_tx is not None:
            frame_id = (self.media_frame_id + 1) & 0xFFFFFFFF
            self.media_frame_id = frame_id
            bundle = _pack_tiles(messages)
            try:
                self.media_tx.send(bundle, tiles=True, frame_id=frame_id,
                                   cursor=getattr(screen, "cursor_visible", True))
            except (OSError, ValueError):
                return False, jpeg_active, False
            self.frames += 1
            self.bytes_frame += len(bundle)
            return True, use_jpeg, False
        # 整帧作为一个批次入队：队里已有未发完的旧帧时直接丢弃旧帧。
        if not self.sender or not self.sender.send_batch(messages, video=True):
            return False, jpeg_active, False
        self.frames += 1
        self.bytes_frame += size
        return True, use_jpeg, False

    def _publish_stats(self, now: float):
        elapsed = now - self.last_stat
        if elapsed > 2.0:
            # 启动阶段要探测编码器、初始化采集，这一窗口的耗时/队列不能代表稳态。
            self.frames = 0
            self.bytes_frame = 0
            self.last_stat = now
            return
        dropped_total = self.sender.dropped_frames if self.sender else 0
        dropped_delta = max(0, dropped_total - self.last_dropped)
        self.last_dropped = dropped_total
        pending = self.sender.pending_frames() if self.sender else 0
        loss = None
        if self.media_ok and (not self.tile_mode or self.hybrid_video):
            bad_total = self.media_lost + self.media_err
            lost_delta = max(0, bad_total - self._media_bad_last)
            self._media_bad_last = bad_total
            frame_delta = max(0, self.media_frames - self._media_frames_last)
            self._media_frames_last = self.media_frames
            seen = frame_delta + lost_delta
            # 媒体模式用丢失率而不是绝对丢包数：WiFi 偶发丢一帧不该把整条通道降级。
            loss = (lost_delta / seen) if seen else 0.0
            dropped_delta = lost_delta
            pending = 0
        with self.capture_lock:
            rtt_at = self.peer_rtt_at
            rtt = self.peer_rtt if rtt_at != self._sampled_rtt_at else 0.0
            self._sampled_rtt_at = rtt_at
            self.qos.observe(rtt, pending=pending, dropped=dropped_delta, loss=loss,
                             active=bool(self.frames or pending or dropped_delta))
            target = int(self.qos.params["bitrate"])
        if (self.frames > 1 and self.media_ok and self.encoder is not None and self.enc_ema > 0
                and (not self.tile_mode or self.hybrid_video)):
            base_fps = max(15, int(self.qos.params.get("fps", 30)))
            budget = 1000.0 / self._effective_fps()
            load = max(self.enc_ema + self.send_ema, self.grab_ema)
            if load > budget * 0.9:
                self._slow_streak += 1
                self._fast_streak = 0
            elif load < budget * 0.45:
                self._fast_streak += 1
                self._slow_streak = 0
            else:
                self._slow_streak = self._fast_streak = 0
            if self._slow_streak >= 2:
                rgb_limited = (self.quality == "qhd60" and self.encoder.name == "libx264rgb"
                               and self.enc_ema >= max(self.grab_ema, self.send_ema, budget * 0.75))
                can_encode_faster = not self.encoder.fast and not self.encoder.hardware
                if self.family == "hevc" and not self.encoder.hardware and not self.force_codec:
                    # 先用 H.264 降低编码负载，保持分辨率。
                    self.force_codec = "libx264"
                    old, self.encoder = self.encoder, None
                    if old:
                        try:
                            old.close()
                        except Exception:
                            pass
                    self._slow_streak = 0
                    self.server.log.emit("H.265 编码跟不上帧率，改用 H.264（保持分辨率）")
                elif can_encode_faster and (rgb_limited or self._effective_fps() <= 30):
                    self.encode_fast = True
                    self._slow_streak = 0
                    self.server.log.emit("编码耗时偏高，切换快速预设并保留分辨率和色度")
                elif self._effective_fps() > 30:
                    # 降帧率比降分辨率划算得多：1080p@30 比放大后的 1440×810 清楚。
                    current = self._effective_fps()
                    self.fps_cap = max(30, current - 10)
                    self._slow_streak = 0
                    self.server.log.emit(
                        f"编码跟不上，帧率上限 {current} → {self.fps_cap} FPS（保持分辨率）")
                elif self._effective_fps() > 15:
                    self.fps_cap = max(15, self._effective_fps() - 5)
                    self._slow_streak = 0
                    self.server.log.emit(
                        f"画面处理耗时 {load:.0f}ms，帧率上限降到 {self.fps_cap} FPS（保持分辨率）")
            elif self._fast_streak >= 8:
                if self.fps_cap and self.fps_cap < base_fps:
                    self.fps_cap = min(base_fps, self.fps_cap + 5)
                    self._fast_streak = 0
                    self.server.log.emit(f"余量充足，帧率上限回到 {self.fps_cap} FPS")
        tx = self.media_tx
        if tx:
            tx.set_bitrate(target)
        self.server.stats.emit({
            "mode": self.mode,
            "fps": round(self.frames / elapsed, 1),
            "kbps": round(self.bytes_frame * 8 / elapsed / 1000, 1),
            "tiles": self._last_tiles,
            "preset": self.quality,
            "rtt": round(self.peer_rtt, 1),
            "dropped": dropped_total,
            "qos": round(self.qos.level, 2),
            "qf": int(self.qos.params["quality"]),
            "fps_target": self._effective_fps(),
            "codec": self.codec_name,
            "bitrate": int(target),
            "enc": round(self.enc_ema, 1),
            "cap": round(self.grab_ema, 1),
            "loss": round((loss or 0.0) * 100, 1),
        })
        self.frames = 0
        self.bytes_frame = 0
        self.last_stat = now

    def run(self):
        try:
            self.sock = self.raw_conn
            self.sock.settimeout(5.0)
            typ, meta, _ = recv_msg(self.sock)
            if typ != "HELLO_PLAIN":
                raise ValueError("握手消息无效")
            declared = str(meta.get("fp", ""))
            client_pem = str(meta.get("cert", ""))
            if not client_pem or not declared:
                raise ValueError("客户端证书缺失")
            actual = wd_crypto.fingerprint(client_pem)
            if declared != actual:
                raise ValueError("客户端证书指纹不匹配")
            client_id = str(meta.get("id", ""))
            name = str(meta.get("name", "未知设备"))
            if not client_id:
                raise ValueError("客户端身份缺失")

            resume_token = str(meta.get("resume", ""))
            resumed = self.server.check_resume(resume_token, client_id, actual)
            approved = False
            mode = self.server.config.get("auth_mode")
            auto = mode == "auto" or self.server.config.is_auto_trusted(client_id, actual)
            if auto or resumed:
                approved = True
                auto = auto or resumed
            else:
                token = secrets.token_hex(8)
                pending = {"event": threading.Event(), "approved": False, "auto": False}
                self.server.pending[token] = pending
                self.server.auth_required.emit({
                    "token": token, "id": client_id, "name": name,
                    "fp": actual, "code": wd_crypto.short_code(actual),
                    "ip": self.addr[0], "auto_available": self.server.config.get("auth_mode") == "trusted",
                })
                pending["event"].wait(AUTH_WAIT_SECONDS)
                approved = bool(pending.get("approved"))
                auto = bool(pending.get("auto"))
                self.server.pending.pop(token, None)

            if not approved:
                send_msg(self.sock, "AUTH_DENIED", reason="用户拒绝授权")
                return

            ctx = wd_crypto.tls_context(wd_config.APP_DIR, True, peer_pem=client_pem)
            send_msg(self.sock, "TLS_READY", cert=self.server.config.cert_pem)
            self.sock = ctx.wrap_socket(self.sock, server_side=True)
            self.sock.setblocking(True)
            _tune_tcp(self.sock)
            peer_der = self.sock.getpeercert(binary_form=True)
            if wd_crypto.fingerprint(peer_der or b"") != actual:
                raise ValueError("TLS 客户端证书与声明不一致")

            typ, meta, _ = recv_msg(self.sock)
            if typ != "HELLO" or str(meta.get("fp", "")) != actual:
                raise ValueError("加密握手身份不一致")
            preset = str(meta.get("quality", "auto"))
            self.clipboard_v2 = meta.get("clipboard") == wd_clipboard.CLIPBOARD_VERSION
            self._apply_preset(preset)
            try:
                media_port = int(meta.get("media_port", 0) or 0)
            except (TypeError, ValueError):
                media_port = 0
            self.server.config.remember(client_id, name, actual, auto=auto)
            # 复用同一个采集对象，RESYNC / QUALITY 才能作用到实际发送循环
            screen = self.capture
            screen.draw_cursor = False
            screen.cursor_visible = False
            try:
                sample = screen.grab()
            except Exception:
                sample = None
            size = sample.shape[:2] if sample is not None else screen.frame_size()
            if sample is not None:
                self._grab_frame = sample
                self._grab_serial = 1
                self._grab_returned = self._grab_updated = time.monotonic()
                self._grab_black = screen.black
                self._grab_backend = screen.backend
                self._grab_backend_error = screen.backend_error
            self.resume_token = self.server.issue_resume(client_id, actual)
            self._remote_input = InputWorker()
            self._remote_input.thread.start()
            self.sender = MessageSender(self.sock, on_error=self._on_send_error)
            self.sender.start()
            media = {}
            if str(self.server.config.get("media", "auto")).lower() != "off":
                direct = (meta.get("media_mode") == MEDIA_DIRECT and is_lan_ip(self.addr[0])
                          and is_lan_ip(self.sock.getsockname()[0]))
                media = self._start_media(media_port, size, sample, direct=direct)
            self._send("HELLO_OK", session_id=secrets.token_hex(8), epoch=self.epoch,
                       w=int(size[1]), h=int(size[0]), fps=screen.params["fps"],
                       name=self.server.config.device_name, resume=self.resume_token,
                       media=media, clipboard=wd_clipboard.CLIPBOARD_VERSION if self.clipboard_v2 else 0)
            self.server.session_started.emit({
                "id": client_id, "name": name, "ip": self.addr[0],
                "code": wd_crypto.short_code(actual), "auto": auto, "resumed": resumed,
                "p2p": not is_lan_ip(self.addr[0]),
            })
            threading.Thread(target=self._recv_loop, daemon=True, name="wd-ctrl-recv").start()
            self.heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop, daemon=True, name="wd-ctrl-hb")
            self.heartbeat_thread.start()
            # 指针改由主控端本地绘制：画面里不再混合指针，省得被缩放/压缩糊掉，
            # 也避免指针移动带动一片图块重传。
            threading.Thread(target=self._cursor_loop, daemon=True,
                             name="wd-cursor").start()
            threading.Thread(target=self._capture_loop, args=(screen,), daemon=True,
                             name="wd-capture").start()
            self._send_loop(screen)
        except Exception as exc:
            try:
                self.server.log.emit(f"被控会话异常：{exc}")
            except RuntimeError:
                pass
        finally:
            self.alive = False
            if self._remote_input:
                self._remote_input.close()
            if self.sender:
                self.sender.stop()
            for upload_id in list(self._uploads):
                self._drop_upload(upload_id)
            self._release_media()
            try:
                self.capture.close()
            except Exception:
                pass
            try:
                if self.sock:
                    self.sock.close()
                else:
                    self.raw_conn.close()
            except OSError:
                pass
            try:
                self.server.session_ended.emit("会话已结束")
            except RuntimeError:
                pass
            self.server.unregister(self)

    def _effective_fps(self) -> int:
        """实际发送帧率：预设帧率与运行时下调值取小。"""
        base = max(15, int(self.qos.params.get("fps", 30)))
        if self.fps_cap:
            return max(15, min(base, int(self.fps_cap)))
        return base

    def _capture_loop(self, screen):
        """采集独立成线程：抓屏和后面的差分/打包/编码流水化，互不阻塞。"""
        next_at = 0.0
        last_capture = 0.0
        responsive_until = 0.0
        while self.alive:
            now = time.perf_counter()
            if self._capture_wake.is_set():
                self._capture_wake.clear()
                responsive_until = now + INPUT_CAPTURE_WINDOW
            responsive = now < responsive_until
            due = min(next_at, last_capture + INPUT_CAPTURE_INTERVAL) if responsive else next_at
            if now < due:
                self._capture_wake.wait(due - now)
                continue
            started = time.perf_counter()
            last_capture = started
            try:
                cur = screen.grab(input_at=self._remote_input.last_input_at)
                self._grab_returned = time.monotonic()
            except Exception as exc:
                try:
                    self.server.log.emit(f"采集失败：{exc}")
                except RuntimeError:
                    pass
                time.sleep(0.5)
                continue
            spent = (time.perf_counter() - started) * 1000.0
            self.grab_ema = spent if self.grab_ema <= 0 else self.grab_ema * 0.8 + spent * 0.2
            with self.frame_lock:
                self._grab_backend = screen.backend
                self._grab_backend_error = screen.backend_error
                self._grab_black = bool(screen.black)
                if cur is not None:
                    self._grab_frame = cur
                    self._grab_updated = self._grab_returned
                    self._grab_serial += 1
                    self._frame_ready.set()
            fps = self._effective_fps()
            if self.transfer_active:
                fps = min(fps, 8)
            interval = 1.0 / max(1, fps)
            if responsive or started - next_at >= interval:
                next_at = started
            next_at += interval
            if cur is None and time.perf_counter() >= next_at:
                # 桌面没变化：退避一点，避免空转吃 CPU
                time.sleep(0.002)

    def _cursor_loop(self):
        """把指针形状和位置单独发给主控端，由它按原生分辨率绘制。"""
        from . import wd_cursor
        last_handle = None
        last_pos = None
        last_vis = None
        while self.alive:
            try:
                st = wd_cursor.state()
            except Exception:
                st = None
            if st is None:
                time.sleep(0.05)
                continue
            handle, sprite, hot, pos, visible, kind = st
            self._cursor_sample = (pos, time.monotonic())
            self._remote_input.state.cursor_sample = self._cursor_sample
            if last_pos is not None and pos != last_pos:
                self._cursor_changes += 1
            if visible and handle != last_handle:
                png = wd_cursor.encode_png(sprite) if sprite is not None else b""
                if self._send("CURSOR_IMG", png, priority=True, kind=kind,
                              hx=int(hot[0]), hy=int(hot[1])):
                    last_handle = handle
            if pos != last_pos or visible != last_vis:
                self._send("CURSOR_POS", priority=True,
                           x=int(pos[0]), y=int(pos[1]), vis=visible)
            last_pos, last_vis = pos, visible
            time.sleep(CURSOR_INTERVAL)

    def _send_loop(self, screen):
        # 采集线程负责帧率，发送线程直接消费最新画面。
        jpeg_active = False
        last_serial = -1
        last_sent_at = time.monotonic()
        while self.alive:
            self._frame_ready.clear()
            media = self._media_alive()
            now = time.monotonic()
            if self._stream_preset != self.quality:
                self._stream_preset = self.quality
                self.fps_cap = 0
                self.encode_fast = False
                self._slow_streak = self._fast_streak = 0
            if now - self.last_stat >= 1.0:
                self._publish_stats(now)
            with self.frame_lock:
                serial = self._grab_serial
                cur = self._grab_frame
                black = self._grab_black
            # 图块依赖前一帧。发送队列忙时暂缓生成增量，只更新采集端的最新帧。
            if (not media or self.tile_mode) and self.sender.pending_frames():
                self._frame_ready.wait(0.004)
                continue
            refresh = self._refresh.is_set()
            if refresh:
                self._refresh.clear()
            if (self.tile_mode and self.hybrid_video and serial == last_serial
                    and cur is not None and now - last_sent_at >= REFINE_IDLE):
                with self.capture_lock:
                    self.hybrid_video = False
                    screen.prev = None
                refresh = True
            # 静止时保持 20 FPS 保活（重复最后一帧），避免帧率掉到 0 或个位数；
            # 运动结束后先保持 0.5 秒高帧率再降速，过渡更平滑。
            idle = serial == last_serial and not refresh
            if not idle:
                self._last_active_at = now
            settling = idle and now - self._last_active_at <= 0.5
            if cur is None or (idle and not settling and now - last_sent_at < 0.05):
                self._frame_ready.wait(0.02)
                continue
            last_serial = serial
            if not self._backend_logged:
                detail = f"（{self._grab_backend_error}）" if self._grab_backend_error else ""
                self.server.log.emit(f"采集后端：{self._grab_backend}{detail}")
                self._backend_logged = True
            if black:
                if not self._black_notified:
                    self.server.log.emit("采集到黑屏：被控端可能锁屏、切换用户或运行在非交互桌面")
                    self._black_notified = True
            else:
                self._black_notified = False
            if media and not self.tile_mode:
                if not self._send_video(screen, cur):
                    break
            else:
                ok, jpeg_active, want_video = self._send_tiles(screen, cur, jpeg_active)
                if not ok:
                    break
                if want_video and not self._send_video(screen, cur):
                    break
            last_sent_at = time.monotonic()

    def _upload_dir(self) -> str:
        base = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(base):
            base = os.path.expanduser("~")
        folder = os.path.join(base, "WiFiDesk")
        os.makedirs(folder, exist_ok=True)
        return folder

    def _file_begin(self, meta):
        name = os.path.basename(str(meta.get("name", "")).replace("\\", "/")).strip()
        file_id = str(meta.get("id", ""))
        try:
            size = int(meta.get("size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if not file_id or not name or name in (".", "..") or size <= 0 or size > FILE_MAX_BYTES:
            self.server.log.emit("拒绝接收文件：参数异常")
            return
        if len(self._uploads) >= 3:
            self.server.log.emit("同时接收的文件过多，已拒绝")
            return
        try:
            folder = self._upload_dir()
            target = os.path.join(folder, name)
            stem, ext = os.path.splitext(name)
            index = 1
            while os.path.exists(target):
                target = os.path.join(folder, f"{stem} ({index}){ext}")
                index += 1
            handle = open(target, "wb")
        except OSError as exc:
            self.server.log.emit(f"无法创建接收文件：{exc}")
            return
        self._uploads[file_id] = {"file": handle, "path": target, "size": size,
                                  "got": 0, "mark": 0}
        self.transfer_active = True
        self.server.log.emit(f"开始接收 {name}（{size / 1048576:.1f} MB）→ {target}")

    def _file_chunk(self, meta, payload):
        file_id = str(meta.get("id", ""))
        entry = self._uploads.get(file_id)
        if entry is None or not payload:
            return
        try:
            entry["file"].write(payload)
        except OSError as exc:
            self.server.log.emit(f"写入失败：{exc}")
            self._drop_upload(file_id)
            return
        entry["got"] += len(payload)
        percent = min(100, int(entry["got"] * 100 / max(1, entry["size"])))
        if percent >= entry["mark"] + 25:
            entry["mark"] = percent
            self.server.log.emit(f"接收 {os.path.basename(entry['path'])}：{percent}%")

    def _file_end(self, meta):
        file_id = str(meta.get("id", ""))
        entry = self._uploads.pop(file_id, None)
        if entry is None:
            return
        self.transfer_active = bool(self._uploads)
        try:
            entry["file"].close()
        except OSError:
            pass
        name = os.path.basename(entry["path"])
        if not bool(meta.get("ok", True)) or entry["got"] != entry["size"]:
            self.server.log.emit(
                f"文件未接收完成：{name}（{entry['got']}/{entry['size']} 字节）")
            try:
                os.remove(entry["path"])
            except OSError:
                pass
        else:
            self.server.log.emit(f"文件已保存：{entry['path']}")

    def _drop_upload(self, file_id):
        entry = self._uploads.pop(file_id, None)
        self.transfer_active = bool(self._uploads)
        if entry is not None:
            try:
                entry["file"].close()
            except OSError:
                pass

    def _recv_loop(self):
        remote_input = self._remote_input
        try:
            self._receive_control(remote_input)
        finally:
            remote_input.close()
            self.alive = False

    def _receive_control(self, remote_input):
        while self.alive:
            try:
                typ, meta, payload = recv_msg(self.sock)
            except (OSError, ValueError) as exc:
                self.server.log.emit(f"被控接收结束：{type(exc).__name__}: {exc}")
                break
            if typ in ("INPUT", "INPUT2"):
                try:
                    if typ == "INPUT2":
                        event = wd_input.decode_event(payload)
                    else:
                        event = json.loads(payload.decode("utf-8"))
                    if event:
                        if (self.clipboard_v2 and event.get("a") == "key" and event.get("down")
                                and event.get("vk") in (0x43, 0x58)
                                and any(vk in (0x11, 0xA2, 0xA3) for vk, _ in remote_input.state.keys.copy())):
                            self._copy_sequence = wd_clipboard.sequence_number()
                        if remote_input.submit(event, wait=True):
                            self._on_input_applied(event, meta)
                        elif event.get("a") in ("down", "up", "key"):
                            now = time.monotonic()
                            if now - self._input_blocked_at > 2.0:
                                self._input_blocked_at = now
                                self._send("INPUT_BLOCKED", priority=True)
                except Exception:
                    pass
            elif typ == "PING":
                try:
                    self.peer_rtt = float(meta.get("rtt", 0) or 0)
                    self.peer_rtt_at = time.monotonic()
                except (TypeError, ValueError):
                    pass
                self._send("PONG", t=meta.get("t", 0), priority=True)
            elif typ == "QUALITY":
                preset = str(meta.get("preset", "auto"))
                with self.capture_lock:
                    if preset != self.quality:
                        self._apply_preset(preset)
            elif typ == "CLIP_SET":
                text = payload.decode("utf-8", "ignore")
                if text:
                    threading.Thread(target=wd_clipboard.set_text, args=(text,),
                                     daemon=True, name="wd-clip").start()
                    self.server.log.emit(f"已同步剪贴板文本（{len(text)} 字）")
            elif typ == "CLIP_CONTENT" and self.clipboard_v2:
                try:
                    content = wd_clipboard.decode_content(meta.get("kind"), payload)
                    # 同一控制通道有序，安装剪贴板后再处理后续 Ctrl+V。
                    self.server.clipboard_call(lambda: self.alive and wd_clipboard.install_content(content))
                except (OSError, ValueError) as exc:
                    self.server.log.emit(f"剪贴板接收失败：{exc}")
            elif typ == "CLIP_GET":
                threading.Thread(target=self._reply_clipboard, daemon=True,
                                 args=(bool(meta.get("after_copy")), self._copy_sequence),
                                 name="wd-clip-get").start()
            elif typ == "FILE_BEGIN":
                self._file_begin(meta)
            elif typ == "FILE_CHUNK":
                self._file_chunk(meta, payload)
            elif typ == "FILE_END":
                self._file_end(meta)
            elif typ == "RESYNC":
                with self.capture_lock:
                    self.capture.prev = None
                    self.hybrid_video = False
                self._refresh.set()
                self._frame_ready.set()
                self._on_key_request()
            elif typ == "MEDIA_ACK":
                self._receive_media_ack(meta)
            elif typ == "MEDIA_KEY":
                self._on_key_request()
            elif typ == "MEDIA_OFF":
                self._media_off("主控端停用视频通道")
            elif typ == "DISCONNECT":
                self.server.revoke_resume(str(meta.get("resume", "")))
                break

    def _receive_media_ack(self, meta):
        now = time.monotonic()
        self.media_acked = now
        try:
            self.media_lost = max(0, int(meta.get("lost", 0) or 0))
            self.media_err = max(0, int(meta.get("err", 0) or 0))
            frames = int(meta.get("frames", 0) or 0)
        except (TypeError, ValueError):
            return
        if frames > self.media_frames:
            self.media_frames = frames
            self.media_progress = now
            self.media_acked_once = True

    def _on_input_applied(self, event, meta):
        action = event.get("a")
        if action != "move":
            self._capture_wake.set()
        probe = meta.get("probe")
        if action == "up" and type(probe) is int and 0 < probe < 2**63:
            self._send("INPUT_ACK", priority=True, probe=probe)


class ClientSession(QObject):
    connected = Signal(dict)
    disconnected = Signal(str)
    frame_ready = Signal()
    stats = Signal(dict)
    state = Signal(str)
    log = Signal(str)
    file_progress = Signal(dict)
    clipboard_text = Signal(str)
    clipboard_content = Signal(object)
    cursor_visible = Signal(bool)
    cursor_moved = Signal()
    diagnostics = Signal(dict)

    def __init__(self, config, device: dict, quality: str = "latency", parent=None,
                 resume_token: str = ""):
        super().__init__(parent)
        self.config = config
        self.device = dict(device)
        quality = _capture().normalize_preset(quality)
        self.quality = quality if quality in _capture().PRESETS else "latency"
        self.resume_token = str(resume_token or "")
        self.sock = None
        self.alive = True
        self.manual = False
        self.connected_flag = False
        self.send_lock = threading.Lock()
        self.sender = None
        self.canvas = None
        self.frame_lock = threading.Lock()
        # 无损档会和视频帧交替到达，两条线程都会动 canvas，必须串起来。
        self.canvas_lock = threading.Lock()
        self.latest_frame = None
        self.failure_reason = "连接已断开"
        self.frames = 0
        self.bytes_frame = 0
        self.rtt_ms = 0.0
        self.input_ack_ms = None
        self.mode = "-"
        self.last_seq = -1
        self.await_full = False
        self.qos_level = 1.0
        self.qf = 0
        self.last_stat = time.monotonic()
        self.media = None
        self._input_port = 0
        self._last_tile_frame = 0
        self._cancel_files = False
        self.media_sock = None
        self.media_epoch = 0
        self._media_floor = -1
        self._last_media_frame = -1
        self.codec_name = ""
        self.remote_size = (0, 0)
        self.stream_size = (0, 0)
        # 指针由主控端本地绘制：形状来自被控端的 CURSOR_IMG，位置来自 CURSOR_POS
        self.cursor_sprite = None
        self.cursor_kind = ""
        self.cursor_hot = (0, 0)
        self.cursor_pos = (0, 0)
        self.cursor_on = False
        self._media_bytes_last = 0
        self._clip_last = ""
        self.clipboard_v2 = False
        # 剪贴板只能在 GUI 线程改，接收线程通过信号转回来。
        self.clipboard_text.connect(self._apply_clipboard)
        self.clipboard_content.connect(self._apply_clipboard_content)

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="wd-controller").start()

    def stop(self):
        self.manual = True
        self.alive = False
        if self.sender:
            self.sender.stop()
        self._stop_media()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _on_send_error(self, exc):
        self.log.emit(f"发送失败：{type(exc).__name__}: {exc}")
        self.failure_reason = str(exc)
        self.alive = False

    def _send(self, typ, payload=b"", video=False, priority=False, **meta):
        if not self.alive or not self.sock:
            return False
        if self.sender:
            return self.sender.send(typ, payload, video=video, priority=priority, **meta)
        with self.send_lock:
            try:
                send_msg(self.sock, typ, payload, **meta)
                return True
            except OSError as exc:
                self._on_send_error(exc)
                return False

    def send_input(self, event: dict):
        blob = wd_input.encode_event(event)
        if not blob or not self.alive:
            return
        media = self.media
        if media is not None and self._input_port:
            # 媒体通道已建立：键鼠走明文 UDP，绕开 TLS 和 TCP 的排队。
            media.send_input(blob, self._input_port)
            return
        sender = self.sender
        if sender is not None:
            action = event.get("a")
            probe = time.perf_counter_ns() if action == "up" else 0
            sender.send_input(blob, reset=action == "reset", probe=probe)
        else:
            self._send("INPUT2", blob, priority=True)

    def request_clipboard(self, after_copy=False) -> bool:
        return self._send("CLIP_GET", priority=True, after_copy=after_copy)

    def _apply_clipboard_content(self, content):
        if self.alive:
            wd_clipboard.install_content(content)

    def _apply_clipboard(self, text: str):
        from PySide6.QtGui import QGuiApplication
        if not text or text == self._clip_last:
            return
        self._clip_last = text
        QGuiApplication.clipboard().setText(text)

    def push_clipboard(self) -> bool:
        """把本机剪贴板内容推到被控端。"""
        if self.clipboard_v2:
            try:
                content = wd_clipboard.read_content()
                if not content:
                    return False
                kind, data = wd_clipboard.encode_content(content)
                return self._send("CLIP_CONTENT", data, priority=True, kind=kind)
            except (OSError, ValueError) as exc:
                self.log.emit(f"剪贴板发送失败：{exc}")
                return False
        from PySide6.QtGui import QGuiApplication
        text = QGuiApplication.clipboard().text()
        if not text or text == self._clip_last:
            return False
        data = text.encode("utf-8")
        if len(data) > 4 * 1024 * 1024:
            self.log.emit("剪贴板文本超过 4MB，未发送")
            return False
        self._clip_last = text
        return self._send("CLIP_SET", data, priority=True, size=len(data))

    def send_files(self, paths) -> int:
        files = [str(path) for path in paths if os.path.isfile(str(path))]
        if not files:
            self.log.emit("没有可发送的文件")
            return 0
        self._cancel_files = False
        threading.Thread(target=self._send_files, args=(files,), daemon=True,
                         name="wd-file-tx").start()
        return len(files)

    def cancel_files(self):
        self._cancel_files = True

    def _send_files(self, paths):
        for path in paths:
            name = os.path.basename(path)
            try:
                size = os.path.getsize(path)
            except OSError as exc:
                self.log.emit(f"读取 {name} 失败：{exc}")
                continue
            if size <= 0 or size > FILE_MAX_BYTES:
                self.log.emit(f"跳过 {name}：文件大小异常")
                continue
            file_id = secrets.token_hex(4)
            if not self._send("FILE_BEGIN", id=file_id, name=name, size=size, priority=True):
                return
            self.log.emit(f"开始发送 {name}（{size / 1048576:.1f} MB）")
            sent = 0
            ok = True
            started = time.monotonic()
            base = int(self.sender.sent_bytes) if self.sender else 0
            try:
                with open(path, "rb") as handle:
                    while self.alive:
                        if self._cancel_files:
                            ok = False
                            break
                        chunk = handle.read(FILE_CHUNK_SIZE)
                        if not chunk:
                            break
                        if not self._send("FILE_CHUNK", chunk, id=file_id, off=sent):
                            ok = False
                            break
                        sent += len(chunk)
                        elapsed = max(0.001, time.monotonic() - started)
                        self.file_progress.emit({
                            "name": name, "sent": sent, "size": size,
                            "speed": sent / elapsed, "state": "progress"})
                        if not self._wait_outstanding(sent, base):
                            ok = False
                            break
            except OSError as exc:
                self.log.emit(f"发送 {name} 失败：{exc}")
                ok = False
            if sent != size:
                ok = False
            self._send("FILE_END", id=file_id, ok=ok, sent=sent)
            elapsed = max(0.001, time.monotonic() - started)
            self.file_progress.emit({
                "name": name, "sent": sent, "size": size, "speed": sent / elapsed,
                "state": "done" if ok else "failed"})
            if ok:
                self.log.emit(
                    f"已发送 {name}（{size / 1048576:.1f} MB，"
                    f"{sent / elapsed / 1048576:.1f} MB/s）")
            else:
                self.log.emit(f"{name} 发送中断（{sent / 1048576:.1f}/{size / 1048576:.1f} MB）")

    def _wait_outstanding(self, queued: int, base: int) -> bool:
        """限制发送队列积压：控制消息不设上限，链接慢时大文件会把内存顶爆。"""
        sender = self.sender
        if sender is None:
            return True
        deadline = time.monotonic() + 60.0
        while self.alive:
            outstanding = queued - (int(sender.sent_bytes) - base)
            if outstanding <= FILE_WINDOW:
                return True
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
        return False

    def set_quality(self, preset: str):
        preset = _capture().normalize_preset(preset)
        if preset in _capture().PRESETS:
            self.quality = preset
            self._send("QUALITY", preset=preset, priority=True)

    def resync(self):
        self.await_full = True
        self.last_seq = -1
        self._send("RESYNC", priority=True)

    def take_frame(self):
        with self.frame_lock:
            frame = self.latest_frame
            self.latest_frame = None
        return frame

    def _reserve_media_socket(self, family=socket.AF_INET) -> int:
        """先绑定 UDP 端口再报给被控端，避免握手后还要二次协商。"""
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
            sock.bind(("::" if family == socket.AF_INET6 else "0.0.0.0", 0))
        except OSError as exc:
            if sock is not None:
                sock.close()
            self.log.emit(f"UDP 端口预留失败，使用图块通道：{exc}")
            return 0
        self.media_sock = sock
        return int(sock.getsockname()[1])

    def _start_media(self, peer, meta: dict, w: int, h: int, allow_direct=False):
        info = meta.get("media")
        sock, self.media_sock = self.media_sock, None
        if not isinstance(info, dict) or not info or sock is None:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        try:
            from . import wd_media
            key = bytes.fromhex(str(info.get("key", "")))
            nonce = bytes.fromhex(str(info.get("nonce", "")))
            port = int(info.get("port", 0))
            input_port = int(info.get("input_port", port) or port)
            epoch = int(info.get("epoch", 1))
            direct = info.get("mode") == MEDIA_DIRECT
            if direct and not allow_direct:
                raise ValueError("对端选择了未协商的视频传输方式")
            if len(key) != 16 or len(nonce) != 4 or port <= 0:
                raise ValueError("媒体参数无效")
            rx = wd_media.MediaRx(
                key, nonce, w, h, epoch,
                on_frame=self._on_media_rgb, on_snapshot=self._on_media_rgb,
                on_keyframe=self._media_key, on_tiles=self._on_tiles,
                sock=sock, peer=(peer[0], port, *peer[2:]),
                codec=str(info.get("codec", "h264") or "h264"),
                on_cursor=self._on_cursor, direct=direct, display_bgra=True)
            self.media_epoch = epoch
            rx.start()
            # 先发一个加密关键帧请求：NAT 打洞后本端 UDP 映射可能还没建立，
            # 服务端直接推视频会被丢弃；这一包同时完成开洞和首帧请求。
            rx.request_keyframe()
        except Exception as exc:
            try:
                sock.close()
            except OSError:
                pass
            self.log.emit(f"视频通道未启用，使用图块：{exc}")
            return
        self.media = rx
        self._input_port = input_port
        self.log.emit("视频通道：局域网直传（帧校验，无画面加密）" if direct
                      else "视频通道：AES-GCM 加密")
        self.codec_name = str(info.get("codec", "h264"))
        self.mode = "H.265" if self.codec_name == "hevc" else "H.264"

    def _stop_media(self):
        self._input_port = 0
        rx, self.media = self.media, None
        if rx:
            rx.stop()
        sock, self.media_sock = self.media_sock, None
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        self.codec_name = ""

    def _media_key(self):
        self._send("MEDIA_KEY", priority=True)

    def _on_cursor(self, visible: bool):
        """远端指针是否已画在画面里；不可见时主控端要显示自己的箭头。"""
        try:
            self.cursor_visible.emit(bool(visible))
        except RuntimeError:
            pass

    def _on_tiles(self, bundle, frame_id):
        if frame_id <= self._last_tile_frame:
            return
        if self._last_tile_frame and frame_id > self._last_tile_frame + 1:
            # UDP 丢了一帧，差分参考画面已错位，请求完整帧。
            self._last_tile_frame = frame_id
            self.resync()
            return
        self._last_tile_frame = frame_id
        try:
            count = struct.unpack(">H", bundle[:2])[0]
            offset = 2
            decoded = []
            for _ in range(count):
                kind, mlen, plen = struct.unpack(">BII", bundle[offset:offset + 9])
                offset += 9
                meta = json.loads(bundle[offset:offset + mlen].decode("utf-8"))
                offset += mlen
                payload = bundle[offset:offset + plen]
                offset += plen
                decoded.append((kind, meta, payload))
        except (struct.error, ValueError, UnicodeDecodeError):
            self.resync()
            return
        for kind, meta, payload in decoded:
            if kind == 0:
                if not self._apply_tiles(meta, payload):
                    self.resync()
                    return
            else:
                img = QImage.fromData(payload)
                if img.isNull():
                    self.resync()
                    return
                with self.canvas_lock:
                    self.canvas = img.convertToFormat(QImage.Format_RGB888)
        with self.canvas_lock:
            frame_copy = self.canvas.copy()
        with self.frame_lock:
            self.stream_size = (frame_copy.width(), frame_copy.height())
            self.mode = "TILE无损"
            notify = self.latest_frame is None
            self.latest_frame = frame_copy
        if notify:
            self.frame_ready.emit()

    def _on_media_rgb(self, rgb, frame_id):
        if rgb is None:
            return
        height, width = int(rgb.shape[0]), int(rgb.shape[1])
        if width <= 0 or height <= 0:
            return
        stride = int(rgb.strides[0])
        fmt = QImage.Format_RGB32 if rgb.shape[2] == 4 else QImage.Format_RGB888
        # QImage 不拥有 NumPy 缓冲；把 rgb 挂在 QImage 上保活，省掉每帧 6MB 的
        # 深拷贝。解码器返回的是新数组，不会被下一帧复用。
        img = QImage(rgb.data, width, height, stride, fmt)
        if img.isNull():
            return
        img._wd_rgb = rgb
        with self.frame_lock:
            if frame_id <= self._media_floor:
                return
            self._last_media_frame = frame_id
            # 视频帧也占用同一个 frame_id；同步推进图块帧号，避免混合档误判丢帧。
            self._last_tile_frame = max(self._last_tile_frame, frame_id)
            self.stream_size = (width, height)
            self.mode = "H.265" if self.codec_name == "hevc" else "H.264"
            notify = self.latest_frame is None
            self.latest_frame = img
        if notify:
            self.frame_ready.emit()
        self.frames += 1
        # 媒体模式下控制消息很少，统计若只挂在 TCP 接收循环上，间隔会被拉长、帧率显示失真。
        self._publish_stats()

    def _connect_peer(self, ip, port):
        routes = list(self.device.get("routes") or ((ip, port),))
        if not routes:
            raise OSError("没有可用连接路径")
        if len(routes) == 1:
            return socket.create_connection(routes[0], timeout=5)
        # 多条路径并行连接，先连上的先用，避免串行等第一条超时。
        pending = []
        for endpoint in routes:
            family = socket.AF_INET6 if len(endpoint) == 4 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                sock.connect_ex(endpoint)
            except OSError:
                sock.close()
                continue
            pending.append(sock)
        if not pending:
            raise OSError("所有连接路径都失败")
        deadline = time.monotonic() + 5
        try:
            while pending and time.monotonic() < deadline and self.alive:
                _, writable, failed = select.select([], pending, pending, 0.1)
                for sock in failed:
                    pending.remove(sock)
                    sock.close()
                for sock in writable:
                    pending.remove(sock)
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        sock.close()
                        continue
                    for other in pending:
                        other.close()
                    pending.clear()
                    sock.setblocking(True)
                    return sock
        finally:
            for sock in pending:
                sock.close()
        raise OSError("所有连接路径都失败")

    def _run(self):
        try:
            self.state.emit("正在建立加密连接…")
            ip = self.device.get("ip", "")
            port = int(self.device.get("port", 0))
            if not ip or not port:
                raise ValueError("设备地址无效")
            self.sock = self._connect_peer(ip, port)
            # 手动 P2P 可能填的是域名；媒体通道要用实际解析出的 IP，避免
            # 每个 UDP 包重复解析或走到不同的 CDN/入口。
            peer = self.sock.getpeername()
            ip = f"{peer[0]}%{peer[3]}" if len(peer) == 4 and peer[3] else peer[0]
            port = peer[1]
            if not self.alive:
                return
            self.sock.settimeout(5.0)
            send_msg(self.sock, "HELLO_PLAIN", id=self.config.device_id,
                     name=self.config.device_name, fp=self.config.fingerprint,
                     cert=self.config.cert_pem, resume=self.resume_token)
            typ, meta, _ = recv_msg(self.sock, idle_timeout=AUTH_WAIT_SECONDS + 5)
            if typ == "AUTH_DENIED":
                raise PermissionError(str(meta.get("reason", "被控端拒绝授权")))
            if typ != "TLS_READY":
                raise ValueError("服务端未进入加密阶段")
            server_pem = str(meta.get("cert", ""))
            expected = str(self.device.get("fp", "") or "")
            server_fp, tofu = resolve_server_fingerprint(
                expected, server_pem,
                bool(self.device.get("p2p") or self.device.get("manual")))
            expected = server_fp
            if tofu:
                # P2P 首次连接：服务端身份未知，记录本次证书指纹（TOFU）。
                self.device["fp"] = server_fp
                self.log.emit(f"首次 P2P 连接，记录服务端指纹 {wd_crypto.short_code(server_fp)}")
            ctx = wd_crypto.tls_context(wd_config.APP_DIR, False, peer_pem=server_pem)
            self.sock = ctx.wrap_socket(self.sock, server_hostname=None)
            self.sock.setblocking(True)
            _tune_tcp(self.sock)
            actual = wd_crypto.fingerprint(self.sock.getpeercert(binary_form=True) or b"")
            if actual != expected:
                raise ValueError("TLS 服务端证书校验失败")
            media_port = self._reserve_media_socket(self.sock.family)
            allow_direct = (not self.device.get("p2p") and is_lan_ip(ip)
                            and is_lan_ip(self.sock.getsockname()[0]))
            self._send("HELLO", id=self.config.device_id, name=self.config.device_name,
                       fp=self.config.fingerprint, quality=self.quality,
                       media_port=media_port, media_mode=MEDIA_DIRECT if allow_direct else "aes-gcm",
                       clipboard=wd_clipboard.CLIPBOARD_VERSION)
            typ, meta, _ = recv_msg(self.sock)
            if typ != "HELLO_OK":
                raise ValueError("握手失败")
            self.clipboard_v2 = meta.get("clipboard") == wd_clipboard.CLIPBOARD_VERSION
            w, h = int(meta.get("w", 0)), int(meta.get("h", 0))
            if w <= 0 or h <= 0 or w > 7680 or h > 4320:
                raise ValueError("显示配置无效")
            self.canvas = QImage(w, h, QImage.Format_RGB888)
            self.canvas.fill(QColor("#101318"))
            self.remote_size = (w, h)
            self.connected_flag = True
            self.resume_token = str(meta.get("resume", "")) or self.resume_token
            self.last_seq = -1
            self.await_full = False
            self.connected.emit({"name": self.device.get("name", ""), "w": w, "h": h,
                                 "id": self.device.get("id", ""), "server_name": meta.get("name", ""),
                                 "fp": actual, "ip": ip, "port": port,
                                 "p2p": bool(self.device.get("p2p"))})
            self.state.emit("已连接")
            self.sender = MessageSender(self.sock, on_error=self._on_send_error)
            self.sender.start()
            self._start_media(peer, meta, w, h, allow_direct=allow_direct)
            threading.Thread(target=self._recv_loop, daemon=True, name="wd-frame-recv").start()
            self._send("QUALITY", preset=self.quality, priority=True)
            while self.alive:
                self._send("PING", t=time.monotonic(), rtt=self.rtt_ms, priority=True)
                if self.media:
                    info = self.media.stats()
                    self._send("MEDIA_ACK", frames=info["frames"], lost=info["lost"],
                               err=info["decode_errors"], priority=True)
                time.sleep(HEARTBEAT_INTERVAL)
        except Exception as exc:
            self.failure_reason = str(exc)
            self.log.emit(f"连接失败：{exc}")
        finally:
            self.alive = False
            self.connected_flag = False
            if self.sender:
                self.sender.stop()
            self._stop_media()
            try:
                if self.sock:
                    self.sock.close()
            except OSError:
                pass
            if not self.manual:
                self.disconnected.emit(self.failure_reason)
            self.state.emit("已断开")

    def _recv_loop(self):
        while self.alive:
            try:
                typ, meta, payload = recv_msg(self.sock)
            except (OSError, ValueError) as exc:
                self.failure_reason = str(exc)
                self.log.emit(f"主控接收结束：{type(exc).__name__}: {exc}")
                break
            if typ in ("FRAME_TILES", "FRAME_JPEG"):
                try:
                    self.qos_level = float(meta.get("qos", self.qos_level))
                    self.qf = int(meta.get("qf", self.qf))
                except (TypeError, ValueError):
                    pass
                # 发送队列会丢弃过期视频帧；发现序号断层时请求整帧刷新，
                # 并在 full 帧到达前忽略增量瓦片，避免把增量画到旧画布上。
                seq = meta.get("seq")
                seq = int(seq) if isinstance(seq, int) else -1
                full = bool(meta.get("full", typ == "FRAME_JPEG"))
                if typ == "FRAME_TILES" and self.await_full and not full:
                    continue
                if full:
                    self.await_full = False
                if seq >= 0:
                    if self.last_seq >= 0 and seq <= self.last_seq:
                        continue
                    if self.last_seq >= 0 and seq != self.last_seq + 1 and not full:
                        self.resync()
                        continue
                    self.last_seq = seq
            if typ == "FRAME_TILES":
                if not self._apply_tiles(meta, payload):
                    self.resync()
                    continue
            elif typ == "FRAME_JPEG":
                img = QImage.fromData(payload)
                if img.isNull():
                    self.resync()
                    continue
                with self.canvas_lock:
                    self.canvas = img.convertToFormat(QImage.Format_RGB888)
            elif typ == "PING":
                self._send("PONG", t=meta.get("t", 0), priority=True)
                if isinstance(meta.get("diag"), dict):
                    self.diagnostics.emit(meta["diag"])
            elif typ == "PONG":
                sent = float(meta.get("t", 0))
                if sent:
                    self.rtt_ms = round((time.monotonic() - sent) * 1000, 1)
            elif typ == "INPUT_ACK":
                probe = meta.get("probe")
                if type(probe) is int:
                    elapsed = time.perf_counter_ns() - probe
                    if 0 <= elapsed <= 10_000_000_000:
                        self.input_ack_ms = round(elapsed / 1_000_000, 1)
            elif typ == "INPUT_BLOCKED":
                self.log.emit("被控端 Windows 未接收键鼠输入，请检查当前软件的运行权限")
            elif typ == "MEDIA_OFF":
                self._stop_media()
                self.mode = "图块回退"
                self.log.emit(f"视频通道停用，切回图块：{meta.get('reason', '')}")
            elif typ == "CLIP_TEXT":
                text = payload.decode("utf-8", "ignore")
                if text:
                    self.clipboard_text.emit(text)
            elif typ == "CLIP_CONTENT" and self.clipboard_v2:
                try:
                    self.clipboard_content.emit(wd_clipboard.decode_content(meta.get("kind"), payload))
                except (OSError, ValueError) as exc:
                    self.log.emit(f"剪贴板接收失败：{exc}")
            elif typ == "MEDIA_CODEC":
                codec = str(meta.get("codec", "h264"))
                if self.media and codec != self.codec_name:
                    self.codec_name = codec
                    self.media.set_codec(codec)
                    self._media_key()
                    self.mode = "H.265" if codec == "hevc" else "H.264"
                    self.log.emit(f"编码格式切换为 {self.mode}")
            elif typ == "CURSOR_IMG":
                self.cursor_sprite = _cursor_image(payload)
                self.cursor_kind = str(meta.get("kind", ""))
                try:
                    self.cursor_hot = (int(meta.get("hx", 0) or 0),
                                       int(meta.get("hy", 0) or 0))
                except (TypeError, ValueError):
                    self.cursor_hot = (0, 0)
                self.cursor_moved.emit()
            elif typ == "CURSOR_POS":
                try:
                    self.cursor_pos = (int(meta.get("x", 0) or 0),
                                       int(meta.get("y", 0) or 0))
                except (TypeError, ValueError):
                    pass
                self.cursor_on = bool(meta.get("vis", False))
                self.cursor_moved.emit()
            elif typ == "DISCONNECT":
                break
            else:
                continue
            if typ in ("FRAME_TILES", "FRAME_JPEG"):
                with self.canvas_lock:
                    frame_copy = self.canvas.copy()
                with self.frame_lock:
                    after_media = meta.get("after_media")
                    if isinstance(after_media, int):
                        if after_media < self._last_media_frame:
                            continue
                        self._media_floor = max(self._media_floor, after_media)
                    self.stream_size = (frame_copy.width(), frame_copy.height())
                    self.mode = str(meta.get("mode", "TILE无损")) if typ == "FRAME_TILES" else "JPEG兼容"
                    notify = self.latest_frame is None
                    # QImage(canvas) 只是浅拷贝，会与画布共享像素；UI 线程读取时
                    # 接收线程仍在画Tiles，必须深拷贝，否则画面会撕裂/闪黑块
                    self.latest_frame = frame_copy
                if notify:
                    self.frame_ready.emit()
                self.frames += 1
                self.bytes_frame += len(payload)
            self._publish_stats()
        self.alive = False

    def _apply_tiles(self, meta, payload: bytes) -> bool:
        with self.canvas_lock:
            return self._apply_tiles_locked(meta, payload)

    def _apply_tiles_locked(self, meta, payload: bytes) -> bool:
        if self.canvas is None:
            return False
        w, h = meta.get("w"), meta.get("h")
        if not isinstance(w, int) or not isinstance(h, int) or not (0 < w <= 7680 and 0 < h <= 4320):
            return False
        if (w, h) != (self.canvas.width(), self.canvas.height()):
            self.canvas = QImage(w, h, QImage.Format_RGB888)
            self.canvas.fill(QColor("#101318"))
        tiles = meta.get("tiles")
        if not isinstance(tiles, list):
            return False
        painter = QPainter(self.canvas)
        offset = 0
        ok = True
        try:
            for item in tiles:
                if not isinstance(item, list) or len(item) != 6:
                    ok = False
                    break
                x, y, tw, th, clen, rawlen = item
                x, y, tw, th, clen, rawlen = (int(x), int(y), int(tw), int(th), int(clen), int(rawlen))
                if clen <= 0 or clen > 8 * 1024 * 1024 or offset + clen > len(payload):
                    ok = False
                    break
                if x < 0 or y < 0 or x + tw > self.canvas.width() or y + th > self.canvas.height():
                    ok = False
                    break
                try:
                    raw = zlib.decompress(payload[offset:offset + clen])
                except zlib.error:
                    ok = False
                    break
                offset += clen
                if len(raw) != rawlen or rawlen != tw * th * 3:
                    ok = False
                    break
                img = QImage(raw, tw, th, tw * 3, QImage.Format_RGB888)
                if img.isNull():
                    ok = False
                    break
                painter.drawImage(x, y, img)
        finally:
            painter.end()
        return ok

    def _publish_stats(self):
        now = time.monotonic()
        elapsed = now - self.last_stat
        if elapsed < 1.0:
            return
        media_bytes = 0
        dec = 0.0
        chroma = ""
        media = self.media
        if media:
            current = int(media.bytes)
            media_bytes = max(0, current - self._media_bytes_last)
            self._media_bytes_last = current
            media_stats = media.stats()
            dec = float(media_stats.get("dec", 0.0) or 0.0)
            if self.mode in ("H.264", "H.265"):
                chroma = media_stats.get("chroma", "")
        self.stats.emit({
            "mode": self.mode,
            "fps": round(self.frames / elapsed, 1),
            "kbps": round((self.bytes_frame + media_bytes) * 8 / elapsed / 1000, 1),
            "rtt": self.rtt_ms,
            "input_ack": self.input_ack_ms,
            "qos": self.qos_level,
            "qf": self.qf,
            "codec": self.codec_name,
            "chroma": chroma,
            "dec": round(dec, 1),
            "w": self.remote_size[0] or (self.canvas.width() if self.canvas else 0),
            "h": self.remote_size[1] or (self.canvas.height() if self.canvas else 0),
            "sw": self.stream_size[0],
            "sh": self.stream_size[1],
        })
        self.frames = 0
        self.bytes_frame = 0
        self.last_stat = now
