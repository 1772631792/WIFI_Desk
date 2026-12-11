import socket
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from wd.wd_media import DIRECT_MAGIC, HEADER_SIZE, MAX_PAYLOAD, NACK_INTERVAL, TAG_SIZE, MediaRx, MediaTx
from wd.wd_session import ClientHandler, MEDIA_ACK_TIMEOUT, MEDIA_ACTIVE_GAP


class MediaRecoveryTests(unittest.TestCase):
    def test_complete_keyframe_skips_earlier_incomplete_prediction(self):
        key, prefix = b"k" * 16, b"test"
        for direct in (False, True):
            with (self.subTest(direct=direct),
                  socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receive):
                receive.bind(("127.0.0.1", 0))
                receive.settimeout(1)
                tx = MediaTx("127.0.0.1", receive.getsockname()[1], key, prefix, direct=direct)
                rx = MediaRx(key, prefix, 8, 8, sock=receive, direct=direct)
                try:
                    with patch.object(rx, "_deliver") as deliver:
                        tx.send(b"first", keyframe=True, frame_id=1)
                        rx._handle(receive.recv(4096))
                        tx.send(b"x" * (MAX_PAYLOAD + 10), frame_id=2)
                        rx._handle(receive.recv(4096))
                        delayed = receive.recv(4096)
                        tx.send(b"next keyframe", keyframe=True, frame_id=3)
                        rx._handle(receive.recv(4096))
                        rx._handle(delayed)
                        self.assertEqual([item.args[0] for item in deliver.call_args_list],
                                         [b"first", b"next keyframe"])
                        self.assertFalse(rx.pending)
                        self.assertEqual(rx.lost, 1)
                finally:
                    tx.close()

    def test_media_ack_watchdog_distinguishes_blocked_video_from_idle(self):
        handler = ClientHandler(SimpleNamespace(config={}), None, ("127.0.0.1", 0))
        handler.media_ok = True
        handler.media_tx = SimpleNamespace(sent_frames=5)
        with patch("wd.wd_session.time.monotonic", return_value=10):
            handler._receive_media_ack({"frames": 1})
        now = 10 + MEDIA_ACK_TIMEOUT + MEDIA_ACTIVE_GAP
        with (patch("wd.wd_session.time.monotonic", return_value=now),
              patch.object(handler, "_media_off") as turn_off):
            handler._receive_media_ack({"frames": 1})
            self.assertTrue(handler._media_alive())
            turn_off.assert_not_called()
            handler.media_last_send = now - 0.1
            self.assertFalse(handler._media_alive())
            turn_off.assert_called_once()
            handler._receive_media_ack({"frames": 2})
            self.assertTrue(handler._media_alive())

    def test_nack_recovers_missing_frame_or_fragment_before_next_frame(self):
        for direct in (False, True):
            for size in (10, MAX_PAYLOAD + 10):
                with self.subTest(size=size, direct=direct):
                    self.check_recovery(size, direct)

    def check_recovery(self, size, direct):
        key = b"k" * 16
        prefix = b"test"
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as send_sock,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as recv_sock):
            send_sock.bind(("127.0.0.1", 0))
            recv_sock.bind(("127.0.0.1", 0))
            tx = MediaTx("127.0.0.1", recv_sock.getsockname()[1], key, prefix, sock=send_sock,
                         direct=direct)
            rx = MediaRx(key, prefix, 8, 8, sock=recv_sock, peer=send_sock.getsockname(), direct=direct)
            send_sock.settimeout(1)
            recv_sock.settimeout(1)
            delivered = []
            with patch.object(rx, "_deliver", side_effect=lambda payload, *_: delivered.append(payload)):
                tx.send(b"first", keyframe=True, frame_id=1)
                packet = recv_sock.recv(4096)
                if direct:
                    self.assertTrue(packet.startswith(DIRECT_MAGIC))
                    self.assertEqual(packet[HEADER_SIZE + TAG_SIZE:], b"first")
                rx._handle(packet)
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

    def test_direct_mode_rejects_modified_video_before_decode(self):
        key, prefix = b"k" * 16, b"test"
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as send_sock,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as recv_sock):
            send_sock.bind(("127.0.0.1", 0))
            recv_sock.bind(("127.0.0.1", 0))
            tx = MediaTx("127.0.0.1", recv_sock.getsockname()[1], key, prefix, sock=send_sock,
                         direct=True)
            rx = MediaRx(key, prefix, 8, 8, sock=recv_sock, direct=True)
            recv_sock.settimeout(1)
            tx.send(b"video", keyframe=True, frame_id=1)
            packet = recv_sock.recv(4096)
            with patch.object(rx, "_deliver") as deliver:
                rx._handle(packet[:-1] + b"x")
                deliver.assert_not_called()
            self.assertEqual(rx.decode_errors, 1)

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
