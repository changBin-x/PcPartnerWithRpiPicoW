"""``companion.metrics_runner`` 的单元测试。

覆盖范围：

- 有线/无线网卡的自动选择与显式指定；
- 虚拟网卡（WSL、Tailscale、Docker、Hyper-V、Clash/TUN 等）过滤；
- TUN 代理（198.18.0.0/15）抢占默认路由时，自动选网仍落到真实局域网；
- 双 IP 物理网卡（``192.168.2.1`` 与 ``192.168.10.9``）按默认网关所在
  子网选中真正连通设备的那条地址；
- 本机 IPv4 变化后套接字的关闭与重新绑定，换网卡立即唤醒；
- 发送、暂停、恢复与停止的完整时序，暂停中停止不挂死；
- 发送失败的错误记录、端点清理与下一拍自动恢复；
- 状态快照键集合、刷新间隔与构造参数的边界校验。

测试中的套接字、采集器与网卡解析全部使用替身，不触碰真实网络与
``nvidia-smi``，因此在无网卡的 CI 环境也能稳定运行。
"""

from __future__ import annotations

import socket
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from companion.metrics_runner import (
    MetricsRunner,
    _default_route_ip,
    _is_virtual_interface,
    _open_broadcast_socket,
    list_available_interfaces,
    select_active_interface,
)
from pc_metrics.protocol import decode_packet


def _ipv4(address: str, netmask: str = "255.255.255.0") -> SimpleNamespace:
    """构造一个 psutil 风格的 IPv4 地址条目。"""
    return SimpleNamespace(family=socket.AF_INET, address=address, netmask=netmask)


def _ipv6(address: str) -> SimpleNamespace:
    """构造一个 psutil 风格的 IPv6 地址条目，用于验证协议族过滤。"""
    return SimpleNamespace(family=socket.AF_INET6, address=address, netmask=None)


def _all_up(names) -> dict[str, SimpleNamespace]:
    """把网卡名列表转换成全部“已启用”的 net_if_stats 返回值。"""
    return {name: SimpleNamespace(isup=True) for name in names}


class FakeSocket:
    """记录绑定、发送与关闭行为的套接字替身。

    ``fail_first`` 大于 0 时，前若干次 ``sendto`` 抛出 ``OSError``，用于
    复现“发送失败 -> 清理端点 -> 下一拍恢复”的路径。
    """

    def __init__(self, local_ip: str, fail_first: int = 0) -> None:
        self.local_ip = local_ip
        self.bound = None
        self.options = ()
        self.closed = False
        self.fail_remaining = fail_first
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def setsockopt(self, *args) -> None:
        """记录套接字选项，便于断言 SO_BROADCAST 已开启。"""
        self.options = args

    def bind(self, address) -> None:
        """记录绑定地址。"""
        self.bound = address

    def sendto(self, packet: bytes, address) -> int:
        """记录发出的数据报并返回字节数；剩余失败次数未清零时抛错。"""
        if self.fail_remaining > 0:
            self.fail_remaining -= 1
            raise OSError("模拟发送失败")
        self.sent.append((packet, address))
        return len(packet)

    def close(self) -> None:
        """标记套接字已关闭。"""
        self.closed = True


class FakeCollector:
    """立即返回固定采样的采集器替身。

    真实 ``MetricsCollector`` 首次调用只建立基线并返回 ``None``，测试里
    直接给出完整采样，避免等待两个周期才能断言发包。
    """

    def __init__(self, sample=None) -> None:
        self._sample = (
            {
                "cpu": 22.0,
                "gpu": None,
                "gpu_mem_used": 963,
                "gpu_mem_total": 2004,
                "ram": 60.0,
                "rx": 0.1,
                "tx": 0.2,
            }
            if sample is None
            else sample
        )
        self.calls = 0

    def sample(self):
        """返回一份采样副本，并统计调用次数。"""
        self.calls += 1
        return dict(self._sample)


class FakeProbeSocket:
    """``_default_route_ip`` 使用的探测套接字替身。"""

    def __init__(self, local_ip: str = "192.168.1.25") -> None:
        self._local_ip = local_ip
        self.target = None
        self.closed = False

    def connect(self, target) -> None:
        """记录探测目标地址。"""
        self.target = target

    def getsockname(self):
        """返回连接后的本地地址与随机端口。"""
        return (self._local_ip, 54321)

    def close(self) -> None:
        """标记探测套接字已关闭。"""
        self.closed = True


def _bind_fake_socket(local_ip: str, fail_first: int = 0) -> FakeSocket:
    """模拟 ``_open_broadcast_socket`` 的完整行为：设选项、绑定、返回。"""
    sock = FakeSocket(local_ip, fail_first)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind((local_ip, 0))
    return sock


def _fake_labels() -> dict[str, str]:
    """返回固定的身份标签，避免线程内真的去调用 ``nvidia-smi``/WMI。"""
    return {"cpu_label": "CPU", "gpu_label": "GPU", "ram_label": "RAM"}


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    """轮询等待条件成立，供后台线程的时序断言使用。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class SelectInterfaceTests(unittest.TestCase):
    """验证网卡发现、虚拟网卡过滤与自动/显式选择规则。"""

    @patch("companion.metrics_runner._default_gateway_ips", return_value=[])
    @patch("companion.metrics_runner._default_route_ip", return_value="192.168.1.25")
    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_select_active_interface_supports_wifi_and_skips_virtual(
        self, net_if_addrs, net_if_stats, _default_route, _default_gateway
    ):
        """默认路由落在 WLAN 上时选中无线网卡，并跳过虚拟适配器。"""
        addresses = {
            "WLAN": [_ipv4("192.168.1.25"), _ipv6("fe80::1")],
            "vEthernet (WSL)": [_ipv4("172.28.0.1")],
            "Loopback Pseudo-Interface 1": [_ipv4("127.0.0.1", "255.0.0.0")],
            "以太网": [_ipv4("10.0.0.8")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        self.assertEqual(
            select_active_interface(),
            ("WLAN", "192.168.1.25", "192.168.1.255"),
        )

    @patch("companion.metrics_runner._default_gateway_ips", return_value=["192.168.10.1"])
    @patch("companion.metrics_runner._default_route_ip", return_value="198.18.0.1")
    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_auto_mode_prefers_dual_ip_nic_holding_lan_gateway(
        self, net_if_addrs, net_if_stats, _default_route, _default_gateway
    ):
        """同一物理网卡有多个 IP 时，必须选中有默认网关的那个子网地址。

        现场场景：``以太网`` 同时持有 ``192.168.2.1/24``（无网关，且排在
        前面）与 ``192.168.10.9/24``（网关 ``192.168.10.1``，Pico W 与摄像头
        所在网段）；FlClash 的 TUN 抢走默认路由后地址探测只会返回
        ``198.18.0.1``。旧实现每张网卡只取第一个 IPv4 并跳过后面的地址，
        于是广播被发到 ``192.168.2.255``，设备永远收不到探测包。
        """
        addresses = {
            "FlClash": [_ipv4("198.18.0.1", "255.255.0.0")],
            "以太网": [_ipv4("192.168.2.1"), _ipv4("192.168.10.9")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        self.assertEqual(
            select_active_interface("auto"),
            ("以太网", "192.168.10.9", "192.168.10.255"),
        )
        # 同一张网卡的两个地址不能在界面下拉框里重复出现。
        self.assertEqual(list_available_interfaces(), ["以太网"])

    @patch("companion.metrics_runner._default_gateway_ips", return_value=[])
    @patch("companion.metrics_runner._default_route_ip", return_value="198.18.0.1")
    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_auto_mode_skips_clash_tun_holding_default_route(
        self, net_if_addrs, net_if_stats, _default_route, _default_gateway
    ):
        """FlClash 的 TUN 网卡抢到默认路由时，auto 仍必须选真实有线网卡。

        回归场景：代理软件把虚拟网卡设成 198.18.0.1 并接管默认路由，旧实现
        会因“地址等于默认路由源地址 +100”把广播发进隧道，Pico 收不到任何
        指标。名字含 clash 与地址落在 198.18.0.0/15 两道过滤都要生效。
        """
        addresses = {
            "FlClash": [_ipv4("198.18.0.1", "255.255.0.0")],
            "以太网": [_ipv4("192.168.1.10")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        self.assertEqual(
            select_active_interface("auto"),
            ("以太网", "192.168.1.10", "192.168.1.255"),
        )
        self.assertEqual(list_available_interfaces(), ["以太网"])
        # 用户显式点名时仍然允许使用 TUN 网卡。
        self.assertEqual(
            select_active_interface("FlClash"),
            ("FlClash", "198.18.0.1", "198.18.255.255"),
        )

    @patch("companion.metrics_runner._default_gateway_ips", return_value=[])
    @patch("companion.metrics_runner._default_route_ip", return_value="198.18.0.1")
    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_auto_mode_skips_tunnel_networks_by_address(
        self, net_if_addrs, net_if_stats, _default_route, _default_gateway
    ):
        """网卡改名成 Ethernet 也骗不过地址过滤：基准测试/NAT/链路本地全跳过。"""
        addresses = {
            "Ethernet 2": [_ipv4("198.18.0.1", "255.255.0.0")],
            "Ethernet 3": [_ipv4("100.64.0.9", "255.192.0.0")],
            "Ethernet 4": [_ipv4("169.254.10.20", "255.255.0.0")],
            "以太网": [_ipv4("192.168.1.10")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        self.assertEqual(
            select_active_interface("auto"),
            ("以太网", "192.168.1.10", "192.168.1.255"),
        )
        self.assertEqual(list_available_interfaces(), ["以太网"])

    @patch("companion.metrics_runner._default_gateway_ips", return_value=[])
    @patch("companion.metrics_runner._default_route_ip", return_value="192.168.1.25")
    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_select_active_interface_respects_explicit_nic(
        self, net_if_addrs, net_if_stats, _default_route, _default_gateway
    ):
        """显式指定有线网卡时，默认路由所在的无线的确不再抢选。"""
        addresses = {
            "以太网": [_ipv4("10.0.0.8")],
            "WLAN": [_ipv4("192.168.1.25")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        self.assertEqual(
            select_active_interface("以太网"),
            ("以太网", "10.0.0.8", "10.0.0.255"),
        )

    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_select_active_interface_rejects_missing_nic(self, net_if_addrs, net_if_stats):
        """显式指定不存在的网卡时抛出带可用列表的运行时错误。"""
        addresses = {"以太网": [_ipv4("10.0.0.8")]}
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = _all_up(addresses)

        with self.assertRaises(RuntimeError) as context:
            select_active_interface("missing")
        self.assertIn("missing", str(context.exception))
        self.assertIn("以太网", str(context.exception))

    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_select_active_interface_requires_any_candidate(self, net_if_addrs, net_if_stats):
        """只有虚拟网卡或未启用网卡时拒绝启动，而不是猜一个地址。"""
        addresses = {
            "vEthernet (WSL)": [_ipv4("172.28.0.1")],
            "以太网": [_ipv4("10.0.0.8")],
        }
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = {
            "vEthernet (WSL)": SimpleNamespace(isup=True),
            "以太网": SimpleNamespace(isup=False),
        }

        with self.assertRaises(RuntimeError):
            select_active_interface()

    @patch("companion.metrics_runner.psutil.net_if_stats")
    @patch("companion.metrics_runner.psutil.net_if_addrs")
    def test_list_available_interfaces_filters_virtual_and_down(
        self, net_if_addrs, net_if_stats
    ):
        """列表只保留“已启用 + 非虚拟 + 有公网单播 IPv4”的网卡并排序。"""
        addresses = {
            "以太网": [_ipv4("10.0.0.8")],
            "WLAN": [_ipv4("192.168.1.5"), _ipv6("fe80::2")],
            "Tailscale": [_ipv4("100.64.0.2")],
            "WireGuard Tunnel": [_ipv4("10.7.0.2")],
            "VMware Network Adapter VMnet8": [_ipv4("192.168.88.1")],
            "Docker Desktop": [_ipv4("172.17.0.1")],
            "vEthernet (Default Switch)": [_ipv4("172.20.0.1")],
            "Loopback Pseudo-Interface 1": [_ipv4("127.0.0.1", "255.0.0.0")],
            "Bluetooth Network Connection": [_ipv4("169.254.10.20")],
            "Ethernet 2": [_ipv4("10.1.0.5")],
        }
        stats = _all_up(addresses)
        stats["Ethernet 2"] = SimpleNamespace(isup=False)
        net_if_addrs.return_value = addresses
        net_if_stats.return_value = stats

        self.assertEqual(list_available_interfaces(), ["WLAN", "以太网"])

    def test_virtual_interface_hints_cover_known_adapters(self):
        """常见虚拟/隧道适配器关键字必须命中，物理网卡不得误伤。"""
        virtual_names = (
            "vEthernet (WSL)",
            "Loopback Pseudo-Interface 1",
            "VMware Network Adapter VMnet8",
            "VirtualBox Host-Only Network",
            "Hyper-V Virtual Ethernet Adapter",
            "Bluetooth Network Connection",
            "isatap.example",
            "Teredo Tunneling Pseudo-Interface",
            "tailscale0",
            "WireGuard Tunnel",
            "tun0",
            "tap0",
            "docker0",
            "veth123",
            "FlClash",
            "Mihomo",
            "sing-box",
            "v2rayN",
            "NekoRay",
            "SSTap",
            "WinTun",
        )
        for name in virtual_names:
            with self.subTest(name=name):
                self.assertTrue(_is_virtual_interface(name))
        for name in ("WLAN", "以太网", "Ethernet", "Wi-Fi"):
            with self.subTest(name=name):
                self.assertFalse(_is_virtual_interface(name))

    def test_default_route_ip_closes_probe_socket(self):
        """探测默认路由后必须关闭套接字，避免句柄泄漏。"""
        probe = FakeProbeSocket()
        with patch("companion.metrics_runner.socket.socket", return_value=probe):
            self.assertEqual(_default_route_ip(), "192.168.1.25")
        self.assertTrue(probe.closed)
        self.assertEqual(probe.target, ("223.5.5.5", 53))

    def test_default_route_ip_returns_none_when_connect_fails(self):
        """路由探测连接失败时返回 None 并关闭套接字，而不是把异常抛给调用方。"""
        probe = FakeProbeSocket()

        def fail_connect(_target) -> None:
            raise OSError("网络不可达")

        probe.connect = fail_connect
        with patch("companion.metrics_runner.socket.socket", return_value=probe):
            self.assertIsNone(_default_route_ip())
        self.assertTrue(probe.closed)

    def test_default_route_ip_returns_none_when_socket_creation_fails(self):
        """探测套接字建不起来时返回 None，由调用方退回按网卡类型打分。"""
        with patch(
            "companion.metrics_runner.socket.socket",
            side_effect=OSError("句柄耗尽"),
        ):
            self.assertIsNone(_default_route_ip())

    def test_open_broadcast_socket_configures_and_binds(self):
        """广播套接字必须开启 SO_BROADCAST 并绑定到选定网卡的地址。"""
        fake = FakeSocket("192.168.1.25")
        with patch("companion.metrics_runner.socket.socket", return_value=fake):
            result = _open_broadcast_socket("192.168.1.25")

        self.assertIs(result, fake)
        self.assertEqual(fake.options, (socket.SOL_SOCKET, socket.SO_BROADCAST, 1))
        self.assertEqual(fake.bound, ("192.168.1.25", 0))

    def test_open_broadcast_socket_closes_on_bind_failure(self):
        """绑定失败时必须关闭套接字后再抛出异常。"""
        fake = FakeSocket("192.168.1.25")

        def fail_bind(_address):
            raise OSError("模拟绑定失败")

        fake.bind = fail_bind
        with patch("companion.metrics_runner.socket.socket", return_value=fake):
            with self.assertRaises(OSError):
                _open_broadcast_socket("192.168.1.25")
        self.assertTrue(fake.closed)


class MetricsRunnerTests(unittest.TestCase):
    """验证后台线程的发送、重绑、暂停与停止时序。"""

    def test_runner_rebinds_socket_when_local_ip_changes(self):
        """本机 IPv4 变化时关闭旧套接字并绑定到新地址。"""
        endpoints = [
            ("WLAN", "192.168.1.25", "192.168.1.255"),
            ("WLAN", "192.168.1.99", "192.168.1.255"),
        ]
        calls = {"count": 0}

        def resolve(_nic: str):
            index = min(calls["count"], len(endpoints) - 1)
            calls["count"] += 1
            return endpoints[index]

        sockets: list[FakeSocket] = []

        def make_socket(local_ip: str) -> FakeSocket:
            sockets.append(_bind_fake_socket(local_ip))
            return sockets[-1]

        runner = MetricsRunner(
            refresh_s=0.03,
            resolve_endpoint=resolve,
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=make_socket,
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        try:
            runner.start()
            self.assertTrue(_wait_until(lambda: len(sockets) >= 2))
        finally:
            runner.stop()

        self.assertGreaterEqual(len(sockets), 2)
        self.assertEqual(sockets[0].bound, ("192.168.1.25", 0))
        self.assertTrue(sockets[0].closed)
        self.assertEqual(sockets[1].bound, ("192.168.1.99", 0))
        self.assertTrue(sockets[1].closed)

    def test_set_nic_wakes_runner_and_rebinds_immediately(self):
        """运行中换网卡必须立即重绑并关闭旧套接字，而不是等满一个刷新周期。"""
        endpoints = {
            "WLAN": ("WLAN", "192.168.1.25", "192.168.1.255"),
            "以太网": ("以太网", "10.0.0.8", "10.0.0.255"),
        }
        sockets: list[FakeSocket] = []

        def make_socket(local_ip: str) -> FakeSocket:
            sockets.append(_bind_fake_socket(local_ip))
            return sockets[-1]

        runner = MetricsRunner(
            refresh_s=2.0,
            nic="WLAN",
            resolve_endpoint=lambda nic: endpoints[nic],
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=make_socket,
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        runner.start()
        try:
            self.assertTrue(
                _wait_until(lambda: len(sockets) == 1 and bool(sockets[0].sent))
            )
            runner.set_nic("以太网")
            # 刷新周期为 2 秒，能在 1 秒内完成重绑，说明是被 set_nic 唤醒的。
            self.assertTrue(_wait_until(lambda: len(sockets) >= 2, timeout=1.0))
            status = runner.status()
            self.assertEqual(status["nic"], "以太网")
            self.assertEqual(status["active_nic"], "以太网")
            self.assertEqual(status["local_ip"], "10.0.0.8")
            self.assertEqual(status["broadcast"], "10.0.0.255")
            self.assertTrue(sockets[0].closed)
            self.assertEqual(sockets[1].bound, ("10.0.0.8", 0))
        finally:
            runner.stop()

    def test_stop_wakes_paused_runner_promptly(self):
        """暂停中的线程必须被 stop 立即唤醒，不能挂到 join 的 5 秒超时。"""
        runner = MetricsRunner(
            refresh_s=1.0,
            resolve_endpoint=lambda _nic: ("WLAN", "192.168.1.25", "192.168.1.255"),
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=lambda local_ip: _bind_fake_socket(local_ip),
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        runner.set_paused(True)
        runner.start()
        try:
            self.assertTrue(_wait_until(lambda: runner.status()["running"]))
            time.sleep(0.05)
            started_at = time.monotonic()
            runner.stop()
            self.assertLess(time.monotonic() - started_at, 1.0)
        finally:
            runner.stop()
        self.assertFalse(runner.status()["running"])

    def test_runner_sends_and_pauses_cleanly(self):
        """发送目标、协议内容正确；暂停后立即停发，停止后关闭套接字。"""
        endpoint = ("WLAN", "192.168.1.25", "192.168.1.255")
        sock = _bind_fake_socket("192.168.1.25")
        runner = MetricsRunner(
            refresh_s=0.03,
            resolve_endpoint=lambda _nic: endpoint,
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=lambda _ip: sock,
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        runner.start()
        try:
            self.assertTrue(_wait_until(lambda: bool(sock.sent)))

            runner.set_paused(True)
            # 给“已经在发送途中”的那一拍留出落地时间，再确认完全停发。
            time.sleep(0.15)
            paused_count = len(sock.sent)
            time.sleep(0.25)
            self.assertEqual(len(sock.sent), paused_count)
            self.assertTrue(runner.status()["paused"])
            self.assertEqual(runner.status()["sent"], paused_count)

            runner.set_paused(False)
            self.assertTrue(_wait_until(lambda: len(sock.sent) > paused_count))
        finally:
            runner.stop()

        self.assertFalse(runner.status()["running"])
        self.assertTrue(sock.closed)
        for packet, destination in sock.sent:
            self.assertEqual(destination, ("192.168.1.255", 8765))
        self.assertEqual(decode_packet(sock.sent[0][0])["cpu"], 22.0)
        sequences = [decode_packet(packet)["seq"] for packet, _ in sock.sent]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(sequences[0], 0)

    def test_send_failure_clears_endpoint_and_recovers(self):
        """发送 OSError 必须记录原因、关闭套接字并清空端点，下一拍自动恢复。"""
        endpoint = ("WLAN", "192.168.1.25", "192.168.1.255")
        sockets: list[FakeSocket] = []

        def make_socket(local_ip: str) -> FakeSocket:
            # 只让第一个套接字失败一次，之后恢复发送，验证重试链路完整可走通。
            sockets.append(_bind_fake_socket(local_ip, fail_first=0 if sockets else 1))
            return sockets[-1]

        runner = MetricsRunner(
            refresh_s=0.05,
            resolve_endpoint=lambda _nic: endpoint,
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=make_socket,
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        runner.start()
        try:
            self.assertTrue(
                _wait_until(lambda: runner.status()["last_error"] is not None)
            )
            status = runner.status()
            self.assertIn("发送失败", status["last_error"])
            self.assertEqual(status["sent"], 0)
            self.assertIsNone(status["active_nic"])
            self.assertIsNone(status["local_ip"])
            self.assertIsNone(status["broadcast"])
            self.assertTrue(sockets[0].closed)

            self.assertTrue(
                _wait_until(lambda: len(sockets) >= 2 and bool(sockets[-1].sent))
            )
            self.assertTrue(
                _wait_until(lambda: runner.status()["last_error"] is None)
            )
        finally:
            runner.stop()
        # stop() 已 join 线程，此处两份计数不会再变化，可以安全比对。
        self.assertEqual(runner.status()["sent"], len(sockets[-1].sent))
        self.assertGreaterEqual(runner.status()["sent"], 1)

    def test_status_exposes_stable_key_set(self):
        """status() 的键集合是界面契约：只能新增，不能改名或消失。"""
        runner = MetricsRunner()
        try:
            self.assertEqual(
                set(runner.status()),
                {
                    "running",
                    "paused",
                    "refresh_s",
                    "nic",
                    "active_nic",
                    "local_ip",
                    "broadcast",
                    "seq",
                    "sent",
                    "last_error",
                },
            )
        finally:
            runner.stop()

    def test_set_refresh_s_clamps_and_rejects_invalid(self):
        """刷新间隔按 0.2–2.5 秒收敛；非正数与非有限值直接拒绝。"""
        runner = MetricsRunner()
        try:
            self.assertEqual(runner.set_refresh_s(0.05), 0.2)
            self.assertEqual(runner.set_refresh_s(0.5), 0.5)
            self.assertEqual(runner.set_refresh_s(1.0), 1.0)
            self.assertEqual(runner.set_refresh_s(2.0), 2.0)
            self.assertEqual(runner.set_refresh_s(9.0), 2.5)
            for bad in (0, -1, float("nan"), float("inf"), True, "1.0", None):
                with self.subTest(value=bad):
                    with self.assertRaises(ValueError):
                        runner.set_refresh_s(bad)
        finally:
            runner.stop()

    def test_constructor_validation_rejects_bad_inputs(self):
        """非法刷新间隔、端口与网卡名必须在构造期拒绝，避免线程起来才崩。"""
        for bad in (0, -1, float("nan"), float("inf"), True, "1.0", None):
            with self.subTest(refresh_s=bad):
                with self.assertRaises(ValueError):
                    MetricsRunner(refresh_s=bad)
        for bad in (0, 65536, -1, True, "8765", None):
            with self.subTest(port=bad):
                with self.assertRaises(ValueError):
                    MetricsRunner(port=bad)
        for bad in ("", "   ", None, 123):
            with self.subTest(nic=bad):
                with self.assertRaises(ValueError):
                    MetricsRunner(nic=bad)

    def test_stop_is_idempotent_and_start_after_stop_works(self):
        """重复 stop 不报错；停止后再次 start 可恢复发送。"""
        endpoint = ("WLAN", "192.168.1.25", "192.168.1.255")
        socket_batches: list[FakeSocket] = []

        def make_socket(_local_ip: str) -> FakeSocket:
            socket_batches.append(_bind_fake_socket(_local_ip))
            return socket_batches[-1]

        runner = MetricsRunner(
            refresh_s=0.03,
            resolve_endpoint=lambda _nic: endpoint,
            collector_factory=lambda _nic: FakeCollector(),
            socket_factory=make_socket,
            wall_clock=lambda: 1_700_000_000.0,
            label_resolver=_fake_labels,
        )
        runner.start()
        self.assertTrue(
            _wait_until(lambda: len(socket_batches) == 1 and bool(socket_batches[0].sent))
        )
        runner.stop()
        runner.stop()
        self.assertFalse(runner.status()["running"])

        before = len(socket_batches)
        runner.start()
        try:
            self.assertTrue(
                _wait_until(
                    lambda: len(socket_batches) > before
                    and bool(socket_batches[-1].sent)
                )
            )
        finally:
            runner.stop()
        self.assertTrue(socket_batches[-1].closed)


if __name__ == "__main__":
    unittest.main()
