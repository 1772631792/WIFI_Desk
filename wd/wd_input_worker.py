"""独立执行会话输入，避免注入阻塞媒体重传。"""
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
        self.last_input_at = 0.0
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
            if action == "reset" or len(self._pending) >= 256:
                # 阻塞过久时放弃过期操作并释放按键，避免回放积压的点击。
                self._discard()
                if action != "reset":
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
                try:
                    ok = self.state.apply(event)
                except Exception:
                    ok = False
                if done:
                    result.append(ok)
                    done.set()
        finally:
            self.state.release()
