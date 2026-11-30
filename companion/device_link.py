"""设备链路：UDP 心跳与探测、CTL 下发、USB CDC 配网与 SoftAP 切网编排。

设计要点：

* **临时端口，不抢设备端口**：主机侧 UDP 套接字绑定 ``("", 0)``，由系统
  分配空闲端口。设备把 HBEAT 单播回探测包的源端口，因此主机绝不能绑定
  8765——那是固件与仿真器的监听端口，绑定会直接冲突。
* **探测只认新心跳**：:meth:`DeviceLink.probe` 先记录当前心跳序号与探测
  发出时刻，再发 ``{"c":"probe"}``；只有“序号增加且收到时刻不早于探测
  时刻”的 HBEAT 才算本次探测成功，缓存 25 秒内的在线状态不能冒充应答。
* **双通道配网**：USB CDC（Raspberry Pi VID ``0x2E8A``）走 ``@PRV:`` 行
  协议；SoftAP 通道由 :class:`SoftapWifiHelper` 在 Windows 调用 ``netsh``、
  在 Ubuntu 调用 ``nmcli`` 切换热点，所有外部命令都以参数列表传递，
  不经过 shell，避免命令注入。
* **可测试性**：套接字、时钟、串口工厂、netsh / nmcli 执行器全部可注入；
  测试不需要真实网络、串口或无线网卡。

安全边界：本模块只发送免鉴权的状态/主题/天气/配网指令，不实现任何
远程恢复出厂能力；Wi-Fi 凭据仅在用户主动调用 USB 或 SoftAP 通道时下发。
"""

import ipaddress
import json
import locale
import math
import os
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Optional
from xml.sax.saxutils import escape

if TYPE_CHECKING:  # 仅用于类型标注，避免运行时强依赖天气模块。
    from .weather import WeatherSnapshot

# Raspberry Pi 官方 USB VID；Pico W 的 USB CDC 串口固定使用该厂商号。
PICO_USB_VID = 0x2E8A
# 设备 UDP 端口：与固件 udp_listener、桌面仿真器保持一致。
DEVICE_UDP_PORT = 8765
# HBEAT 在线判定窗口（秒）。设备每 10 秒发一次心跳，25 秒容忍两次丢包。
HBEAT_ONLINE_TTL_SECONDS = 25.0
# 后台监听线程发送 probe 的间隔（秒），用于持续刷新在线状态。
KEEPALIVE_INTERVAL_SECONDS = 10.0

# 主题编号边界：固件只保留 NOVA 01（编号 0）。
_THEME_ID_MIN = 0
_THEME_ID_MAX = 0
_MODE_MIN = 0
_MODE_MAX = 2
# Wi-Fi RSSI 的合法 dBm 闭区间；0 表示未知/未连接。
_RSSI_MIN = -127
_RSSI_MAX = 0
# HBEAT 中的固件版本字符串长度上限，防止异常报文污染界面。
_MAX_FW_LENGTH = 32
# 单次 UDP 接收上限；HBEAT/PRV 都远小于该值。
_MAX_DATAGRAM_BYTES = 512
# SoftAP 模式下设备的固定网关地址。
_SOFTAP_DEVICE_IP = "192.168.4.1"
# USB CDC 串口参数：Pico 固件使用默认 115200 波特率。
_SERIAL_BAUDRATE = 115200
# netsh 单次调用超时（秒），防止网络状态异常时向导无限等待。
_NETSH_TIMEOUT_SECONDS = 8.0
# 没有可用广播地址时的兜底：受限广播，同链路设备仍能收到。
_FALLBACK_BROADCAST_IP = "255.255.255.255"

# 注入点类型别名，便于测试替换真实实现。
SocketFactory = Callable[[], socket.socket]
Clock = Callable[[], float]
NetshRunner = Callable[[list[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class DeviceStatus:
    """设备最近一次 HBEAT 所描述的状态快照。

    实例不可变；:meth:`DeviceLink.status` 会按 TTL 重新计算 ``online``，
    因此调用方拿到的永远是“此刻”的在线判断，而不是过期缓存。

    Attributes:
        online: 最近一次心跳是否仍在 25 秒有效窗口内。
        theme_id: 设备当前主题编号（固定为 0，NOVA 01）。
        fw: 固件版本字符串，例如 ``"1.5.0"``。
        rssi: Wi-Fi 信号强度（dBm）；0 表示未知。
        mode: 0 配网中、1 已连网、2 断线重试。
        ip: 最近一次 HBEAT 的源 IPv4 地址。
        last_seen_at: 最近一次心跳的单调时钟时刻（秒）；0 表示从未收到。
    """

    online: bool = False
    theme_id: int = 0
    fw: str = ""
    rssi: int = 0
    mode: int = 2
    ip: str = ""
    last_seen_at: float = 0.0


def parse_prv_response_line(line: str) -> Optional[dict[str, Any]]:
    """解析一行 USB CDC / SoftAP 的 ``@PRV:`` JSON 应答。

    设备日志与协议帧共用同一条输出流，因此非 ``@PRV:`` 开头的普通日志、
    截断或非法 JSON、以及 JSON 数组都必须返回 ``None``，绝不能误当协议
    应答交给上层。

    Args:
        line: 一行文本，允许带首尾空白与换行符。

    Returns:
        解析成功且顶层为 JSON 对象时返回该字典；否则返回 ``None``。
    """
    if not isinstance(line, str):
        return None
    text = line.strip()
    if not text.startswith("@PRV:"):
        return None
    payload = text[len("@PRV:") :].strip()
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def find_pico_usb_ports(
    *, comports_fn: Optional[Callable[[], Any]] = None
) -> list[dict[str, str]]:
    """枚举 VID 为 ``0x2E8A`` 的 Pico USB CDC 串口。

    枚举失败时不向上抛错而是返回空列表：pyserial 未安装（``ImportError``）、
    枚举函数自身抛出的 ``OSError``/``RuntimeError``，以及返回值不可迭代
    （``TypeError``）都在此折叠。上层据此展示“未检测到设备”，无需区分
    具体失败原因。

    Args:
        comports_fn: 可选的串口枚举函数，默认使用 pyserial 的
            ``serial.tools.list_ports.comports``；测试注入假实现。

    Returns:
        每个匹配端口一个字典，包含 ``device``、``description`` 与
        ``serial_number``；枚举失败或没有匹配时返回空列表。
    """
    if comports_fn is None:
        comports_fn = _default_comports
    try:
        ports = list(comports_fn())
    except (ImportError, OSError, RuntimeError, TypeError):
        return []

    found: list[dict[str, str]] = []
    for port in ports:
        if getattr(port, "vid", None) != PICO_USB_VID:
            continue
        found.append(
            {
                "device": str(getattr(port, "device", "") or ""),
                "description": str(getattr(port, "description", "") or ""),
                "serial_number": str(getattr(port, "serial_number", "") or ""),
            }
        )
    return found


def _default_comports() -> Any:
    """延迟导入 pyserial 并枚举本机串口。

    Returns:
        pyserial ``comports()`` 返回的端口信息列表。

    Raises:
        ImportError: 运行环境未安装 pyserial。
    """
    from serial.tools import list_ports

    return list_ports.comports()


def _default_ephemeral_socket() -> socket.socket:
    """创建一个绑定临时端口、允许广播的 UDP 套接字。

    端口固定为 0，由系统分配；任何情况下都不绑定 8765，避免与设备/仿真器
    冲突。若 ``setsockopt``、``bind`` 或 ``settimeout`` 失败，先关闭句柄再
    向上抛出，保证不泄漏套接字。

    Returns:
        已启用 ``SO_BROADCAST``、绑定 ``("", 0)``、超时 0.5 秒的 UDP 套接字。

    Raises:
        OSError: 套接字创建、选项设置或绑定失败。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        sock.settimeout(0.5)
    except OSError:
        sock.close()
        raise
    return sock


def _default_broadcast_ip() -> str:
    """计算本机用于下发 CTL/probe 的 IPv4 定向广播地址。

    优先复用 :func:`companion.metrics_runner.select_active_interface` 的选网
    结果：它会跳过代理 TUN 网卡，并在双 IP 物理网卡上挑出真实网关所在的
    子网，因此广播地址与指标上报走同一条链路。

    只有当选网模块不可用（导入失败、无任何可用网卡等）时，才退回旧做法：
    用一次无数据的 UDP ``connect`` 获取出口源 IP，再用 psutil 找到该 IP
    对应的掩码算出定向广播；这里的出口 IP 可能被 TUN 代理劫持成
    ``198.18.0.1``，所以仅作为最后的兜底，任何一步失败都回退受限广播
    ``255.255.255.255``，保证同链路设备仍能收到探测包。

    Returns:
        可用的 IPv4 广播地址字符串。
    """
    try:
        from .metrics_runner import select_active_interface

        return select_active_interface("auto")[2]
    except (RuntimeError, OSError, ValueError, ImportError):
        # 选网不可用时退回路由探测；不记录日志，调用方每 10 秒重试一次。
        pass

    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("223.5.5.5", 53))
        local_ip = probe.getsockname()[0]
    except OSError:
        return _FALLBACK_BROADCAST_IP
    finally:
        if probe is not None:
            probe.close()

    try:
        import psutil
    except ImportError:
        return _FALLBACK_BROADCAST_IP

    try:
        for addresses in psutil.net_if_addrs().values():
            for address in addresses:
                if (
                    address.family == socket.AF_INET
                    and address.address == local_ip
                    and address.netmask
                ):
                    network = ipaddress.IPv4Network(
                        f"{local_ip}/{address.netmask}", strict=False
                    )
                    return str(network.broadcast_address)
    except (OSError, ValueError, AttributeError, psutil.Error):
        return _FALLBACK_BROADCAST_IP
    return _FALLBACK_BROADCAST_IP


def _int_in_range(value: Any, minimum: int, maximum: int) -> Optional[int]:
    """把外部 JSON 数值安全地转换为闭区间内的整数。

    布尔值在 Python 中是 ``int`` 子类（``True == 1``），必须显式排除，否则
    恶意或损坏的报文会把主题/模式写成布尔值。

    Args:
        value: 待校验的 JSON 字段值。
        minimum: 允许的最小值（含）。
        maximum: 允许的最大值（含）。

    Returns:
        合法时返回整数；类型不符或越界时返回 ``None``。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if minimum <= value <= maximum:
        return value
    return None


def _truncate_utf8(text: Any, max_bytes: int = 24) -> str:
    """按 UTF-8 字符边界把文本截断到不超过 ``max_bytes`` 字节。"""
    raw = str(text or "")
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    trimmed = encoded[:max_bytes]
    while trimmed:
        try:
            return trimmed.decode("utf-8")
        except UnicodeDecodeError:
            trimmed = trimmed[:-1]
    return ""


def _normalize_prv_command(command: Any) -> dict[str, Any]:
    """校验并规范化 PRV 配网命令。

    Args:
        command: 命令名字符串（如 ``"info"``）或包含 ``prv`` 字段的字典。

    Returns:
        至少包含非空字符串 ``prv`` 的新字典。

    Raises:
        ValueError: 命令不是字符串/字典，或缺少合法的 ``prv`` 字段。
    """
    if isinstance(command, str):
        payload: dict[str, Any] = {"prv": command}
    elif isinstance(command, dict):
        payload = dict(command)
    else:
        raise ValueError("配网指令必须是 JSON 对象或命令名字符串")
    prv = payload.get("prv")
    if not isinstance(prv, str) or not prv:
        raise ValueError("配网指令缺少合法的 prv 字段")
    return payload


def _default_serial_factory(port: str) -> Any:
    """打开一个 Pico USB CDC 串口。

    Args:
        port: 串口设备名，例如 ``"COM7"``。

    Returns:
        已打开的 pyserial ``Serial`` 实例。

    Raises:
        ImportError: 运行环境未安装 pyserial。
        serial.SerialException: 串口不存在或被占用。
    """
    import serial

    return serial.Serial(
        port,
        baudrate=_SERIAL_BAUDRATE,
        timeout=0.2,
        write_timeout=1.0,
    )


def _parse_prv_datagram(data: bytes) -> Optional[dict[str, Any]]:
    """从单个 UDP 数据报中提取 ``@PRV:`` 或裸 JSON 对象。

    Args:
        data: 数据报原始字节，最大 512 字节。

    Returns:
        顶层为 JSON 对象的字典；没有可识别内容时返回 ``None``。
    """
    try:
        text = data.decode("utf-8", errors="replace")
    except (AttributeError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        parsed = parse_prv_response_line(line)
        if parsed is not None:
            return parsed
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


class DeviceLink:
    """设备 UDP 链路：后台心跳监听、按需探测与 CTL 控制包下发。

    实例独占一个绑定临时端口的 UDP 套接字。后台线程启动后立即发送一次
    ``probe``，之后每 ``keepalive_interval_s`` 秒重发；设备把 HBEAT 单播
    回该套接字的源端口。所有发送都在同一把锁内完成，``close()`` 幂等，
    并尽量等待接收线程退出。
    """

    def __init__(
        self,
        *,
        socket_factory: Optional[SocketFactory] = None,
        broadcast_ip_fn: Optional[Callable[[], str]] = None,
        keepalive_interval_s: float = KEEPALIVE_INTERVAL_SECONDS,
        clock_fn: Optional[Clock] = None,
    ) -> None:
        """创建链路并立即绑定临时 UDP 端口。

        Args:
            socket_factory: 套接字工厂，默认 :func:`_default_ephemeral_socket`。
            broadcast_ip_fn: 广播地址提供者，默认 :func:`_default_broadcast_ip`。
            keepalive_interval_s: 后台 probe 间隔（秒），必须为有限正数。
            clock_fn: 单调时钟，默认 ``time.monotonic``；测试可注入假时钟。

        Raises:
            ValueError: ``keepalive_interval_s`` 不是有限正数。
        """
        interval = float(keepalive_interval_s)
        if not math.isfinite(interval) or interval <= 0.0:
            raise ValueError("保活间隔必须是有限正数")
        self._socket_factory = socket_factory or _default_ephemeral_socket
        self._broadcast_ip_fn = broadcast_ip_fn or _default_broadcast_ip
        self._keepalive_interval_s = interval
        self._clock: Clock = clock_fn or time.monotonic
        self._sock = self._socket_factory()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._hbeat_seq = 0
        self._status = DeviceStatus()

    def start_listener(self) -> None:
        """启动后台心跳监听线程（幂等且并发安全）。

        Raises:
            RuntimeError: 链路已关闭。
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("设备链路已关闭")
            if self._thread is not None and self._thread.is_alive():
                return
            thread = threading.Thread(
                target=self._rx_loop,
                name="device-link-rx",
                daemon=True,
            )
            # 必须在锁内 start：``Thread.start()`` 返回时线程已进入可运行
            # 状态，并发调用者随后看到的一定是“已存活”，不会重复创建；
            # 若在锁外 start，两个调用者可能都通过 is_alive() 检查后
            # 各自启动一个接收线程。
            self._thread = thread
            thread.start()

    def close(self) -> None:
        """停止监听并关闭套接字；重复调用安全。"""
        self._stop.set()
        sock: Optional[socket.socket] = None
        with self._lock:
            already_closed = self._closed
            if not already_closed:
                self._closed = True
                sock = self._sock
            thread = self._thread
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=1.0)

    def status(self) -> DeviceStatus:
        """返回按 TTL 计算的当前设备状态。

        Returns:
            新的 :class:`DeviceStatus`；链路关闭或心跳过期时 ``online``
            为 ``False``，其余字段保留最后一次有效心跳的内容。
        """
        with self._lock:
            snapshot = self._status
            closed = self._closed
        if closed:
            return replace(snapshot, online=False)
        if snapshot.last_seen_at <= 0.0:
            return replace(snapshot, online=False)
        age = self._clock() - snapshot.last_seen_at
        return replace(
            snapshot,
            online=0.0 <= age <= HBEAT_ONLINE_TTL_SECONDS,
        )

    def probe(self, timeout_s: float = 2.0) -> bool:
        """广播 ``probe`` 并等待一次“本次探测之后”到达的 HBEAT。

        两种等待模式：

        * **监听模式**（后台线程已运行）：与接收线程配合，只有心跳序号
          大于探测前快照、且接收时刻不早于探测发出时刻才算成功；
        * **直读模式**（未启动监听）：没有后台线程竞争套接字，直接在当前
          套接字上读取探测后到达（含已排队）的 UDP 应答，第一条合法
          HBEAT 即视为本次探测成功。

        无论哪种模式，探测前缓存的状态都不算成功。

        Args:
            timeout_s: 等待秒数，必须为有限正数。

        Returns:
            收到探测后到达的新 HBEAT 返回 ``True``；超时、链路关闭或
            发送失败返回 ``False``。

        Raises:
            ValueError: ``timeout_s`` 不是有限正数。
        """
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise ValueError("探测超时必须是有限正数")
        with self._lock:
            if self._closed:
                return False
            seq_before = self._hbeat_seq
        probe_sent_at = self._clock()
        try:
            self._send_payload(
                {"c": "probe"},
                target_ip=self._broadcast_ip(),
            )
        except (OSError, RuntimeError):
            return False

        thread = self._thread
        if thread is not None and thread.is_alive():
            return self._wait_for_fresh_hbeat(seq_before, probe_sent_at, timeout)
        return self._read_fresh_hbeat_directly(probe_sent_at, timeout)

    def send_theme(self, theme_id: int) -> None:
        """向设备下发主题切换命令。

        Args:
            theme_id: 主题编号，必须为 0（NOVA 01），布尔值不接受。

        Raises:
            ValueError: 主题编号类型或范围非法。
            OSError: UDP 发送失败。
            RuntimeError: 链路已关闭。
        """
        if isinstance(theme_id, bool) or not isinstance(theme_id, int):
            raise ValueError("主题编号必须是整数")
        if not _THEME_ID_MIN <= theme_id <= _THEME_ID_MAX:
            raise ValueError(
                f"主题编号必须在 {_THEME_ID_MIN}..{_THEME_ID_MAX} 之间"
            )
        self._send_payload({"c": "theme", "id": theme_id})

    def send_weather(self, snap: "WeatherSnapshot") -> None:
        """向设备下发一帧天气快照。

        温度按 ``int(round(temperature))`` 取整；``wt`` 与 ``city`` 按 UTF-8
        字节边界截断到 24 字节以内，满足固件 ``udp_control.c`` 字段上限。

        Args:
            snap: 已完成词条翻译与字库校验的天气快照。

        Raises:
            ValueError: 温度不是有限数值。
            OSError: UDP 发送失败。
            RuntimeError: 链路已关闭。
        """
        temperature = float(snap.temperature)
        if not math.isfinite(temperature):
            raise ValueError("温度必须是有限数值")
        rounded = int(round(temperature))
        payload = {
            "c": "wx",
            "t": rounded,
            "wt": _truncate_utf8(snap.weather, 24),
            "city": _truncate_utf8(snap.city, 24),
            "ts": int(snap.ts),
        }
        self._send_payload(payload)

    @staticmethod
    def usb_command(
        port: str,
        command: Any,
        *,
        timeout_s: float = 3.0,
        serial_factory: Optional[Callable[[str], Any]] = None,
    ) -> dict[str, Any]:
        """通过 USB CDC 串口发送一条 PRV 命令并等待 ``@PRV:`` 应答。

        普通串口日志会被逐行跳过，只有合法 ``@PRV:`` JSON 对象才会返回。
        串口在 ``finally`` 中关闭，超时或异常都不会泄漏句柄。

        Args:
            port: 串口设备名，例如 ``"COM7"``。
            command: 命令名字符串或包含 ``prv`` 字段的字典。
            timeout_s: 等待应答的秒数，必须为有限正数。
            serial_factory: 可选串口工厂，默认 :func:`_default_serial_factory`。

        Returns:
            设备的 ``@PRV`` 应答字典；超时返回 ``prv=error`` 的错误字典。

        Raises:
            ValueError: 端口为空、命令非法或超时参数非法。
        """
        if not isinstance(port, str) or not port.strip():
            raise ValueError("串口名称不能为空")
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise ValueError("串口超时必须是有限正数")
        payload = _normalize_prv_command(command)
        factory = serial_factory or _default_serial_factory
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

        ser = factory(port)
        try:
            ser.write(encoded + b"\n")
            flush = getattr(ser, "flush", None)
            if callable(flush):
                flush()
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                raw = ser.readline()
                if not raw:
                    time.sleep(min(0.01, remaining))
                    continue
                if isinstance(raw, str):
                    text = raw
                else:
                    text = bytes(raw).decode("utf-8", errors="replace")
                for line in text.splitlines() or [text]:
                    parsed = parse_prv_response_line(line)
                    if parsed is not None:
                        return parsed
            return {
                "prv": "error",
                "ok": False,
                "message": "USB 串口响应超时",
            }
        finally:
            try:
                ser.close()
            except (OSError, AttributeError):
                pass

    @staticmethod
    def softap_command(
        command: Any,
        *,
        timeout_s: float = 4.0,
    ) -> dict[str, Any]:
        """在 SoftAP 模式下向 ``192.168.4.1:8765`` 发送 PRV 命令。

        使用独立临时套接字，接收上限 512 字节；无论成功、超时还是发送
        失败，套接字都在 ``finally`` 中关闭。

        Args:
            command: 命令名字符串或包含 ``prv`` 字段的字典。
            timeout_s: 等待应答的秒数，必须为有限正数。

        Returns:
            设备应答字典；失败时返回 ``prv=error`` 的错误字典。

        Raises:
            ValueError: 命令非法或超时参数非法。
        """
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise ValueError("SoftAP 超时必须是有限正数")
        payload = _normalize_prv_command(command)
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

        sock = _default_ephemeral_socket()
        try:
            try:
                sock.sendto(encoded, (_SOFTAP_DEVICE_IP, DEVICE_UDP_PORT))
            except OSError as exc:
                return {
                    "prv": "error",
                    "ok": False,
                    "message": f"发送配网命令失败：{exc}",
                }
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                try:
                    sock.settimeout(min(0.5, max(0.01, remaining)))
                except (OSError, ValueError):
                    break
                try:
                    raw, _address = sock.recvfrom(_MAX_DATAGRAM_BYTES)
                except socket.timeout:
                    continue
                except OSError:
                    break
                parsed = _parse_prv_datagram(raw)
                if parsed is not None:
                    return parsed
            return {
                "prv": "error",
                "ok": False,
                "message": "SoftAP 响应超时",
            }
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _broadcast_ip(self) -> str:
        """获取当前广播地址，失败时回退受限广播。"""
        try:
            value = self._broadcast_ip_fn()
        except (OSError, ValueError):
            return _FALLBACK_BROADCAST_IP
        if isinstance(value, str) and value:
            return value
        return _FALLBACK_BROADCAST_IP

    def _target_ip(self) -> str:
        """优先单播到最近设备 IP；尚未发现设备时使用广播地址。"""
        with self._lock:
            ip = self._status.ip
        if ip:
            try:
                return str(ipaddress.IPv4Address(ip))
            except (ipaddress.AddressValueError, ValueError):
                pass
        return self._broadcast_ip()

    def _send_payload(
        self,
        payload: dict[str, Any],
        *,
        target_ip: Optional[str] = None,
    ) -> None:
        """序列化并发送一个 JSON 数据报（发送路径统一加锁）。"""
        if target_ip is None:
            target_ip = self._target_ip()
        data = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        with self._lock:
            if self._closed:
                raise RuntimeError("设备链路已关闭")
            self._sock.sendto(data, (target_ip, DEVICE_UDP_PORT))

    def _wait_for_fresh_hbeat(
        self,
        seq_before: int,
        probe_sent_at: float,
        timeout_s: float,
    ) -> bool:
        """在后台接收线程运行时，等待序号增长且足够新的心跳。"""
        deadline = probe_sent_at + timeout_s
        while True:
            with self._lock:
                fresh = (
                    self._hbeat_seq > seq_before
                    and self._status.last_seen_at >= probe_sent_at
                )
            if fresh:
                return True
            if self._stop.is_set():
                return False
            now = self._clock()
            if now >= deadline:
                return False
            self._stop.wait(min(0.02, max(0.0, deadline - now)))

    def _read_fresh_hbeat_directly(
        self,
        probe_sent_at: float,
        timeout_s: float,
    ) -> bool:
        """直读模式：在调用方套接字上等待探测后的 HBEAT（无后台线程）。

        该模式不维护心跳序号快照——没有后台接收线程消费数据报，套接字
        上探测后读到的第一条合法 HBEAT 即视为本次探测的应答（其中可能
        包含发送探测前已排队的数据报）。监听模式则由
        :meth:`_wait_for_fresh_hbeat` 严格校验“序号增长且接收时刻不早于
        探测时刻”。

        Args:
            probe_sent_at: 探测包发出时刻（单调时钟，秒）。
            timeout_s: 等待秒数。

        Returns:
            在截止时间前读到合法 HBEAT 返回 ``True``，否则返回 ``False``。
        """
        sock = self._sock
        try:
            original_timeout = sock.gettimeout()
        except (AttributeError, OSError):
            original_timeout = None
        deadline = probe_sent_at + timeout_s
        try:
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0.0:
                    return False
                try:
                    sock.settimeout(min(0.5, max(0.01, remaining)))
                except (OSError, ValueError):
                    return False
                try:
                    data, address = sock.recvfrom(_MAX_DATAGRAM_BYTES)
                except socket.timeout:
                    continue
                except OSError:
                    return False
                if self._stop.is_set():
                    return False
                if self._handle_datagram(data, address):
                    return True
                # 非 HBEAT 数据报（例如指标广播回环）不结束探测窗口，
                # 继续读到截止时间，避免一次噪声让探测误报失败。
        finally:
            try:
                sock.settimeout(original_timeout)
            except (OSError, ValueError):
                pass

    def _handle_datagram(
        self,
        data: bytes,
        address: tuple[str, int],
    ) -> bool:
        """校验并吸收一条 HBEAT 数据报。

        只有 ``hb == 1`` 的 JSON 对象才算心跳；``th``、``fw``、``rssi``、
        ``mode`` 任一字段类型错误或越界时只忽略该字段，不丢弃整条心跳——
        设备仍然在线，状态保持上一次合法值。

        Args:
            data: 数据报原始字节。
            address: 发送方 ``(ip, port)``。

        Returns:
            合法 HBEAT 返回 ``True``；其它数据报返回 ``False``。
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            return False
        if len(data) > _MAX_DATAGRAM_BYTES:
            return False
        try:
            obj = json.loads(bytes(data).decode("utf-8"))
        except (UnicodeDecodeError, TypeError, ValueError):
            return False
        if not isinstance(obj, dict):
            return False
        heartbeat = obj.get("hb")
        if isinstance(heartbeat, bool) or heartbeat != 1:
            return False

        try:
            ip = str(ipaddress.IPv4Address(address[0]))
        except (IndexError, TypeError, ValueError):
            return False

        with self._lock:
            current = self._status
            theme_id = current.theme_id
            fw = current.fw
            rssi = current.rssi
            mode = current.mode

            candidate_theme = _int_in_range(
                obj.get("th"), _THEME_ID_MIN, _THEME_ID_MAX
            )
            if candidate_theme is not None:
                theme_id = candidate_theme

            fw_value = obj.get("fw")
            if isinstance(fw_value, str):
                cleaned = "".join(
                    char for char in fw_value if 32 <= ord(char) <= 126
                )[:_MAX_FW_LENGTH]
                if cleaned:
                    fw = cleaned

            candidate_rssi = _int_in_range(
                obj.get("rssi"), _RSSI_MIN, _RSSI_MAX
            )
            if candidate_rssi is not None:
                rssi = candidate_rssi

            candidate_mode = _int_in_range(
                obj.get("mode"), _MODE_MIN, _MODE_MAX
            )
            if candidate_mode is not None:
                mode = candidate_mode

            self._status = DeviceStatus(
                online=True,
                theme_id=theme_id,
                fw=fw,
                rssi=rssi,
                mode=mode,
                ip=ip,
                last_seen_at=self._clock(),
            )
            self._hbeat_seq += 1
        return True

    def _rx_loop(self) -> None:
        """后台接收循环：周期发 probe，并持续吸收设备心跳。

        保活发送遇到瞬时 ``OSError``（例如切换网卡或休眠唤醒期间出现
        ``ENETUNREACH``）时，只跳过本次发送、把下一次保活推迟一个间隔后
        继续循环，绝不让接收线程退出；只有链路关闭（``RuntimeError`` 或
        ``_stop`` 已置位）才结束线程。这样接口切换等短时异常恢复后，
        保活与收包都能自动续上。
        """
        next_keepalive = self._clock()
        while not self._stop.is_set():
            now = self._clock()
            if now >= next_keepalive:
                try:
                    self._send_payload(
                        {"c": "probe"},
                        target_ip=self._broadcast_ip(),
                    )
                except RuntimeError:
                    # _send_payload 只在 _closed 为真时抛 RuntimeError。
                    break
                except OSError:
                    if self._stop.is_set():
                        break
                    # 接口切换等瞬时错误：本轮跳过，间隔后重试；
                    # continue 让后面的 recvfrom 继续吸收心跳。
                    next_keepalive = now + self._keepalive_interval_s
                    continue
                next_keepalive = now + self._keepalive_interval_s
            try:
                data, address = self._sock.recvfrom(_MAX_DATAGRAM_BYTES)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                with self._lock:
                    if self._closed:
                        break
                # Windows UDP 收到 ICMP Port Unreachable 会触发 WSAECONNRESET；
                # 只要链路未关闭，短暂退避后继续监听并保留保活。
                self._stop.wait(0.05)
                continue
            if self._stop.is_set():
                # 关闭时套接字可能已被另一线程释放，先退出再判断，
                # 绝不再触碰已关闭的句柄。
                break
            self._handle_datagram(data, address)


def _default_netsh(args: list[str]) -> subprocess.CompletedProcess:
    """以系统首选编码执行一次 netsh 命令。

    Args:
        args: 除 ``netsh`` 之外的参数列表，例如
            ``["wlan", "show", "interfaces"]``。

    Returns:
        包含返回码、标准输出与标准错误的 ``CompletedProcess``。

    Raises:
        OSError: netsh 不存在或无法启动。
        subprocess.TimeoutExpired: 超过 8 秒未返回。
    """
    encoding = locale.getpreferredencoding(False) or "mbcs"
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        ["netsh", *args],
        capture_output=True,
        text=True,
        encoding=encoding,
        errors="replace",
        timeout=_NETSH_TIMEOUT_SECONDS,
        check=False,
        **kwargs,
    )


def _default_nmcli(args: list[str]) -> subprocess.CompletedProcess:
    """执行一次 ``nmcli`` 命令（Linux NetworkManager）。"""
    return subprocess.run(
        ["nmcli", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_NETSH_TIMEOUT_SECONDS,
        check=False,
    )


def _build_wlan_profile_xml(ap_ssid: str) -> str:
    """生成 Windows 开放网络 WLANProfile XML。

    热点名既写入可读的 ``<name>``（必须 XML 转义），也写入 UTF-8 十六进制
    ``<hex>``；Windows 优先使用十六进制，可避免非 ASCII 热点名被代码页
    破坏。文件统一使用 LF 换行，便于跨环境比对与测试。

    Args:
        ap_ssid: 设备热点名，调用方已完成长度与字符校验。

    Returns:
        完整的 WLANProfile XML 文本。
    """
    escaped = escape(ap_ssid)
    hex_ssid = ap_ssid.encode("utf-8").hex().upper()
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">\n'
        f"  <name>{escaped}</name>\n"
        "  <SSIDConfig>\n"
        "    <SSID>\n"
        f"      <hex>{hex_ssid}</hex>\n"
        f"      <name>{escaped}</name>\n"
        "    </SSID>\n"
        "  </SSIDConfig>\n"
        "  <connectionType>ESS</connectionType>\n"
        "  <connectionMode>manual</connectionMode>\n"
        "  <MSM>\n"
        "    <security>\n"
        "      <authEncryption>\n"
        "        <authentication>open</authentication>\n"
        "        <encryption>none</encryption>\n"
        "        <useOneX>false</useOneX>\n"
        "      </authEncryption>\n"
        "    </security>\n"
        "  </MSM>\n"
        "</WLANProfile>\n"
    )


def _netsh_error_message(
    result: Optional[subprocess.CompletedProcess], command: str = "netsh"
) -> str:
    """从命令行返回值中提取一行可读错误，供向导展示。"""
    if result is None:
        return f"{command} 调用失败"
    for stream in (getattr(result, "stderr", ""), getattr(result, "stdout", "")):
        text = (stream or "").strip()
        if text:
            return text.splitlines()[-1][:200]
    return f"{command} 返回码 {getattr(result, 'returncode', '?')}"


class SoftapWifiHelper:
    """SoftAP 切网编排：检测无线网卡、连接设备热点并恢复原网络。

    Windows 用 ``netsh`` 临时导入开放网络配置；Ubuntu 用 ``nmcli`` 直接
    连接。所有命令都以参数列表执行，不拼接 shell 字符串；Windows 的热点名
    还会经过 XML 转义与 UTF-8 十六进制编码，避免配置文件注入或乱码。
    """

    def __init__(
        self,
        *,
        netsh_fn: Optional[NetshRunner] = None,
        nmcli_fn: Optional[NetshRunner] = None,
        windows: Optional[bool] = None,
    ) -> None:
        """创建 helper。

        Args:
            netsh_fn: 可选 netsh 执行器，显式传入即按 Windows 路径工作。
            nmcli_fn: 可选 nmcli 执行器，默认 :func:`_default_nmcli`。
            windows: 显式指定平台；默认按当前系统与注入的执行器判断。
        """
        self._windows = (
            windows
            if windows is not None
            else (netsh_fn is not None or os.name == "nt")
        )
        self._netsh: NetshRunner = netsh_fn or _default_netsh
        self._nmcli: NetshRunner = nmcli_fn or _default_nmcli

    def has_wifi_adapter(self) -> tuple[bool, str]:
        """检测本机是否有无线网卡，并返回当前连接的 SSID。

        Ubuntu 解析 ``nmcli -t -f DEVICE,TYPE device status`` 与活动连接；
        Windows 解析 ``netsh wlan show interfaces``：``SSID`` 行提供当前网络，
        ``BSSID`` 行必须排除；中文/英文“没有无线接口”提示与非零返回码
        都视为无网卡。有线网卡不会出现在该命令输出中。

        Returns:
            ``(是否有无线网卡, 当前 SSID)``；未连接时 SSID 为空串。
        """
        if not self._windows:
            device = self._nmcli_wifi_device()
            if not device:
                return False, ""
            return True, self._nmcli_active_connection()

        result = self._run_netsh(["wlan", "show", "interfaces"])
        if result is None or getattr(result, "returncode", 1) != 0:
            return False, ""
        output = "\n".join(
            part
            for part in (
                getattr(result, "stdout", "") or "",
                getattr(result, "stderr", "") or "",
            )
            if part
        )
        lowered = output.lower()
        if (
            "没有无线接口" in output
            or "there is no wireless interface" in lowered
            or "no wireless interface" in lowered
        ):
            return False, ""

        ssid = ""
        has_interface = False
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            key = ""
            value = ""
            for separator in (":", "："):
                if separator in line:
                    key, value = line.split(separator, 1)
                    break
            if not key:
                continue
            normalized = key.strip().lower()
            if normalized == "bssid":
                continue
            if normalized == "ssid":
                candidate = value.strip()
                if candidate:
                    ssid = candidate
            elif normalized in ("name", "名称"):
                has_interface = True
        return has_interface or bool(ssid), ssid

    def connect_softap(self, ap_ssid: str) -> dict[str, Any]:
        """把本机 Wi-Fi 切换到设备热点。

        临时 WLANProfile 文件写入后立即导入并连接，文件在 ``finally`` 中
        删除。导入失败不会断开用户当前网络；连接失败则调用
        :meth:`cleanup_and_restore` 清理热点配置并回连原网络。

        Args:
            ap_ssid: 设备热点名，必须是非空字符串且 UTF-8 不超过 32 字节。

        Returns:
            包含 ``ok``、``manual_required``、``previous_ssid`` 与
            ``message`` 的结果字典。无无线网卡时 ``manual_required=True``。
        """
        if not isinstance(ap_ssid, str) or not ap_ssid:
            raise ValueError("热点名称不能为空")
        encoded_ssid = ap_ssid.encode("utf-8")
        if len(encoded_ssid) > 32:
            raise ValueError("热点名称的 UTF-8 长度不能超过 32 字节")
        if any(ord(char) < 0x20 for char in ap_ssid):
            raise ValueError("热点名称不能包含控制字符")

        if not self._windows:
            return self._nmcli_connect_softap(ap_ssid)

        adapter_present, previous_ssid = self.has_wifi_adapter()
        if not adapter_present:
            return {
                "ok": False,
                "manual_required": True,
                "previous_ssid": previous_ssid,
                "message": "未检测到无线网卡，请手动连接设备热点",
            }

        xml_text = _build_wlan_profile_xml(ap_ssid)
        xml_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix="pc_partner_wlan_",
                suffix=".xml",
                delete=False,
            ) as handle:
                xml_path = handle.name
                handle.write(xml_text)

            add_result = self._run_netsh(
                [
                    "wlan",
                    "add",
                    "profile",
                    f"filename={xml_path}",
                    "user=current",
                ]
            )
            if add_result is None or getattr(add_result, "returncode", 1) != 0:
                # 导入失败时本机仍停留在原网络；只尝试清理可能残留的
                # 半成品配置，绝不断开用户当前连接。
                self._run_netsh(
                    ["wlan", "delete", "profile", f"name={ap_ssid}"]
                )
                return {
                    "ok": False,
                    "manual_required": False,
                    "previous_ssid": previous_ssid,
                    "message": f"导入热点配置失败：{_netsh_error_message(add_result)}",
                }

            connect_result = self._run_netsh(
                ["wlan", "connect", f"name={ap_ssid}", f"ssid={ap_ssid}"]
            )
            if (
                connect_result is None
                or getattr(connect_result, "returncode", 1) != 0
            ):
                self.cleanup_and_restore(ap_ssid, previous_ssid)
                return {
                    "ok": False,
                    "manual_required": False,
                    "previous_ssid": previous_ssid,
                    "message": (
                        "连接设备热点失败："
                        f"{_netsh_error_message(connect_result)}"
                    ),
                }

            return {
                "ok": True,
                "manual_required": False,
                "previous_ssid": previous_ssid,
                "message": "已连接设备热点，请继续配网",
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "manual_required": False,
                "previous_ssid": previous_ssid,
                "message": f"切换热点失败：{exc}",
            }
        finally:
            if xml_path:
                try:
                    os.unlink(xml_path)
                except OSError:
                    pass

    def cleanup_and_restore(
        self,
        ap_ssid: str,
        previous_ssid: str,
    ) -> None:
        """断开设备热点、删除配置并尽量回连原网络。

        每一步都独立容错：某条 netsh 命令失败不会阻止后续恢复动作。

        Args:
            ap_ssid: 设备热点名；为空时直接返回。
            previous_ssid: 切换前的 Wi-Fi 名称；为空则只清理不回连。
        """
        if not isinstance(ap_ssid, str) or not ap_ssid:
            return
        if not self._windows:
            self._nmcli_cleanup_and_restore(ap_ssid, previous_ssid)
            return
        self._run_netsh(["wlan", "disconnect"])
        self._run_netsh(["wlan", "delete", "profile", f"name={ap_ssid}"])
        if (
            isinstance(previous_ssid, str)
            and previous_ssid
            and previous_ssid != ap_ssid
        ):
            self._run_netsh(
                [
                    "wlan",
                    "connect",
                    f"name={previous_ssid}",
                    f"ssid={previous_ssid}",
                ]
            )

    def _nmcli_wifi_device(self) -> str:
        """返回第一个 Wi-Fi 设备名（如 ``wlan0``）。"""
        result = self._run_nmcli(["-t", "-f", "DEVICE,TYPE", "device", "status"])
        if result is None or getattr(result, "returncode", 1) != 0:
            return ""
        for line in (getattr(result, "stdout", "") or "").splitlines():
            fields = line.strip().split(":", 1)
            if len(fields) == 2 and fields[1].strip() == "wifi":
                return fields[0].strip()
        return ""

    def _nmcli_active_connection(self) -> str:
        """返回当前活动的无线连接名，可直接用于 ``nmcli connection up``。"""
        result = self._run_nmcli(
            ["-t", "-f", "NAME,TYPE", "connection", "show", "--active"]
        )
        if result is None or getattr(result, "returncode", 1) != 0:
            return ""
        for line in (getattr(result, "stdout", "") or "").splitlines():
            fields = line.strip().split(":", 1)
            if len(fields) == 2 and fields[1].strip() == "802-11-wireless":
                return fields[0].strip()
        return ""

    def _nmcli_connect_softap(self, ap_ssid: str) -> dict[str, Any]:
        """用 nmcli 连接开放的设备热点。"""
        device = self._nmcli_wifi_device()
        if not device:
            return {
                "ok": False,
                "manual_required": True,
                "previous_ssid": "",
                "message": "未检测到无线网卡，请手动连接设备热点",
            }
        previous_ssid = self._nmcli_active_connection()
        result = self._run_nmcli(["device", "wifi", "connect", ap_ssid])
        if result is None or getattr(result, "returncode", 1) != 0:
            self._nmcli_cleanup_and_restore(ap_ssid, previous_ssid)
            return {
                "ok": False,
                "manual_required": False,
                "previous_ssid": previous_ssid,
                "message": "连接设备热点失败：" + _netsh_error_message(result, "nmcli"),
            }
        return {
            "ok": True,
            "manual_required": False,
            "previous_ssid": previous_ssid,
            "message": "已连接设备热点，请继续配网",
        }

    def _nmcli_cleanup_and_restore(
        self, ap_ssid: str, previous_ssid: str
    ) -> None:
        """回连原 Wi-Fi；没有原网络时只断开设备热点。"""
        device = self._nmcli_wifi_device()
        if not device:
            return
        if previous_ssid and previous_ssid != ap_ssid:
            self._run_nmcli(["connection", "up", previous_ssid])
        else:
            self._run_nmcli(["device", "disconnect", device])

    def _run_netsh(
        self,
        args: list[str],
    ) -> Optional[subprocess.CompletedProcess]:
        """执行 netsh 并把可恢复的进程错误折叠为 ``None``。"""
        try:
            return self._netsh(args)
        except (OSError, subprocess.SubprocessError):
            return None

    def _run_nmcli(
        self,
        args: list[str],
    ) -> Optional[subprocess.CompletedProcess]:
        """执行 nmcli 并把可恢复的进程错误折叠为 ``None``。"""
        try:
            return self._nmcli(args)
        except (OSError, subprocess.SubprocessError):
            return None
