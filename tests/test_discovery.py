import ipaddress
import socket
import unittest
from unittest.mock import Mock, patch

from wd.wd_discovery import DiscoveryWorker, LanInterface, network_status
from wd.wd_protocol import discovery_datagram, parse_datagram
from wd.wd_session import ClientSession


class StubConfig:
    device_id = "self"
    device_name = "self"
    role = "both"
    fingerprint = "b" * 64

    def may_control(self):
        return True

    def may_be_controlled(self):
        return True

    def get(self, key, default=None):
        return {"allow_connection": True, "service_port": 47382}.get(key, default)


class DiscoveryTests(unittest.TestCase):
    def test_wifi_is_preferred_and_wired_remains_available(self):
        worker = DiscoveryWorker(None)
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.10.7/23"), 14, True)
        wired = LanInterface(ipaddress.IPv4Interface("192.168.39.7/24"), 26)
        peer = {"id": "peer", "fp": "a" * 64, "port": 47382, "role": "both"}
        self.assertEqual(wifi.broadcast, "192.168.11.255")

        worker._save_path({**peer, "caps": {"wifi": True}}, "192.168.11.8", wifi)
        worker._save_path(peer, "192.168.39.8", wired)
        info = worker.devices["peer"]
        self.assertEqual(info["ip"], "192.168.11.8")
        self.assertEqual([route["source_ip"] for route in info["routes"]], [wifi.ip, wired.ip])

        worker._expire({wired.ip})
        self.assertEqual(worker.devices["peer"]["ip"], "192.168.39.8")

    def test_duplicate_wifi_address_warns_but_still_discovers(self):
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.0.17/24"), 14, True, "Duplicate")
        wired = LanInterface(ipaddress.IPv4Interface("192.168.39.46/24"), 26)
        self.assertTrue(wifi.usable)
        self.assertIn("Wi-Fi 192.168.0.17 地址冲突", network_status([wifi, wired]))

        outbound = {}
        with patch("wd.wd_discovery.bind_interface"):
            DiscoveryWorker._update_sockets(outbound, [wifi, wired])
        try:
            self.assertEqual(set(outbound), {wifi, wired})
        finally:
            for sock in outbound.values():
                sock.close()

    def test_conflict_address_bind_failure_falls_back_to_interface_routing(self):
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.0.17/24"), 14, True, "Duplicate")
        log = Mock()
        outbound = {}
        with patch("wd.wd_discovery.bind_interface", side_effect=OSError(10049, "invalid address")):
            DiscoveryWorker._update_sockets(outbound, [wifi], log)
        try:
            self.assertIn(wifi, outbound)
            self.assertEqual(outbound[wifi].getsockname()[0], "0.0.0.0")
            self.assertIn("地址冲突", log.emit.call_args.args[0])
        finally:
            for sock in outbound.values():
                sock.close()

    def test_conflict_probe_requests_broadcast_reply(self):
        worker = DiscoveryWorker(StubConfig())
        wifi = LanInterface(ipaddress.IPv4Interface("192.168.0.7/24"), 14, True)
        sender = Mock()
        probe = discovery_datagram({
            "m": "WFD-DISC", "v": 1, "id": "peer", "name": "peer", "role": "both",
            "port": 47382, "fp": "a" * 64, "kind": "probe",
            "reply_net": "192.168.0.0/24",
        })
        worker._receive(probe, ("169.254.160.123", 55555), None, {wifi: sender})
        sender.sendto.assert_called_once()
        payload, target = sender.sendto.call_args.args
        self.assertEqual(target, ("192.168.0.255", 55555))
        self.assertEqual(parse_datagram(payload)["kind"], "reply")

        sender.reset_mock()
        normal = discovery_datagram({
            "m": "WFD-DISC", "v": 1, "id": "peer", "name": "peer", "role": "both",
            "port": 47382, "fp": "a" * 64, "kind": "probe",
        })
        worker._receive(normal, ("192.168.0.17", 55556), None, {wifi: sender})
        sender.sendto.assert_called_once()
        self.assertEqual(sender.sendto.call_args.args[1], ("192.168.0.17", 55556))

    def test_failed_wifi_connection_falls_back_with_tcp_and_udp_source_binding(self):
        with (socket.socket(socket.AF_INET, socket.SOCK_STREAM) as offline,
              socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener):
            offline.bind(("127.0.0.1", 0))
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            routes = [
                {"ip": "127.0.0.1", "port": sock.getsockname()[1],
                 "source_ip": "127.0.0.1", "local_wifi": wifi}
                for sock, wifi in ((offline, True), (listener, False))
            ]
            client = ClientSession(None, {"routes": routes})
            connected, index = client._connect_peer()
            with connected:
                self.assertEqual(connected.getpeername()[1], routes[1]["port"])
                client.sock = connected
                self.assertGreater(client._reserve_media_socket(index), 0)
                with client.media_sock:
                    self.assertEqual(client.media_sock.getsockname()[0], connected.getsockname()[0])
