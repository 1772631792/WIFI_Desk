"""UDP 局域网自动发现：仅传设备元数据，不传密钥或画面。"""
import ipaddress
import json
import os
import random
import select
import socket
import struct
import subprocess
import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

from .wd_protocol import discovery_datagram, parse_datagram

_INTERFACE_POLL = 10.0


def is_lan_ip(ip: str) -> bool:
    """判断地址是否属于常规局域网；公网/CGNAT/VPN 地址按 P2P 处理。"""
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if addr.is_link_local:
        return False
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

    @property
    def ip(self):
        return str(self.address.ip)

    @property
    def usable(self):
        ip = self.address.ip
        # Duplicate 只是 Windows 的地址冲突提示（常因切换网络或 ARP 误报），网卡
        # 仍能收发；把它排除会让同一 Wi-Fi 下的设备彻底互相发现不到。
        return (self.state in ("Preferred", "Duplicate") and not ip.is_link_local
                and not ip.is_loopback and not ip.is_unspecified)

    @property
    def broadcast(self):
        if 0 < self.address.network.prefixlen < 31:
            return str(self.address.network.broadcast_address)
        return "255.255.255.255"


def read_interfaces():
    """按网卡索引取物理网卡及其 IPv4，避免使用本地化命令行标题。"""
    if os.name == "nt":
        command = """
        $ErrorActionPreference = 'Stop'
        $adapters = @{}
        Get-NetAdapter -Physical | Where-Object Status -eq Up | ForEach-Object {
            $type = [int]$_.InterfaceType
            if ($type -in 6, 71) { $adapters[[int]$_.ifIndex] = ($type -eq 71) }
        }
        $addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
            $adapters.ContainsKey([int]$_.InterfaceIndex) -and -not $_.SkipAsSource
        } | ForEach-Object {
            @{ip=$_.IPAddress; prefix=[int]$_.PrefixLength; index=[int]$_.InterfaceIndex;
              wifi=$adapters[[int]$_.InterfaceIndex]; state=[string]$_.AddressState}
        })
        ConvertTo-Json -InputObject $addresses -Compress
        """
        try:
            items = json.loads(run_quiet(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], timeout=5
            ))
            return sorted(
                (LanInterface(ipaddress.IPv4Interface((row["ip"], row["prefix"])),
                              row["index"], row["wifi"], row["state"]) for row in items),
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


def bind_interface(sock, ip, index=0, port=0):
    if os.name == "nt" and index:
        # Winsock IP_UNICAST_IF 接收网络字节序的 IPv4 接口索引。
        sock.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", index))
    try:
        sock.bind((ip, port))
    except OSError:
        # 地址冲突时 Windows 拒绝绑定具体 IP（WSAEADDRNOTAVAIL），
        # 退回任意地址，靠 IP_UNICAST_IF 把流量仍限制在该网卡。
        if not index:
            raise
        sock.bind(("", port))


def network_status(links):
    parts = []
    for wifi, name in ((True, "Wi-Fi"), (False, "网线")):
        matching = [link for link in links if link.wifi == wifi]
        conflict = next((link for link in matching if link.state == "Duplicate"), None)
        active = next((link for link in matching
                       if link.usable and link.state != "Duplicate"), None)
        if conflict:
            parts.append(f"{name} {conflict.ip} 地址冲突")
        elif active:
            parts.append(f"{name} {active.ip}")
        elif matching and wifi:
            parts.append("Wi-Fi 无可用 IPv4")
    return " · ".join(parts) or "局域网无可用 IPv4"


def _path_rank(path):
    return not path["local_wifi"], not path["remote_wifi"], path["ip"], path["source_ip"]


class DiscoveryWorker(QObject):
    device_found = Signal(dict)
    device_lost = Signal(str)
    network_changed = Signal(str)
    log = Signal(str)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.running = True
        self.force_probe = False
        self.devices = {}
        self._paths = {}
        self.thread = None

    def probe_now(self):
        self.force_probe = True

    def start(self):
        self.thread = __import__("threading").Thread(target=self._run, daemon=True, name="wd-discovery")
        self.thread.start()

    def stop(self):
        self.running = False

    def _pid(self, wifi=False, reply_net=""):
        info = {
            "m": "WFD-DISC", "v": 1,
            "id": self.config.device_id,
            "name": self.config.device_name,
            "role": self.config.role,
            "port": int(self.config.get("service_port", 47382)),
            "fp": self.config.fingerprint,
            "caps": {"tile": True, "jpeg": True, "input": True, "wifi": wifi},
        }
        if reply_net:
            # 本机地址冲突时源 IP 会是 169.254.x，单播回复到不了本机。
            info["reply_net"] = reply_net
        return info

    @staticmethod
    def _update_sockets(outbound, links, log=None):
        active = {link for link in links if link.usable}
        for link in set(outbound) - active:
            outbound.pop(link).close()
        for link in active - set(outbound):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                try:
                    bind_interface(sock, link.ip, link.index)
                except OSError:
                    if not link.index:
                        raise
                    sock.bind(("", 0))
                try:
                    conflict_fallback = sock.getsockname()[0] == "0.0.0.0"
                except OSError:
                    conflict_fallback = False
                if conflict_fallback and log is not None:
                    log.emit(f"{link.ip} 地址冲突，改用网卡 {link.index} 出站发现")
                outbound[link] = sock
            except OSError as exc:
                sock.close()
                if log is not None:
                    log.emit(f"网卡 {link.ip} 发现通道创建失败：{exc}")

    def _run(self):
        port = int(self.config.get("discovery_port", 47381))
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", port))
        except OSError as exc:
            sock.close()
            self.log.emit(f"发现端口 {port} 绑定失败：{exc}")
            return
        self.log.emit(f"发现服务已启动，UDP {port}")
        outbound = {}
        status = ""
        next_probe = next_interfaces = 0.0
        try:
            while self.running:
                now = time.monotonic()
                if now >= next_interfaces or self.force_probe:
                    links = read_interfaces()
                    if links is not None:
                        self._update_sockets(outbound, links, self.log)
                    current = network_status(links if links is not None else list(outbound))
                    if current != status:
                        status = current
                        self.network_changed.emit(status)
                        self.log.emit(status)
                    next_interfaces = time.monotonic() + _INTERFACE_POLL
                if now >= next_probe or self.force_probe:
                    self.force_probe = False
                    if self.config.may_control():
                        for link, sender in outbound.items():
                            reply_net = (str(link.address.network)
                                         if link.state == "Duplicate" else "")
                            packet = discovery_datagram(
                                {**self._pid(link.wifi, reply_net), "kind": "probe"})
                            for target in dict.fromkeys((link.broadcast, "255.255.255.255")):
                                try:
                                    sender.sendto(packet, (target, port))
                                except OSError:
                                    pass
                    next_probe = now + random.uniform(2.0, 4.0)
                sources = {sender: link for link, sender in outbound.items()}
                ready, _, _ = select.select([sock, *sources], [], [], 0.2)
                for receiver in ready:
                    try:
                        raw, addr = receiver.recvfrom(2048)
                    except OSError:
                        continue
                    self._receive(raw, addr, sources.get(receiver), outbound)
                self._expire({link.ip for link in outbound})
        finally:
            sock.close()
            for sender in outbound.values():
                sender.close()

    def _receive(self, raw, addr, link, outbound):
        try:
            obj = parse_datagram(raw)
        except ValueError:
            return
        if not isinstance(obj, dict) or obj.get("id") == self.config.device_id:
            return
        if obj.get("kind") == "probe":
            if self.config.may_be_controlled() and self.config.get("allow_connection"):
                peer = ipaddress.IPv4Address(addr[0])
                # 探测方地址冲突时源 IP 是链路本地地址，单播回不去；按它要求的
                # 网段广播回复，只有它的发现 socket 监听在该网段的那个端口上。
                reply_net = str(obj.get("reply_net") or "")
                try:
                    requested = ipaddress.IPv4Network(reply_net, strict=False) if reply_net else None
                except ValueError:
                    requested = None
                for interface, sender in outbound.items():
                    if requested is not None:
                        if requested != interface.address.network:
                            continue
                        target = (interface.broadcast, addr[1])
                    else:
                        if peer not in interface.address.network:
                            continue
                        target = addr
                    try:
                        sender.sendto(discovery_datagram(
                            {**self._pid(interface.wifi), "kind": "reply"}), target)
                    except OSError:
                        pass
        elif obj.get("kind") == "reply" and link is not None and self.config.may_control():
            self._save_path(obj, addr[0], link)

    def _save_path(self, obj, ip, link):
        device_id = str(obj.get("id", ""))
        fp = str(obj.get("fp", ""))
        port = obj.get("port")
        if not device_id or not isinstance(port, int) or not 0 < port <= 65535 or len(fp) != 64:
            return
        caps = obj.get("caps", {})
        caps = caps if isinstance(caps, dict) else {}
        path = {
            "id": device_id, "name": str(obj.get("name", "未知设备")),
            "role": str(obj.get("role", "")), "fp": fp, "caps": caps, "p2p": not is_lan_ip(ip),
            "ip": ip, "port": port,
            "source_ip": link.ip, "if_index": link.index,
            "local_wifi": link.wifi, "remote_wifi": caps.get("wifi") is True,
        }
        entries = self._paths.setdefault(device_id, {})
        entries[(ip, port, path["source_ip"])] = (time.monotonic(), path)
        self._publish(device_id)

    def _publish(self, device_id):
        paths = sorted((path for _, path in self._paths[device_id].values()), key=_path_rank)
        if not paths:
            self._paths.pop(device_id)
            self.devices.pop(device_id, None)
            self.device_lost.emit(device_id)
            return
        best = paths[0]
        routes = [{key: path[key] for key in ("ip", "port", "source_ip", "if_index", "local_wifi")}
                  for path in paths if path["fp"] == best["fp"]]
        info = {**best, "routes": routes}
        if info != self.devices.get(device_id):
            self.devices[device_id] = info
            self.device_found.emit(info)

    def _expire(self, active_sources):
        now = time.monotonic()
        for device_id, paths in list(self._paths.items()):
            expired = [key for key, (seen, path) in paths.items()
                       if now - seen > 15 or path["source_ip"] not in active_sources]
            for key in expired:
                del paths[key]
            if expired:
                self._publish(device_id)
