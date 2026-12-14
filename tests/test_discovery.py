import ipaddress
import socket
import unittest
from unittest.mock import Mock, patch

from wd.wd_discovery import DiscoveryWorker, LanInterface, network_status
from wd.wd_protocol import discovery_datagram, parse_datagram
from wd.wd_session import ClientSession


PEER = {"m": "WFD-DISC", "v": 1, "id": "peer", "fp": "a" * 64, "port": 47382}


class StubConfig:
    device_id = "self"
    device_name = "self"
    role = "both"
    fingerprint = "b" * 64

    def __init__(self, port=47381):
        self.port = port

    def may_control(self):
        return False

    def may_be_controlled(self):
        return True

    def get(self, key, default=None):
        return {"allow_connection": True, "discovery_port": self.port}.get(key, default)


class DiscoveryTests(unittest.TestCase):
    def test_broadcast_targets_include_wifi_wired_and_original_limited_broadcast(self):
        worker = DiscoveryWorker(StubConfig())
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.10.7/23"), 14, True, "Duplicate")
        wired = LanInterface(ipaddress.IPv4Interface("192.168.39.7/24"), 26)
        sock = Mock()
        worker._probe(sock, 47381, [wifi, wired])
        packets = [(parse_datagram(data), addr) for data, addr in
                   (call.args for call in sock.sendto.call_args_list)]
        legacy_targets = {addr for data, addr in packets if "reply_net" not in data}
        self.assertEqual(legacy_targets, {
            ("192.168.11.255", 47381), ("192.168.39.255", 47381), ("255.255.255.255", 47381),
        })
        self.assertIn(("192.168.10.0/23", ("192.168.11.255", 47381)),
                      [(data.get("reply_net"), addr) for data, addr in packets])

    def test_legacy_probe_can_receive_reply_without_interface_inventory(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        worker = DiscoveryWorker(StubConfig(port))
        probe = discovery_datagram({**PEER, "kind": "probe"})
        with patch("wd.wd_discovery.read_interfaces", return_value=None):
            worker.start()
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                    client.settimeout(0.2)
                    for _ in range(10):
                        client.sendto(probe, ("127.0.0.1", port))
                        try:
                            payload, sender = client.recvfrom(2048)
                        except (TimeoutError, ConnectionResetError):
                            continue
                        self.assertEqual(sender[1], port)
                        self.assertEqual(parse_datagram(payload)["kind"], "reply")
                        break
                    else:
                        self.fail("The discovery port did not answer a legacy probe")
            finally:
                worker.stop()
                worker.thread.join(1)

    def test_wired_reply_does_not_replace_a_fresh_wifi_reply(self):
        worker = DiscoveryWorker(StubConfig())
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.0.17/24"), 14, True)
        with patch("wd.wd_discovery.time.monotonic", return_value=20):
            worker._update_device(PEER, "192.168.0.7", [wifi])
            worker._update_device(PEER, "192.168.39.7", [wifi])
            self.assertEqual(worker.devices["peer"]["routes"],
                             (("192.168.0.7", 47382), ("192.168.39.7", 47382)))
        with patch("wd.wd_discovery.time.monotonic", return_value=36):
            worker._update_device(PEER, "192.168.39.7", [wifi])
        self.assertEqual(worker.devices["peer"]["ip"], "192.168.39.7")

    def test_ipv6_discovery_prefers_scoped_wifi_when_ipv4_conflicts(self):
        worker = DiscoveryWorker(StubConfig())
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.0.17/24"), 14, True, "Duplicate")
        worker._update_device(PEER, "192.168.0.7", [wifi])
        worker._update_device(PEER, "fe80::7", [wifi], scope=14)
        worker._update_device(PEER, "192.168.0.7", [wifi])
        self.assertEqual(worker.devices["peer"]["ip"], "fe80::7%14")
        self.assertFalse(worker.devices["peer"]["p2p"])

    def test_ipv6_ready_status_keeps_ipv4_conflict_in_details(self):
        conflict = LanInterface(ipaddress.IPv4Interface("192.168.0.17/24"), 14, True, "Duplicate")
        ipv6 = LanInterface(ipaddress.IPv6Interface("fe80::17/64"), 14, True)
        summary, details = network_status([conflict, ipv6], {14})
        self.assertEqual(summary, "Wi-Fi 可用（IPv6）")
        self.assertIn("192.168.0.17", details)

    def test_connect_parallel_routes_use_first_available(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            routes = [("127.0.0.1", 1), ("127.0.0.1", port)]
            client = ClientSession(None, {"routes": routes})
            connected = client._connect_peer("127.0.0.1", port)
            try:
                self.assertEqual(connected.getpeername()[1], port)
            finally:
                connected.close()

    def test_ipv6_reply_retains_incoming_interface_scope(self):
        worker = DiscoveryWorker(StubConfig())
        sock = Mock()
        sender = ("fe80::7", 47381, 0, 14)
        worker._receive(sock, discovery_datagram({**PEER, "kind": "probe"}), sender, [])
        data, target = sock.sendto.call_args.args
        self.assertEqual(target, sender)
        self.assertEqual(parse_datagram(data)["kind"], "reply")
