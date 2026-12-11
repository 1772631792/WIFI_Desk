import socket
import unittest
from unittest.mock import patch

from wd.wd_media import MAX_PAYLOAD, NACK_INTERVAL, MediaRx, MediaTx


class MediaRecoveryTests(unittest.TestCase):
    def test_nack_recovers_missing_frame_or_fragment_before_next_frame(self):
        for size in (10, MAX_PAYLOAD + 10):
            with self.subTest(size=size):
                self.check_recovery(size)

    def check_recovery(self, size):
        key = b"k" * 16
        prefix = b"test"
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as send_sock,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as recv_sock):
            send_sock.bind(("127.0.0.1", 0))
            recv_sock.bind(("127.0.0.1", 0))
            tx = MediaTx("127.0.0.1", recv_sock.getsockname()[1], key, prefix, sock=send_sock)
            rx = MediaRx(key, prefix, 8, 8, sock=recv_sock, peer=send_sock.getsockname())
            send_sock.settimeout(1)
            recv_sock.settimeout(1)
            delivered = []
            with patch.object(rx, "_deliver", side_effect=lambda payload, *_: delivered.append(payload)):
                tx.send(b"first", keyframe=True, frame_id=1)
                rx._handle(recv_sock.recv(4096))
                second = b"b" * size
                tx.send(second, frame_id=2)
                recv_sock.recv(4096)  # 模拟第二帧首片丢失
                if size > MAX_PAYLOAD:
                    rx._handle(recv_sock.recv(4096))
                tx.send(b"third", frame_id=3)
                rx._handle(recv_sock.recv(4096))
                self.assertEqual(delivered, [b"first"])

                oldest = rx.pending[min(rx.pending)]
                rx._maybe_nack(oldest["at"] + NACK_INTERVAL * 2)
                request, peer = send_sock.recvfrom(4096)
                tx._handle_request(request, peer)
                rx._handle(recv_sock.recv(4096))
                self.assertEqual(delivered, [b"first", second, b"third"])
                self.assertEqual(rx.lost, 0)

    def test_udp_keyframe_request_reaches_sender(self):
        key = b"k" * 16
        prefix = b"test"
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as send_sock,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as recv_sock):
            send_sock.bind(("127.0.0.1", 0))
            recv_sock.bind(("127.0.0.1", 0))
            tx = MediaTx("127.0.0.1", recv_sock.getsockname()[1], key, prefix, sock=send_sock)
            rx = MediaRx(key, prefix, 8, 8, sock=recv_sock, peer=send_sock.getsockname())
            send_sock.settimeout(1)
            rx.request_keyframe()
            request, peer = send_sock.recvfrom(4096)
            tx._handle_request(request, peer)
            self.assertEqual(tx.key_requests, 1)
