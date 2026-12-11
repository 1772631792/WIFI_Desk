"""UDP 局域网自动发现：仅传设备元数据，不传密钥或画面。"""
import ipaddress
import json
import os
import queue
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
_DEVICE_TTL = 15.0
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
    address: ipaddress.IPv4Interface | ipaddress.IPv6Interface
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
        return (ip.version == 4 and self.state in ("Preferred", "Duplicate") and not ip.is_link_local
                and not ip.is_loopback and not ip.is_unspecified)

    @property
    def ipv6_ready(self):
        return self.address.version == 6 and self.address.ip.is_link_local and self.state == "Preferred"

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
        $addresses = @(Get-NetIPAddress | Where-Object {
            $adapters.ContainsKey([int]$_.InterfaceIndex) -and -not $_.SkipAsSource -and
            ($_.AddressFamily -eq 'IPv4' -or $_.IPAddress -like 'fe80:*')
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
                (LanInterface(ipaddress.ip_interface(f"{row['ip'].split('%', 1)[0]}/{row['prefix']}"),
                              row["index"], row["wifi"], row["state"], row["physical"]) for row in items),
                key=lambda link: (not link.wifi, link.index, link.address.version, link.address.ip),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    try:
        found = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return [LanInterface(ipaddress.IPv4Interface((ip, 0)))
            for ip in sorted({info[4][0] for info in found})]


def network_status(links, joined=()):
    parts = []
    details = []
    for wifi, name in ((True, "Wi-Fi"), (False, "网线")):
        matching = [link for link in links if link.physical and link.wifi == wifi]
        conflict = next((link for link in matching if link.state == "Duplicate"), None)
        active = next((link for link in matching
                       if link.can_probe and link.state != "Duplicate"), None)
        if conflict:
            details.append(f"{name} IPv4 {conflict.ip} 地址冲突")
        if active:
            parts.append(f"{name} {active.ip}")
        elif any(link.ipv6_ready and link.index in joined for link in matching):
            parts.append(f"{name} 可用（IPv6）")
        elif conflict:
            parts.append(f"{name} IPv4 地址冲突")
        elif matching and wifi:
            parts.append("Wi-Fi 暂无可用地址")
    summary = " · ".join(parts) or "局域网暂无可用地址"
    return summary, "\n".join(details) or summary


class DiscoveryWorker(QObject):
    device_found = Signal(dict)
    device_lost = Signal(str)
    network_changed = Signal(str, str)
    log = Signal(str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.running = True
        self.force_probe = True
        self.devices = {}
        self._routes = {}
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

    def _probe(self, sock, port, links, kind="probe"):
        packet = discovery_datagram({**self._pid(), "kind": kind})
        targets = {"255.255.255.255", *(link.broadcast for link in links if link.can_probe)}
        for target in targets:
            try:
                sock.sendto(packet, (target, port))
            except OSError:
                pass
        for link in links if kind == "probe" else ():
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
        active = {link.index for link in links if link.physical and link.ipv6_ready and link.index}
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
            status = None
            links = []
            joined = set()
            results = queue.SimpleQueue()
            polling = False
            next_probe = next_interfaces = 0.0
            while self.running:
                now = time.monotonic()
                refresh = self.force_probe
                if refresh:
                    self.force_probe = False
                if not polling and (now >= next_interfaces or refresh):
                    polling = True
                    threading.Thread(target=lambda: results.put(read_interfaces()), daemon=True,
                                     name="wd-network-interfaces").start()
                try:
                    current = results.get_nowait()
                except queue.Empty:
                    pass
                else:
                    polling = False
                    next_interfaces = now + _INTERFACE_POLL
                    if current is not None:
                        if links != current:
                            next_probe = 0.0
                        links = current
                        if v6 is not None:
                            self._join_ipv6(v6, links, joined)
                    summary = network_status(links, joined)
                    if summary != status:
                        status = summary
                        self.network_changed.emit(*summary)
                if now >= next_probe or refresh:
                    kinds = []
                    if self.config.may_control():
                        kinds.append("probe")
                    if self.config.may_be_controlled() and self.config.get("allow_connection"):
                        kinds.append("reply")
                    for kind in kinds:
                        self._probe(sock, sock.getsockname()[1], links, kind)
                        if v6 is not None and joined:
                            packet = discovery_datagram({**self._pid(), "kind": kind})
                            for index in joined:
                                try:
                                    v6.sendto(packet, (_DISCOVERY_V6, v6.getsockname()[1], 0, index))
                                except OSError:
                                    pass
                    next_probe = now + random.uniform(2.0, 3.0)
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
        route = {
            "id": device_id, "name": str(obj.get("name", "未知设备")),
            "role": str(obj.get("role", "")), "fp": fp, "ip": ip, "port": port,
            "p2p": not is_lan_ip(ip), "wifi": wifi, "rank": rank, "seen": time.monotonic(),
        }
        routes = self._routes.setdefault(device_id, {})
        routes[(ip, port, fp)] = route
        self._publish_device(device_id)

    def _publish_device(self, device_id):
        routes = self._routes[device_id]
        now = time.monotonic()
        for key, route in list(routes.items()):
            if now - route["seen"] > _DEVICE_TTL:
                del routes[key]
        if not routes:
            del self._routes[device_id]
            self.devices.pop(device_id, None)
            self.device_lost.emit(device_id)
            return
        previous = self.devices.get(device_id)
        ordered = sorted(routes.values(), key=lambda route: route["rank"], reverse=True)
        fp = previous["fp"] if previous else ordered[0]["fp"]
        matching = [route for route in ordered if route["fp"] == fp]
        if not matching:
            matching = [route for route in ordered if route["fp"] == ordered[0]["fp"]]
        info = {**matching[0], "routes": tuple((route["ip"], route["port"]) for route in matching)}
        self.devices[device_id] = info
        if previous is None or any(info[key] != previous[key] for key in info if key != "seen"):
            self.device_found.emit(dict(info))

    def _expire(self):
        for device_id in list(self._routes):
            self._publish_device(device_id)
