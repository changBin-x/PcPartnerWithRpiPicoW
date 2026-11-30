"""设备链路（UDP 心跳、USB CDC 与 SoftAP 编排）的单元测试。

覆盖五条主链路：

1. 临时端口绑定、HBEAT 解析、主题/天气下发与参数校验；
2. 探测只认探测后到达的新心跳，不把 25 秒内的缓存在线状态当成本次响应；
3. 后台监听线程启动即发 probe，并按间隔持续保活；
4. USB CDC（VID 2E8A）枚举、``@PRV:`` 行协议与串口指令；
5. SoftAP 无网卡兜底、WLANProfile XML 转义与临时文件清理。

所有网络、串口与 netsh 调用都通过注入假实现隔离：测试期间绝不监听
本机 8765 端口、不打开真实串口、不改动本机 Wi-Fi 配置。
"""

import json
import os
import queue
import socket
import subprocess
import threading
import time
import unittest
from dataclasses import FrozenInstanceError, dataclass
from pathlib import Path
from unittest import mock

from companion import device_link
from companion.device_link import (
    DEVICE_UDP_PORT,
    HBEAT_ONLINE_TTL_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    PICO_USB_VID,
    DeviceLink,
    DeviceStatus,
    SoftapWifiHelper,
    find_pico_usb_ports,
    parse_prv_response_line,
)
from companion.weather import WeatherSnapshot


def _hbeat(**overrides):
    """构造一条合法的 HBEAT JSON 字节串，允许按需覆盖字段。"""
    payload = {"hb": 1, "th": 0, "fw": "1.5.0", "rssi": -58, "mode": 1}
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _weather_snapshot():
    """构造测试用天气快照：9.4 ℃ 应按固件规则四舍五入为 9。"""
    return WeatherSnapshot(
        city="扬州",
        weather="雾",
        temperature=9.4,
        wmo_code=45,
        compat_code=45,
        ts=1764000000,
    )


class FakeSocket:
    """可注入的 UDP 假套接字。

    记录绑定、选项、发送与超时设置；``recvfrom`` 从队列取数据，
    队列为空时按毫秒级轮询后抛出 ``socket.timeout``，既模拟真实超时，
    又让测试线程能及时响应 ``close()``。
    """

    def __init__(self, *, respond_to_probe=False, probe_reply=None):
        """初始化空队列与默认 0.5 秒超时。"""
        self.bound = []
        self.options = []
        self.sent = []
        self.sent_at = []
        self.timeouts = []
        self.closed = False
        self.respond_to_probe = respond_to_probe
        self.probe_reply = probe_reply
        self.fail_send = False
        self.send_attempts = 0
        self.fail_recv = False
        self.recv_errors = 0
        self._queue = queue.Queue()
        self._timeout = 0.5
        self._lock = threading.Lock()

    def bind(self, address):
        """记录绑定地址。"""
        self.bound.append(address)

    def setsockopt(self, level, option, value):
        """记录套接字选项。"""
        self.options.append((level, option, value))

    def settimeout(self, value):
        """记录超时值。"""
        self._timeout = value
        self.timeouts.append(value)

    def gettimeout(self):
        """返回当前超时值。"""
        return self._timeout

    def queue_datagram(self, data, address=("192.168.1.50", 8765)):
        """向接收队列放入一条数据报。"""
        self._queue.put((data, address))

    def sendto(self, data, address):
        """记录发送内容；按需把 probe 自动转成一条 HBEAT 应答。"""
        with self._lock:
            self.send_attempts += 1
        if self.fail_send:
            raise OSError("send failed")
        with self._lock:
            self.sent.append((data, address))
            self.sent_at.append(time.monotonic())
            if not self.respond_to_probe or not self.probe_reply:
                return len(data)
            try:
                payload = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return len(data)
            if payload.get("c") == "probe":
                self._queue.put((self.probe_reply, ("192.168.1.50", 8765)))
        return len(data)

    def recvfrom(self, bufsize):
        """从队列取数据；按需模拟瞬时 recvfrom 错误，空队列 10ms 轮询超时。"""
        if self.closed:
            raise OSError("socket closed")
        if self.fail_recv:
            self.recv_errors += 1
            raise OSError("WSAECONNRESET")
        wait = self._timeout if self._timeout is not None else 0.5
        try:
            return self._queue.get(timeout=min(wait, 0.01))
        except queue.Empty:
            raise socket.timeout("timed out")

    def close(self):
        """标记套接字已关闭。"""
        self.closed = True


class RawSocket:
    """用于验证 ``_default_ephemeral_socket`` 的裸套接字记录器。"""

    def __init__(self):
        """初始化空记录。"""
        self.bound = []
        self.options = []
        self.timeouts = []
        self.closed = False

    def setsockopt(self, level, option, value):
        """记录选项设置。"""
        self.options.append((level, option, value))

    def bind(self, address):
        """记录绑定地址。"""
        self.bound.append(address)

    def settimeout(self, value):
        """记录超时设置。"""
        self.timeouts.append(value)

    def close(self):
        """标记已关闭。"""
        self.closed = True


class BindFailingRawSocket(RawSocket):
    """绑定必然失败的裸套接字，用于验证失败时关闭句柄。"""

    def bind(self, address):
        """抛出 OSError，模拟端口被占用或权限不足。"""
        raise OSError("bind failed")


class SetsockoptFailingRawSocket(RawSocket):
    """设置套接字选项必然失败的裸套接字。"""

    def setsockopt(self, level, option, value):
        """抛出 OSError，模拟 SO_BROADCAST 设置失败。"""
        raise OSError("setsockopt failed")


class FakePort:
    """pyserial ``ListPortInfo`` 的最小替身。"""

    def __init__(self, device, vid, description="", serial_number=""):
        """保存枚举字段。"""
        self.device = device
        self.vid = vid
        self.description = description
        self.serial_number = serial_number


class FakeSerial:
    """串口最小替身：按行返回预设响应并记录写入内容。"""

    def __init__(self, lines):
        """保存待返回的字节行。"""
        self.lines = list(lines)
        self.written = b""
        self.closed = False

    def write(self, data):
        """记录写入内容。"""
        self.written += data
        return len(data)

    def flush(self):
        """空实现，与真实串口 API 对齐。"""

    def readline(self):
        """返回下一行；没有更多数据时返回空字节串。"""
        if self.lines:
            return self.lines.pop(0)
        return b""

    def close(self):
        """标记串口已关闭。"""
        self.closed = True


@dataclass
class NetshReply:
    """netsh 假返回：返回码、标准输出与标准错误。"""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


class FakeNetsh:
    """按调用顺序返回预设结果的 netsh 假实现。"""

    def __init__(self, replies=None):
        """保存返回队列并初始化调用记录。"""
        self.replies = list(replies or [])
        self.calls = []
        self.profile_path = ""
        self.profile_xml = ""

    def __call__(self, args):
        """记录命令；遇到 add profile 时读取临时 XML 供断言。"""
        self.calls.append(list(args))
        if args[:3] == ["wlan", "add", "profile"]:
            for item in args:
                if item.startswith("filename="):
                    self.profile_path = item.split("=", 1)[1]
                    # newline="" 关闭换行翻译：文件里若混入 CRLF 会原样
                    # 保留，保证“XML 只含 LF”的断言在 Windows 上真实有效。
                    with open(
                        self.profile_path, encoding="utf-8", newline=""
                    ) as handle:
                        self.profile_xml = handle.read()
                    break
        reply = self.replies.pop(0) if self.replies else NetshReply()
        return subprocess.CompletedProcess(
            args, reply.returncode, reply.stdout, reply.stderr
        )


class FlakyNetsh(FakeNetsh):
    """执行 disconnect 时抛 OSError 的 netsh 假实现。"""

    def __call__(self, args):
        """记录命令，并在断开连接时模拟 netsh 崩溃。"""
        self.calls.append(list(args))
        if args[:2] == ["wlan", "disconnect"]:
            raise OSError("netsh crashed")
        return subprocess.CompletedProcess(args, 0, "", "")


class EphemeralSocketTests(unittest.TestCase):
    """验证默认 UDP 套接字只绑定临时端口并正确清理失败句柄。"""

    def test_default_socket_binds_port_zero_and_sets_broadcast(self):
        """默认套接字必须绑定 ``('', 0)``，绝不能占用设备端口 8765。"""
        raw = RawSocket()
        with mock.patch.object(device_link.socket, "socket", return_value=raw):
            sock = device_link._default_ephemeral_socket()

        self.assertIs(sock, raw)
        self.assertEqual(raw.bound, [("", 0)])
        self.assertEqual(
            raw.options, [(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)]
        )
        self.assertEqual(raw.timeouts, [0.5])
        self.assertFalse(raw.closed)

    def test_default_socket_closes_when_bind_fails(self):
        """绑定失败时必须关闭套接字，避免句柄泄漏。"""
        raw = BindFailingRawSocket()
        with mock.patch.object(device_link.socket, "socket", return_value=raw):
            with self.assertRaises(OSError):
                device_link._default_ephemeral_socket()

        self.assertTrue(raw.closed)
        self.assertEqual(raw.timeouts, [])

    def test_default_socket_closes_when_setsockopt_fails(self):
        """SO_BROADCAST 设置失败时必须关闭套接字，且不进入 bind。"""
        raw = SetsockoptFailingRawSocket()
        with mock.patch.object(device_link.socket, "socket", return_value=raw):
            with self.assertRaises(OSError):
                device_link._default_ephemeral_socket()

        self.assertTrue(raw.closed)
        self.assertEqual(raw.bound, [])
        self.assertEqual(raw.timeouts, [])


class DefaultBroadcastIpTests(unittest.TestCase):
    """验证广播地址优先复用统一的自动选网结果。"""

    def test_uses_selected_nic_broadcast_when_tun_hijacks_route(self):
        """TUN 抢走默认路由时，广播地址必须取自选网结果而不是 198.18.0.x。

        现场场景：FlClash 把 ``0.0.0.0/0`` 指向 ``198.18.0.1``，旧实现
        用 ``connect("223.5.5.5", 53)`` 探测出口地址，于是把 CTL/probe 发到
        ``198.18.0.3``，Pico W 一条都收不到。修复后必须直接用
        ``select_active_interface("auto")`` 给出的定向广播地址，且不再做
        无谓的 UDP 探测。
        """
        selected = ("以太网", "192.168.10.9", "192.168.10.255")
        with mock.patch(
            "companion.metrics_runner.select_active_interface",
            return_value=selected,
        ) as selector, mock.patch.object(
            device_link.socket, "socket"
        ) as socket_factory:
            self.assertEqual(
                device_link._default_broadcast_ip(), "192.168.10.255"
            )

        selector.assert_called_once_with("auto")
        socket_factory.assert_not_called()

    def test_falls_back_to_limited_broadcast_when_selection_fails(self):
        """选网失败且探测套接字也建不起来时，退回受限广播而不是抛错。"""
        with mock.patch(
            "companion.metrics_runner.select_active_interface",
            side_effect=RuntimeError("没有可用网卡"),
        ), mock.patch.object(
            device_link.socket, "socket", side_effect=OSError("无网络")
        ):
            self.assertEqual(
                device_link._default_broadcast_ip(), "255.255.255.255"
            )


class DeviceLinkTests(unittest.TestCase):
    """验证心跳、探测、控制下发、USB 串口与 SoftAP 指令。"""

    def setUp(self):
        """为每个用例创建隔离的假套接字与设备链路。"""
        self.sock = FakeSocket()
        self.link = DeviceLink(
            socket_factory=lambda: self.sock,
            broadcast_ip_fn=lambda: "192.168.1.255",
        )
        self.addCleanup(self.link.close)

    def _wait_until(self, predicate, timeout=2.0):
        """轮询等待条件成立，返回是否在超时前成立。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return False

    def test_ephemeral_socket_binds_port_zero_and_parses_hbeat(self):
        """探测收到 HBEAT 后应更新在线状态，并按设备 IP 下发控制包。"""
        self.assertEqual(DEVICE_UDP_PORT, 8765)
        self.assertEqual(PICO_USB_VID, 0x2E8A)
        self.assertEqual(HBEAT_ONLINE_TTL_SECONDS, 25.0)
        self.assertEqual(KEEPALIVE_INTERVAL_SECONDS, 10.0)

        sock = self.sock
        sock.queue_datagram(_hbeat())
        self.assertTrue(self.link.probe(timeout_s=0.2))

        status = self.link.status()
        self.assertTrue(status.online)
        self.assertEqual(status.theme_id, 0)
        self.assertEqual(status.fw, "1.5.0")
        self.assertEqual(status.ip, "192.168.1.50")
        self.assertEqual(status.mode, 1)
        self.assertEqual(status.rssi, -58)
        self.assertGreater(status.last_seen_at, 0.0)

        self.link.send_theme(0)
        self.assertEqual(
            sock.sent[-1],
            (b'{"c":"theme","id":0}', ("192.168.1.50", DEVICE_UDP_PORT)),
        )

        self.link.send_weather(_weather_snapshot())
        self.assertEqual(
            sock.sent[-1][0].decode("utf-8"),
            '{"c":"wx","t":9,"wt":"雾","city":"扬州","ts":1764000000}',
        )
        self.assertEqual(sock.sent[-1][1], ("192.168.1.50", DEVICE_UDP_PORT))

        for temp, expected_t in ((8.5, 8), (-2.5, -2), (-3.7, -4)):
            with self.subTest(temp=temp):
                self.link.send_weather(
                    WeatherSnapshot(
                        city="扬州",
                        weather="雾",
                        temperature=temp,
                        wmo_code=45,
                        compat_code=45,
                        ts=1764000000,
                    )
                )
                self.assertEqual(
                    json.loads(sock.sent[-1][0].decode("utf-8"))["t"],
                    expected_t,
                )

        # 超长中文城市/天气应按 UTF-8 边界截断到 <= 24 字节，防止固件整包拒收。
        self.link.send_weather(
            WeatherSnapshot(
                city="乌鲁木齐市高新技术产业开发区",
                weather="强雷阵雨伴短时冰雹大风",
                temperature=15.0,
                wmo_code=95,
                compat_code=95,
                ts=1764000000,
            )
        )
        wx_sent = json.loads(sock.sent[-1][0].decode("utf-8"))
        self.assertLessEqual(len(wx_sent["city"].encode("utf-8")), 24)
        self.assertLessEqual(len(wx_sent["wt"].encode("utf-8")), 24)

        for invalid in (1, 9, -1, True, "2", 1.5):
            with self.subTest(theme=invalid):
                with self.assertRaises(ValueError):
                    self.link.send_theme(invalid)

    def test_device_status_defaults_match_protocol(self):
        """DeviceStatus 默认值必须与固件协议一致。"""
        status = DeviceStatus()
        self.assertFalse(status.online)
        self.assertEqual(status.theme_id, 0)
        self.assertEqual(status.fw, "")
        self.assertEqual(status.rssi, 0)
        self.assertEqual(status.mode, 2)
        self.assertEqual(status.ip, "")
        self.assertEqual(status.last_seen_at, 0.0)

    def test_device_status_is_frozen(self):
        """DeviceStatus 不可变：写字段必须抛 FrozenInstanceError。"""
        status = DeviceStatus(online=True, theme_id=0)
        with self.assertRaises(FrozenInstanceError):
            status.theme_id = 1

    def test_probe_ignores_stale_cached_online_and_waits_for_fresh_hbeat(self):
        """缓存在线不得冒充探测成功；只有探测后到达的新心跳才算数。"""
        self.link.start_listener()
        self.sock.queue_datagram(_hbeat())
        self.assertTrue(self._wait_until(lambda: self.link.status().online))

        started = time.monotonic()
        self.assertFalse(self.link.probe(timeout_s=0.12))
        self.assertGreaterEqual(time.monotonic() - started, 0.1)

        self.sock.respond_to_probe = True
        self.sock.probe_reply = _hbeat(fw="1.6.0", th=0)
        self.assertTrue(self.link.probe(timeout_s=0.3))
        status = self.link.status()
        self.assertEqual(status.fw, "1.6.0")
        self.assertEqual(status.theme_id, 0)

    def test_listener_sends_periodic_probe_keepalive(self):
        """监听线程启动即发 probe，并按 keepalive_interval_s 再次发送。"""
        sock = FakeSocket()
        link = DeviceLink(
            socket_factory=lambda: sock,
            broadcast_ip_fn=lambda: "192.168.1.255",
            keepalive_interval_s=0.05,
        )
        self.addCleanup(link.close)
        link.start_listener()

        self.assertTrue(
            self._wait_until(
                lambda: sum(
                    1
                    for data, _addr in sock.sent
                    if json.loads(data.decode("utf-8")).get("c") == "probe"
                )
                >= 2
            )
        )
        probes = [
            (data, addr, sent_at)
            for (data, addr), sent_at in zip(sock.sent, sock.sent_at)
            if json.loads(data.decode("utf-8")).get("c") == "probe"
        ]
        self.assertGreaterEqual(len(probes), 2)
        self.assertEqual(json.loads(probes[0][0]), {"c": "probe"})
        self.assertEqual(probes[0][1], ("192.168.1.255", DEVICE_UDP_PORT))
        self.assertGreaterEqual(probes[1][2] - probes[0][2], 0.04)

    def test_rx_loop_survives_transient_keepalive_send_error(self):
        """首次 probe 发送抛 OSError 不得终止线程，后续保活与收包照常。"""
        sock = FakeSocket()
        sock.fail_send = True
        link = DeviceLink(
            socket_factory=lambda: sock,
            broadcast_ip_fn=lambda: "192.168.1.255",
            keepalive_interval_s=0.05,
        )
        self.addCleanup(link.close)
        link.start_listener()
        thread = link._thread
        self.assertIsNotNone(thread)

        # 至少发生一次失败的发送尝试，且接收线程仍然存活。
        self.assertTrue(self._wait_until(lambda: sock.send_attempts >= 1))
        self.assertTrue(thread.is_alive())
        self.assertEqual(sock.sent, [])

        # 故障恢复后，保活必须继续按周期发出（至少两次）。
        sock.fail_send = False
        self.assertTrue(
            self._wait_until(
                lambda: sum(
                    1
                    for data, _addr in sock.sent
                    if json.loads(data.decode("utf-8")).get("c") == "probe"
                )
                >= 2
            )
        )
        self.assertTrue(thread.is_alive())

        # 接收路径仍在运行：后续 HBEAT 能被正常吸收。
        sock.queue_datagram(_hbeat(fw="1.7.0"))
        self.assertTrue(self._wait_until(lambda: link.status().online))
        self.assertEqual(link.status().fw, "1.7.0")

    def test_rx_loop_survives_transient_recvfrom_error(self):
        """监听线程在 recvfrom 遇到瞬时 OSError（如 WSAECONNRESET）时不得退出。"""
        sock = FakeSocket()
        sock.fail_recv = True
        link = DeviceLink(
            socket_factory=lambda: sock,
            broadcast_ip_fn=lambda: "192.168.1.255",
            keepalive_interval_s=0.05,
        )
        self.addCleanup(link.close)

        link.start_listener()
        thread = link._thread
        self.assertIsNotNone(thread)
        self.assertTrue(self._wait_until(lambda: sock.recv_errors >= 1))
        self.assertTrue(thread.is_alive())

        sock.fail_recv = False
        sock.queue_datagram(_hbeat(fw="1.8.0"))
        self.assertTrue(self._wait_until(lambda: link.status().online))
        self.assertEqual(link.status().fw, "1.8.0")

    def test_usb_cdc_scanner_and_prv_framing(self):
        """VID 2E8A 过滤、@PRV 行解析与串口指令噪声跳过。"""
        ports = [
            FakePort("COM7", PICO_USB_VID, "Pico", "E660"),
            FakePort("COM3", 0x1234, "Other", "0001"),
            FakePort("COM9", None, "Unknown", ""),
        ]
        found = find_pico_usb_ports(comports_fn=lambda: ports)
        self.assertEqual([item["device"] for item in found], ["COM7"])
        self.assertEqual(found[0]["description"], "Pico")

        def broken_enumeration():
            """模拟 pyserial 枚举失败。"""
            raise OSError("enumeration failed")

        self.assertEqual(find_pico_usb_ports(comports_fn=broken_enumeration), [])

        self.assertIsNone(parse_prv_response_line("boot: ok"))
        self.assertIsNone(parse_prv_response_line("@PRV:{not json"))
        self.assertIsNone(parse_prv_response_line("@PRV:[1,2]"))
        self.assertIsNone(parse_prv_response_line("@PRV:null"))
        self.assertIsNone(parse_prv_response_line("@PRV:"))
        self.assertEqual(
            parse_prv_response_line('  @PRV:{"prv":"info"} \r\n'),
            {"prv": "info"},
        )

        serial = FakeSerial(
            [
                b"[boot] ready\n",
                b"ordinary log line\n",
                b'@PRV:{"prv":"info","fw":"1.5.0"}\r\n',
            ]
        )
        opened_ports = []

        def serial_factory(port):
            """记录打开的串口名并返回假串口。"""
            opened_ports.append(port)
            return serial

        result = DeviceLink.usb_command(
            "COM7", {"prv": "info"}, timeout_s=0.5, serial_factory=serial_factory
        )
        self.assertEqual(result, {"prv": "info", "fw": "1.5.0"})
        self.assertEqual(opened_ports, ["COM7"])
        self.assertEqual(serial.written, b'{"prv":"info"}\n')
        self.assertTrue(serial.closed)

        timeout_serial = FakeSerial([])
        timed_out = DeviceLink.usb_command(
            "COM7",
            {"prv": "info"},
            timeout_s=0.05,
            serial_factory=lambda _port: timeout_serial,
        )
        self.assertEqual(timed_out.get("prv"), "error")
        self.assertIs(timed_out.get("ok"), False)
        self.assertTrue(timeout_serial.closed)

    def test_find_pico_usb_ports_returns_empty_when_pyserial_missing(self):
        """pyserial 未安装时按文档返回空列表，不向上抛 ImportError。"""
        with mock.patch.object(
            device_link,
            "_default_comports",
            side_effect=ImportError("pyserial missing"),
        ):
            self.assertEqual(find_pico_usb_ports(), [])

    def test_malformed_hbeat_and_out_of_range_fields_are_ignored(self):
        """坏 JSON、错误 hb 与越界字段不得崩溃，也不得污染状态。"""
        addr = ("192.168.1.50", 8765)
        for payload in (
            b"",
            b"not-json",
            b'{"hb": 1',
            b"[]",
            b'{"hb": 2}',
            b'{"hb": true}',
            b'{"hb": "1"}',
        ):
            with self.subTest(payload=payload):
                self.assertFalse(self.link._handle_datagram(payload, addr))

        self.assertTrue(self.link._handle_datagram(_hbeat(), addr))
        self.assertEqual(self.link.status().theme_id, 0)

        self.assertTrue(
            self.link._handle_datagram(
                _hbeat(th=99, mode=9, rssi="loud", fw=123), addr
            )
        )
        status = self.link.status()
        self.assertEqual(status.theme_id, 0)
        self.assertEqual(status.mode, 1)
        self.assertEqual(status.rssi, -58)
        self.assertEqual(status.fw, "1.5.0")

        self.assertTrue(self.link._handle_datagram(_hbeat(th=True), addr))
        self.assertEqual(self.link.status().theme_id, 0)

    def test_status_expires_after_ttl(self):
        """最后心跳超过 25 秒后，status() 必须自行判定离线。"""
        now = [1000.0]
        sock = FakeSocket()
        link = DeviceLink(
            socket_factory=lambda: sock,
            broadcast_ip_fn=lambda: "192.168.1.255",
            clock_fn=lambda: now[0],
        )
        self.addCleanup(link.close)

        self.assertTrue(link.status().last_seen_at == 0.0)
        self.assertTrue(link._handle_datagram(_hbeat(), ("192.168.1.50", 8765)))
        self.assertTrue(link.status().online)

        now[0] += HBEAT_ONLINE_TTL_SECONDS - 0.1
        self.assertTrue(link.status().online)

        now[0] += 0.2
        self.assertFalse(link.status().online)

    def test_concurrent_sends_are_serialized_and_close_releases_socket(self):
        """并发下发不得丢包或抛错；close() 幂等并释放套接字。"""
        errors = []
        barrier = threading.Barrier(8)

        def worker(index):
            """等待栅栏后并发发送主题或天气。"""
            try:
                barrier.wait(timeout=2.0)
                if index % 2:
                    self.link.send_theme(0)
                else:
                    self.link.send_weather(_weather_snapshot())
            except Exception as exc:  # 测试线程需收集所有异常供主线程断言。
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(index,)) for index in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(self.sock.sent), 8)
        self.link.close()
        self.assertTrue(self.sock.closed)
        self.link.close()
        self.assertFalse(self.link.status().online)

    def test_send_error_propagates_without_closing_owner_socket(self):
        """发送失败向上抛出 OSError，但套接字仍归 DeviceLink 所有。"""
        self.sock.fail_send = True
        with self.assertRaises(OSError):
            self.link.send_theme(0)
        self.assertFalse(self.sock.closed)
        self.link.close()
        self.assertTrue(self.sock.closed)

    def test_softap_command_uses_unicast_and_closes_socket(self):
        """SoftAP 指令必须发往 192.168.4.1:8765 并安全关闭临时套接字。"""
        sock = FakeSocket()
        sock.queue_datagram(
            b'@PRV:{"prv":"info","fw":"1.5.0"}', ("192.168.4.1", 8765)
        )
        with mock.patch.object(
            device_link, "_default_ephemeral_socket", return_value=sock
        ):
            result = DeviceLink.softap_command({"prv": "info"}, timeout_s=0.2)

        self.assertEqual(result, {"prv": "info", "fw": "1.5.0"})
        self.assertEqual(
            sock.sent[0], (b'{"prv":"info"}', ("192.168.4.1", DEVICE_UDP_PORT))
        )
        self.assertTrue(sock.closed)

    def test_softap_command_closes_socket_on_send_error(self):
        """SoftAP 发送失败返回错误字典且不泄漏套接字。"""
        sock = FakeSocket()
        sock.fail_send = True
        with mock.patch.object(
            device_link, "_default_ephemeral_socket", return_value=sock
        ):
            result = DeviceLink.softap_command({"prv": "info"}, timeout_s=0.1)

        self.assertEqual(result.get("prv"), "error")
        self.assertIs(result.get("ok"), False)
        self.assertTrue(sock.closed)


class SoftapWifiHelperTests(unittest.TestCase):
    """验证无网卡兜底、WLANProfile 生成与失败恢复。"""

    CONNECTED_OUTPUT = (
        "There is 1 interface on the system:\n"
        "    Name                   : Wi-Fi\n"
        "    State                  : connected\n"
        "    SSID                   : Home-2.4G\n"
        "    BSSID                  : aa:bb:cc:dd:ee:ff\n"
    )

    def test_no_wifi_adapter_requires_manual_action(self):
        """没有无线接口时返回 manual_required，不尝试导入配置。"""
        netsh = FakeNetsh(
            [NetshReply(0, "There is no wireless interface on the system.\n")]
        )
        helper = SoftapWifiHelper(netsh_fn=netsh)

        self.assertEqual(helper.has_wifi_adapter(), (False, ""))
        result = helper.connect_softap("桌面伴侣-ABCD")

        self.assertFalse(result["ok"])
        self.assertTrue(result["manual_required"])
        self.assertEqual(result["previous_ssid"], "")
        self.assertFalse(
            any(call[:3] == ["wlan", "add", "profile"] for call in netsh.calls)
        )

        failing = FakeNetsh([NetshReply(1, "", "netsh error")])
        self.assertEqual(
            SoftapWifiHelper(netsh_fn=failing).has_wifi_adapter(), (False, "")
        )

    def test_no_wifi_adapter_detected_from_chinese_output(self):
        """中文“没有无线接口”输出必须被 connect_softap 识别为无网卡。"""
        netsh = FakeNetsh(
            [
                NetshReply(0, "没有无线接口。\n"),
                NetshReply(0, "没有无线接口。\n"),
            ]
        )
        helper = SoftapWifiHelper(netsh_fn=netsh)

        self.assertEqual(helper.has_wifi_adapter(), (False, ""))
        result = helper.connect_softap("桌面伴侣-ABCD")

        self.assertFalse(result["ok"])
        self.assertTrue(result["manual_required"])
        self.assertEqual(result["previous_ssid"], "")
        self.assertFalse(
            any(call[:3] == ["wlan", "add", "profile"] for call in netsh.calls)
        )

    def test_connect_softap_escapes_xml_and_cleans_temp_file(self):
        """特殊字符必须转义、SSID 用 UTF-8 十六进制表示、临时 XML 删除。"""
        ap_ssid = "桌面伴侣-A&B<C>"
        netsh = FakeNetsh(
            [
                NetshReply(0, self.CONNECTED_OUTPUT),
                NetshReply(0, "", ""),
                NetshReply(0, "", ""),
            ]
        )
        helper = SoftapWifiHelper(netsh_fn=netsh)

        result = helper.connect_softap(ap_ssid)

        self.assertTrue(result["ok"])
        self.assertFalse(result["manual_required"])
        self.assertEqual(result["previous_ssid"], "Home-2.4G")
        self.assertIn("<name>桌面伴侣-A&amp;B&lt;C&gt;</name>", netsh.profile_xml)
        expected_hex = ap_ssid.encode("utf-8").hex().upper()
        self.assertIn(f"<hex>{expected_hex}</hex>", netsh.profile_xml)
        self.assertIn("<authentication>open</authentication>", netsh.profile_xml)
        self.assertIn("<encryption>none</encryption>", netsh.profile_xml)
        self.assertNotIn("\r\n", netsh.profile_xml)
        self.assertFalse(Path(netsh.profile_path).exists())

        self.assertTrue(
            any(
                call[:2] == ["wlan", "connect"]
                and f"name={ap_ssid}" in call
                and f"ssid={ap_ssid}" in call
                for call in netsh.calls
            )
        )

    def test_connect_softap_restores_previous_network_on_connect_failure(self):
        """连接失败应断开热点、删除配置并回连原网络。"""
        netsh = FakeNetsh(
            [
                NetshReply(0, self.CONNECTED_OUTPUT),
                NetshReply(0, "", ""),
                NetshReply(1, "", "connect failed"),
            ]
        )
        helper = SoftapWifiHelper(netsh_fn=netsh)

        result = helper.connect_softap("AP-1")

        self.assertFalse(result["ok"])
        self.assertFalse(result["manual_required"])
        self.assertEqual(result["previous_ssid"], "Home-2.4G")
        self.assertFalse(Path(netsh.profile_path).exists())
        self.assertTrue(any(call[:2] == ["wlan", "disconnect"] for call in netsh.calls))
        self.assertTrue(
            any(
                call[:3] == ["wlan", "delete", "profile"] and "name=AP-1" in call
                for call in netsh.calls
            )
        )
        self.assertTrue(
            any(
                call[:2] == ["wlan", "connect"] and "name=Home-2.4G" in call
                for call in netsh.calls
            )
        )

    def test_connect_softap_cleans_temp_file_when_add_profile_fails(self):
        """导入配置失败只清理临时文件，不得断开用户当前网络。"""
        netsh = FakeNetsh(
            [
                NetshReply(0, self.CONNECTED_OUTPUT),
                NetshReply(1, "", "invalid profile"),
            ]
        )
        helper = SoftapWifiHelper(netsh_fn=netsh)

        result = helper.connect_softap("AP-1")

        self.assertFalse(result["ok"])
        self.assertFalse(result["manual_required"])
        self.assertEqual(result["previous_ssid"], "Home-2.4G")
        self.assertFalse(Path(netsh.profile_path).exists())
        self.assertFalse(any(call[:2] == ["wlan", "disconnect"] for call in netsh.calls))

    def test_nmcli_switch_and_restore_on_linux(self):
        """Ubuntu 下用 nmcli 检测网卡、连接热点并回连原网络。"""
        nmcli = FakeNetsh(
            [
                NetshReply(0, "wlan0:wifi\n"),
                NetshReply(0, "Home-2.4G:802-11-wireless\n"),
                NetshReply(0, "wlan0:wifi\n"),
                NetshReply(0, "Home-2.4G:802-11-wireless\n"),
                NetshReply(0, ""),
                NetshReply(0, "wlan0:wifi\n"),
                NetshReply(0, ""),
            ]
        )
        helper = SoftapWifiHelper(nmcli_fn=nmcli, windows=False)

        self.assertEqual(helper.has_wifi_adapter(), (True, "Home-2.4G"))
        result = helper.connect_softap("桌面伴侣-ABCD")

        self.assertTrue(result["ok"])
        self.assertEqual(result["previous_ssid"], "Home-2.4G")
        self.assertIn(
            ["device", "wifi", "connect", "桌面伴侣-ABCD"], nmcli.calls
        )

        nmcli.calls.clear()
        helper.cleanup_and_restore("桌面伴侣-ABCD", "Home-2.4G")
        self.assertEqual(
            nmcli.calls[-1], ["connection", "up", "Home-2.4G"]
        )

    def test_nmcli_connect_failure_restores_previous_network(self):
        """连接设备热点失败时立即回连原网络。"""
        nmcli = FakeNetsh(
            [
                NetshReply(0, "wlan0:wifi\n"),
                NetshReply(0, "Home-2.4G:802-11-wireless\n"),
                NetshReply(1, "", "nmcli: connection failed"),
                NetshReply(0, "wlan0:wifi\n"),
                NetshReply(0, ""),
            ]
        )
        helper = SoftapWifiHelper(nmcli_fn=nmcli, windows=False)

        result = helper.connect_softap("桌面伴侣-ABCD")

        self.assertFalse(result["ok"])
        self.assertFalse(result["manual_required"])
        self.assertEqual(
            nmcli.calls[-1], ["connection", "up", "Home-2.4G"]
        )

    def test_cleanup_and_restore_tolerates_netsh_failures(self):
        """cleanup_and_restore 逐步容错，并在有旧网络时回连。"""
        netsh = FlakyNetsh()
        helper = SoftapWifiHelper(netsh_fn=netsh)

        helper.cleanup_and_restore("AP-1", "Home-2.4G")

        self.assertEqual(netsh.calls[0], ["wlan", "disconnect"])
        self.assertEqual(netsh.calls[1], ["wlan", "delete", "profile", "name=AP-1"])
        self.assertEqual(
            netsh.calls[2],
            ["wlan", "connect", "name=Home-2.4G", "ssid=Home-2.4G"],
        )

        empty = FakeNetsh()
        SoftapWifiHelper(netsh_fn=empty).cleanup_and_restore("AP-1", "")
        self.assertFalse(
            any(call[:2] == ["wlan", "connect"] for call in empty.calls)
        )


class DefaultNetshTests(unittest.TestCase):
    """验证 netsh 子进程调用的编码、隐藏窗口与超时参数。"""

    @mock.patch.object(device_link.subprocess, "run")
    @mock.patch.object(
        device_link.locale, "getpreferredencoding", return_value="cp936"
    )
    def test_default_netsh_uses_codepage_and_no_window(self, encoding_mock, run_mock):
        """必须使用系统首选编码、8 秒超时，并在 Windows 隐藏控制台窗口。"""
        run_mock.return_value = subprocess.CompletedProcess([], 0, "", "")
        device_link._default_netsh(["wlan", "show", "interfaces"])

        encoding_mock.assert_called_once_with(False)
        args, kwargs = run_mock.call_args
        self.assertEqual(args[0][0], "netsh")
        self.assertEqual(kwargs["encoding"], "cp936")
        self.assertEqual(kwargs["timeout"], 8.0)
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        if os.name == "nt":
            self.assertIn("creationflags", kwargs)

    @mock.patch.object(device_link.subprocess, "run")
    @mock.patch.object(device_link.locale, "getpreferredencoding", return_value="")
    def test_default_netsh_falls_back_to_mbcs(self, _encoding_mock, run_mock):
        """首选编码为空时回退 ``mbcs``，避免 subprocess 使用错误解码。"""
        run_mock.return_value = subprocess.CompletedProcess([], 0, "", "")
        device_link._default_netsh(["wlan", "show", "interfaces"])
        _args, kwargs = run_mock.call_args
        self.assertEqual(kwargs["encoding"], "mbcs")


if __name__ == "__main__":
    unittest.main()
