"""UDP 局域网自动发现：仅传设备元数据，不传密钥或画面。"""
import ipaddress
import json
import os
import random
import select
import socket
import struct
import subprocess
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

from .wd_protocol import discovery_datagram, parse_datagram

_INTERFACE_POLL = 10.0
_DISCOVERY_V6 = "ff12::5746:4431"  # 应用专用的链路本地组播组


def is_lan_ip(ip: str) -> bool:
    """判断地址是否属于常规局域网；公网/CGNAT/VPN 地址按 P2P 处理。"""
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if addr.is_link_local:
        return addr.version == 6
    return bool(addr.is_private)


def run_quiet(args, timeout: float = 2.0) -> bytes:
    """执行系统命令且不弹控制台窗口。

    窗口模式（pythonw / PyInstaller --windowed）下直接 spawn 子进程会闪出黑框，
    必须显式指定 CREATE_NO_WINDOW 并隐藏窗口。
    """
    kwargs = {"stderr": subprocess.DEVNULL, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startup
    return subprocess.check_output(args, **kwargs)


@dataclass(frozen=True)
class LanInterface:
    address: ipaddress.IPv4Interface
    index: int = 0
    wifi: bool = False
    state: str = "Preferred"
    physical: bool = True

    @property
    def ip(self):
        return str(self.address.ip)

    @property
    def can_probe(self):
        ip = self.address.ip
        # 冲突地址仍能用来计算广播地址，套接字本身由系统选源地址。
        return (self.state in ("Preferred", "Duplicate") and not ip.is_link_local
                and not ip.is_loopback and not ip.is_unspecified)

    @property
    def broadcast(self):
        if 0 < self.address.network.prefixlen < 31:
            return str(self.address.network.broadcast_address)
        return "255.255.255.255"


def read_interfaces():
    """读网段和状态，发现套接字保持独立于网卡探测。"""
    if os.name == "nt":
        command = """
        $ErrorActionPreference = 'Stop'
        $adapters = @{}
        Get-NetAdapter | Where-Object Status -eq Up | ForEach-Object {
            $type = [int]$_.InterfaceType
            if ($type -in 6, 71) {
                $adapters[[int]$_.ifIndex] = @{wifi=($type -eq 71); physical=[bool]$_.HardwareInterface}
            }
        }
        $addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
            $adapters.ContainsKey([int]$_.InterfaceIndex) -and -not $_.SkipAsSource
        } | ForEach-Object {
            @{ip=$_.IPAddress; prefix=[int]$_.PrefixLength; index=[int]$_.InterfaceIndex;
              wifi=$adapters[[int]$_.InterfaceIndex].wifi;
              physical=$adapters[[int]$_.InterfaceIndex].physical; state=[string]$_.AddressState}
        })
        ConvertTo-Json -InputObject $addresses -Compress
        """
        try:
            items = json.loads(run_quiet(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], timeout=5
            ))
            return sorted(
                (LanInterface(ipaddress.IPv4Interface((row["ip"], row["prefix"])),
                              row["index"], row["wifi"], row["state"], row["physical"]) for row in items),
                key=lambda link: (not link.wifi, link.index, link.address.ip),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    try:
        found = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return [LanInterface(ipaddress.IPv4Interface((ip, 0)))
            for ip in sorted({info[4][0] for info in found})]


def network_status(links):
    parts = []
    for wifi, name in ((True, "Wi-Fi"), (False, "网线")):
        matching = [link for link in links if link.physical and link.wifi == wifi]
        conflict = next((link for link in matching if link.state == "Duplicate"), None)
        active = next((link for link in matching
                       if link.can_probe and link.state != "Duplicate"), None)
        if conflict:
            parts.append(f"{name} {conflict.ip} 地址冲突")
        elif active:
            parts.append(f"{name} {active.ip}")
        elif matching and wifi:
            parts.append("Wi-Fi 无可用 IPv4")
    return " · ".join(parts) or "局域网无可用 IPv4"


class DiscoveryWorker(QObject):
    device_found = Signal(dict)
    device_lost = Signal(str)
    network_changed = Signal(str)
    log = Signal(str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.running = True
        self.force_probe = True
        self.devices = {}
        self.thread = None

    def probe_now(self):
        self.force_probe = True

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True, name="wd-discovery")
        self.thread.start()

    def stop(self):
        self.running = False

    def _pid(self):
        return {
            "m": "WFD-DISC", "v": 1,
            "id": self.config.device_id, "name": self.config.device_name,
            "role": self.config.role, "port": int(self.config.get("service_port", 47382)),
            "fp": self.config.fingerprint, "caps": {"tile": True, "jpeg": True, "input": True},
        }

    def _probe(self, sock, port, links):
        packet = discovery_datagram({**self._pid(), "kind": "probe"})
        targets = {"255.255.255.255", *(link.broadcast for link in links if link.can_probe)}
        for target in targets:
            try:
                sock.sendto(packet, (target, port))
            except OSError:
                pass
        for link in links:
            if not link.can_probe or link.state != "Duplicate":
                continue
            # 兼容会按源网段筛选单播回复的旧版本。
            request = discovery_datagram({
                **self._pid(), "kind": "probe", "reply_net": str(link.address.network),
            })
            try:
                sock.sendto(request, (link.broadcast, port))
            except OSError:
                pass

    @staticmethod
    def _join_ipv6(sock, links, joined):
        active = {link.index for link in links if link.physical and link.index}
        group = socket.inet_pton(socket.AF_INET6, _DISCOVERY_V6)
        for index in joined - active:
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_LEAVE_GROUP,
                                group + struct.pack("=I", index))
            except OSError:
                pass
        joined.intersection_update(active)
        for index in active - joined:
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                                group + struct.pack("=I", index))
            except OSError:
                continue
            joined.add(index)

    def _run(self):
        port = int(self.config.get("discovery_port", 47381))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, ExitStack() as extra:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(("", port))
            except OSError as exc:
                self.log.emit(f"发现端口 {port} 绑定失败：{exc}")
                return

            listeners = [sock]
            v6 = None
            if socket.has_dualstack_ipv6():
                try:
                    candidate = extra.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_DGRAM))
                    candidate.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    candidate.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    candidate.bind(("::", sock.getsockname()[1]))
                    v6 = candidate
                    listeners.append(v6)
                except OSError as exc:
                    self.log.emit(f"IPv6 自动发现未启用：{exc}")

            self.log.emit(f"发现服务已启动，UDP {port}")
            status = ""
            links = []
            joined = set()
            next_probe = next_interfaces = 0.0
            while self.running:
                now = time.monotonic()
                if now >= next_interfaces or self.force_probe:
                    current = read_interfaces()
                    if current is not None:
                        links = current
                        if v6 is not None:
                            self._join_ipv6(v6, links, joined)
                    summary = network_status(links)
                    if summary != status:
                        status = summary
                        self.network_changed.emit(status)
                    next_interfaces = time.monotonic() + _INTERFACE_POLL
                if now >= next_probe or self.force_probe:
                    self.force_probe = False
                    if self.config.may_control():
                        self._probe(sock, sock.getsockname()[1], links)
                        if v6 is not None and joined:
                            packet = discovery_datagram({**self._pid(), "kind": "probe"})
                            for index in joined:
                                try:
                                    v6.sendto(packet, (_DISCOVERY_V6, v6.getsockname()[1], 0, index))
                                except OSError:
                                    pass
                    next_probe = time.monotonic() + random.uniform(2.0, 4.0)
                try:
                    ready, _, _ = select.select(listeners, [], [], 0.2)
                except OSError:
                    break
                for receiver in ready:
                    try:
                        raw, addr = receiver.recvfrom(2048)
                    except OSError:
                        continue
                    self._receive(receiver, raw, addr, links)
                self._expire()

    def _receive(self, sock, raw, addr, links):
        try:
            obj = parse_datagram(raw)
        except ValueError:
            return
        if not isinstance(obj, dict) or obj.get("id") == self.config.device_id:
            return
        scope = addr[3] if len(addr) == 4 else 0
        if len(addr) == 4 and (not scope or not ipaddress.IPv6Address(addr[0]).is_link_local):
            return
        if obj.get("kind") == "probe":
            if not self.config.may_be_controlled() or not self.config.get("allow_connection"):
                return
            packet = discovery_datagram({**self._pid(), "kind": "reply"})
            targets = {addr}
            reply_net = obj.get("reply_net")
            if reply_net and not scope:
                targets.update((link.broadcast, addr[1]) for link in links
                               if link.can_probe and str(link.address.network) == reply_net)
            for target in targets:
                try:
                    sock.sendto(packet, target)
                except OSError:
                    pass
        elif obj.get("kind") == "reply" and self.config.may_control():
            self._update_device(obj, addr[0], links, scope)

    def _update_device(self, obj, ip, links, scope=0):
        device_id = str(obj.get("id", ""))
        fp = str(obj.get("fp", ""))
        port = obj.get("port")
        if not device_id or not isinstance(port, int) or not 0 < port <= 65535 or len(fp) != 64:
            return
        if scope:
            ip = f"{ip.split('%', 1)[0]}%{scope}"
            wifi = any(link.wifi and link.index == scope for link in links)
            rank = (wifi, True, False)
        else:
            peer = ipaddress.IPv4Address(ip)
            networks = [link for link in links if link.can_probe and peer in link.address.network]
            wifi = any(link.wifi for link in networks)
            preferred = not networks or any(link.state == "Preferred" and link.wifi == wifi
                                            for link in networks)
            rank = (wifi, preferred, True)
        now = time.monotonic()
        previous = self.devices.get(device_id)
        if previous and previous["rank"] > rank and now - previous["seen"] < 15:
            return
        info = {
            "id": device_id, "name": str(obj.get("name", "未知设备")),
            "role": str(obj.get("role", "")), "fp": fp, "ip": ip, "port": port,
            "p2p": not is_lan_ip(ip), "rank": rank, "seen": now,
        }
        self.devices[device_id] = info
        if previous is None or any(info[key] != previous[key] for key in info if key != "seen"):
            self.device_found.emit(dict(info))

    def _expire(self):
        now = time.monotonic()
        for device_id, info in list(self.devices.items()):
            if now - info["seen"] > 15:
                self.devices.pop(device_id)
                self.device_lost.emit(device_id)
