"""会话输入串行执行。心跳读取计数时不等待 Windows 注入返回。"""
import threading
import time
from collections import deque

from .wd_input import SessionInput


class InputWorker:
    def __init__(self):
        self.state = SessionInput()
        self._ready = threading.Condition()
        self._pending = deque()
        self._closed = False
        self._started = 0
        self._ok = self._failed = self._overflow = 0
        self._peak = 0
        self.last_input_at = 0.0
        self._moves = 0
        self._esc_rx = self._esc_ok = 0
        self.thread = threading.Thread(target=self._run, name="wd-input", daemon=True)

    def submit(self, event, wait=False):
        # TCP 保持剪贴板和按键顺序，UDP 接收线程绝不等待注入。
        done = threading.Event() if wait else None
        result = []
        action = event["a"]
        with self._ready:
            if self._closed:
                return False
            if action != "reset":
                self.last_input_at = time.monotonic()
            if action == "move":
                self._moves += 1
            if action == "key" and event.get("vk") == 0x1B and event.get("down"):
                self._esc_rx += 1
            if action == "reset" or len(self._pending) >= 256:
                # 阻塞过久时放弃过期操作并释放按键，避免回放积压的点击。
                self._discard()
                if action != "reset":
                    self._overflow += 1
                    self._pending.append(({"a": "reset"}, None, []))
                    self._ready.notify()
                    return False
            if not wait and action == "move" and self._pending:
                previous, waiter, _ = self._pending[-1]
                if waiter is None and previous["a"] == "move":
                    self._pending.pop()
            self._pending.append((event, done, result))
            self._ready.notify()
        if done is None:
            return True
        done.wait()
        return bool(result and result[0])

    def _discard(self):
        while self._pending:
            _, done, _ = self._pending.popleft()
            if done:
                done.set()

    def close(self):
        with self._ready:
            self._closed = True
            self._discard()
            self._ready.notify()

    def _run(self):
        try:
            while True:
                with self._ready:
                    self._ready.wait_for(lambda: self._closed or self._pending)
                    if self._closed:
                        return
                    event, done, result = self._pending.popleft()
                    self._started = time.monotonic()
                try:
                    ok = self.state.apply(event)
                except Exception:
                    ok = False
                with self._ready:
                    if event["a"] != "reset":
                        self._ok += int(ok)
                        self._failed += int(not ok)
                        if ok and event["a"] == "key" and event.get("vk") == 0x1B and event.get("down"):
                            self._esc_ok += 1
                        self._peak = max(self._peak, time.monotonic() - self._started)
                    self._started = 0
                    if done:
                        result.append(ok)
                        done.set()
        finally:
            self.state.release()

    def sample(self):
        with self._ready:
            busy = time.monotonic() - self._started if self._started else 0
            peak, self._peak = self._peak, 0
            return dict(ok=self._ok, failed=self._failed, overflow=self._overflow, moves=self._moves,
                        esc_rx=self._esc_rx, esc_ok=self._esc_ok,
                        queued=len(self._pending), busy=round(busy * 1000),
                        peak=round(peak * 1000, 2))
