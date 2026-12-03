"""可中断的主机指标采集与 UDP 广播运行器。

桌面伴侣的界面需要在运行中随时暂停推送、切换刷新频率或换一张网卡，而
``pc_metrics.host.run`` 是面向命令行的阻塞循环，只适合独立进程。本模块
把同一套采集、编码与广播能力封装成可控制的后台线程：

- 暂停 / 恢复、改刷新间隔、换网卡都会立即唤醒等待中的线程；
- 每一拍重新解析当前网卡，本机 IPv4 变化时自动关闭旧套接字并重新绑定；
- 采集或发送失败只记录原因并退避重试，线程不会因单次异常退出；
- 状态通过 :meth:`MetricsRunner.status` 以快照形式提供给界面。

线程内不做任何阻塞式 UI 操作；身份标签（CPU/GPU/内存型号）也延迟到
首次发送前才解析，避免构造运行器时卡住界面。
"""

from __future__ import annotations

import ctypes
import ipaddress
import math
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import psutil

from pc_metrics.broadcaster import get_broadcast_address, send_packet
from pc_metrics.collectors import MetricsCollector
from pc_metrics.labels import resolve_identity_labels
from pc_metrics.protocol import encode_packet

# 与固件接收端口保持一致。
UDP_PORT = 8765
# 运行期允许的刷新间隔范围（秒）。界面白名单见
# ``companion.settings.ALLOWED_REFRESH_SECONDS``，这里只做最后收敛。
MIN_REFRESH_SECONDS = 0.2
MAX_REFRESH_SECONDS = 2.5
# 网卡名中出现这些关键字时视为虚拟/隧道适配器，自动选择时跳过。
_VIRTUAL_HINTS = (
    "loopback",
    "vethernet",
    "wsl",
    "vmware",
    "virtualbox",
    "hyper-v",
    "bluetooth",
    "isatap",
    "teredo",
    "tailscale",
    "wireguard",
    "tun",
    "tap",
    "docker",
    "veth",
    # 代理/组网类 TUN 网卡：它们会把默认路由劫持到 198.18.0.0/15 等虚拟网段。
    "clash",
    "mihomo",
    "sing-box",
    "v2ray",
    "nekoray",
    "sstap",
    "wintun",
)
# 无线网卡关键字：有线网卡在自动选择时额外加 10 分，优先有线链路。
_WIRELESS_HINTS = ("wi-fi", "wifi", "wlan", "wireless", "无线")
# 自动选网时跳过的非局域网网段：
# - 198.18.0.0/15 是 RFC 2544 网络互连基准测试段，Clash/Mihomo 等 TUN 代理
#   默认把虚拟网卡设成 198.18.0.1 并抢占默认路由；
# - 100.64.0.0/10 是运营商级 NAT 共享地址段，Tailscale 等组网工具常用；
# - 169.254.0.0/16 是链路本地地址，说明网卡没有拿到真实的 DHCP 租约。
# 这些网卡仍可被用户显式点名使用，只是不参与 "auto" 打分。
_NON_LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(network)
    for network in ("198.18.0.0/15", "100.64.0.0/10", "169.254.0.0/16")
)
# RFC 1918 私有地址段：真正的家庭/办公局域网，自动选择时额外加权。
_LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
# 连续失败后的重试等待时间，最后一档封顶。
_BACKOFF_SECONDS = (0.5, 1.0, 2.0, 5.0)
# GetIpForwardTable 的返回值：传入缓冲区不足，需要按回填的 size 重新申请。
_ERROR_INSUFFICIENT_BUFFER = 122
# 默认路由的 dwForwardDest 恒为 0（全零目的网段）。
_DEFAULT_ROUTE_DEST = 0


class _MIB_IPFORWARDROW(ctypes.Structure):
    """Windows IP 转发表单行（``MIB_IPFORWARDROW``），字段全为 32 位。

    ``dwForwardDest`` 为目的网段的网络字节序 DWORD，``dwForwardNextHop``
    为下一跳地址；其余字段与选网无关，但必须完整声明，否则
    ``ctypes.sizeof`` 会小于真实结构体，导致按行解析时错位。
    """

    _fields_ = (
        ("dwForwardDest", ctypes.c_uint32),
        ("dwForwardMask", ctypes.c_uint32),
        ("dwForwardPolicy", ctypes.c_uint32),
        ("dwForwardNextHop", ctypes.c_uint32),
        ("dwForwardIfIndex", ctypes.c_uint32),
        ("dwForwardType", ctypes.c_uint32),
        ("dwForwardProto", ctypes.c_uint32),
        ("dwForwardAge", ctypes.c_uint32),
        ("dwForwardNextHopAS", ctypes.c_uint32),
        ("dwForwardMetric1", ctypes.c_uint32),
        ("dwForwardMetric2", ctypes.c_uint32),
        ("dwForwardMetric3", ctypes.c_uint32),
        ("dwForwardMetric4", ctypes.c_uint32),
        ("dwForwardMetric5", ctypes.c_uint32),
    )


def _is_virtual_interface(name: str) -> bool:
    """判断网卡名是否属于虚拟、隧道或回环适配器。

    Args:
        name: ``psutil`` 返回的网卡名称，大小写不敏感。

    Returns:
        名称中包含 ``_VIRTUAL_HINTS`` 任一关键字时为 ``True``。匹配按子串
        进行，因为各系统命名差异很大（``tun0``、``vEthernet (WSL)``、
        ``Tailscale`` 等），单纯比较完整名称会漏判。
    """
    lowered = str(name).strip().lower()
    return any(hint in lowered for hint in _VIRTUAL_HINTS)


def _is_wireless_interface(name: str) -> bool:
    """判断网卡名是否更像无线适配器。

    Args:
        name: 网卡名称。

    Returns:
        命中 ``_WIRELESS_HINTS`` 时为 ``True``；未知名称按“可能是有线”
        处理，由默认路由地址的 100 分优先规则兜底。
    """
    lowered = str(name).strip().lower()
    return any(hint in lowered for hint in _WIRELESS_HINTS)


def _is_auto_address(address: str) -> bool:
    """判断本机 IPv4 是否可以参与自动选网。

    Args:
        address: 网卡上的 IPv4 地址字符串。

    Returns:
        ``True`` 表示这是常规局域网地址，可以参与 "auto" 打分。未指定、
        回环、组播地址，以及 ``198.18.0.0/15``（TUN 代理基准测试段）、
        ``100.64.0.0/10``（运营商级 NAT）、``169.254.0.0/16``（链路本地）
        网段内的地址一律返回 ``False``：它们要么根本发不到局域网，要么只是
        代理软件抢占默认路由的产物。
    """
    try:
        parsed = ipaddress.IPv4Address(address)
    except (ipaddress.AddressValueError, ValueError):
        return False
    if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast:
        return False
    return not any(parsed in network for network in _NON_LAN_NETWORKS)


def _default_route_ip() -> str | None:
    """探测当前默认路由对应的本机 IPv4 地址。

    通过 UDP ``connect`` 一个公网地址让系统按路由表选源地址；UDP 不会
    真正发包，因此断网时也不会产生流量。套接字必须关闭，否则每次选网
    都会泄漏一个句柄。

    Returns:
        本机 IPv4 地址字符串；无法连接、地址为 ``0.0.0.0`` 或结果非法时
        返回 ``None``，由调用方退回按网卡类型打分。
    """
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return None
    try:
        probe.connect(("223.5.5.5", 53))
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()

    try:
        parsed = ipaddress.IPv4Address(address)
    except (ipaddress.AddressValueError, ValueError):
        return None
    if parsed.is_unspecified:
        return None
    return str(parsed)


def _default_gateway_ips() -> list[str]:
    """读取 Windows 路由表中的所有默认网关地址。

    直接调用 ``iphlpapi!GetIpForwardTable`` 读取内核转发表，只保留
    ``dwForwardDest == 0``（默认路由）行的下一跳，并用
    :func:`_is_auto_address` 过滤掉 ``0.0.0.0``、链路本地等无效值。全程
    不创建子进程，避免在界面线程上等待 ``route print``。

    为什么需要它：代理软件（FlClash/Mihomo 等）会把 TUN 网卡设成
    ``198.18.0.1`` 并抢走 ``0.0.0.0/0``，此时 UDP 探测只能拿到假地址；但
    物理网卡上仍保留着指向真实路由器的默认路由项，据此就能判断哪个本机
    地址所在子网真正通向外网。

    Returns:
        去重后的默认网关 IPv4 字符串列表。非 Windows 平台、ctypes 不可用、
        系统调用失败或没有合法默认路由时返回空列表（所有失败路径都已折叠，
        本函数不向调用方抛错）。
    """
    if os.name != "nt":
        return []
    try:
        iphlpapi = ctypes.windll.iphlpapi
    except (AttributeError, OSError):
        return []
    get_table = iphlpapi.GetIpForwardTable
    get_table.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_int,
    )
    get_table.restype = ctypes.c_ulong

    # 第一次调用只问“需要多大缓冲区”，返回 122 属正常流程。
    size = ctypes.c_ulong(0)
    if get_table(None, ctypes.byref(size), 0) != _ERROR_INSUFFICIENT_BUFFER:
        return []
    buffer = ctypes.create_string_buffer(max(size.value, 1))
    if get_table(buffer, ctypes.byref(size), 0) != 0:
        return []

    header_size = ctypes.sizeof(ctypes.c_uint32)
    row_size = ctypes.sizeof(_MIB_IPFORWARDROW)
    try:
        count = int(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[0])
    except (TypeError, ValueError):
        return []
    if count <= 0 or header_size + row_size * count > len(buffer.raw):
        return []
    rows = (_MIB_IPFORWARDROW * count).from_buffer_copy(
        buffer.raw[header_size : header_size + row_size * count]
    )

    gateways: list[str] = []
    for row in rows:
        if row.dwForwardDest != _DEFAULT_ROUTE_DEST:
            continue
        # DWORD 里存的是网络字节序地址，按小端打包才能还原点分十进制。
        try:
            gateway = socket.inet_ntoa(struct.pack("<I", row.dwForwardNextHop))
        except (OSError, struct.error):
            continue
        if _is_auto_address(gateway):
            gateways.append(gateway)
    return list(dict.fromkeys(gateways))


def _ipv4_candidates(*, include_virtual: bool = False) -> list[tuple[str, str, str, str]]:
    """枚举可用于广播的网卡、本机 IPv4 与定向广播地址。

    Args:
        include_virtual: 为 ``True`` 时保留虚拟/隧道网卡与虚拟网段地址，供
            用户显式指定；自动选择固定使用 ``False``，除按名称过滤外还会跳过
            ``_NON_LAN_NETWORKS`` 中的地址，避免 Clash 之类改名的 TUN 网卡
            混入候选。

    Returns:
        按网卡名排序的 ``(名称, 本机 IPv4, 广播地址, 子网掩码)`` 列表。同一
        网卡上的每个合法单播 IPv4 都会保留为一条独立候选——物理网卡挂多个
        地址（如 ``192.168.2.1/24`` 与 ``192.168.10.9/24``）时，只有全部保留
        才能按默认网关找到真正连通设备的子网；未启用、无地址、地址非法或
        子网不支持定向广播的网卡会被静默跳过。

    Raises:
        RuntimeError: ``psutil`` 读取网卡信息失败时抛出。
    """
    try:
        addresses = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except psutil.Error as exc:
        detail = str(exc) or exc.__class__.__name__
        raise RuntimeError(f"无法读取网卡信息：{detail}") from exc

    candidates: list[tuple[str, str, str, str]] = []
    for name in sorted(addresses):
        if not include_virtual and _is_virtual_interface(name):
            continue
        status = stats.get(name)
        if status is None or not status.isup:
            continue
        for entry in addresses[name]:
            if entry.family != socket.AF_INET:
                continue
            address = entry.address
            netmask = entry.netmask
            if not address or not netmask:
                continue
            try:
                # 该函数同时校验地址是否为合法单播，并拒绝 /31、/32 等
                # 无法定向广播的子网。
                broadcast = get_broadcast_address(address, netmask)
            except ValueError:
                continue
            if not include_virtual and not _is_auto_address(address):
                continue
            candidates.append((name, address, broadcast, netmask))
    return candidates


def list_available_interfaces() -> list[str]:
    """返回可用于上报指标的物理网卡名列表。

    Returns:
        已排序且去重的网卡名列表；过滤掉未启用、虚拟/隧道以及没有合法
        IPv4 地址的适配器，也过滤掉只剩 ``198.18.0.0/15``、``100.64.0.0/10``、
        ``169.254.0.0/16`` 地址的伪局域网网卡。多 IP 网卡只出现一次，避免
        界面下拉框重复。没有可用网卡时返回空列表。

    Raises:
        RuntimeError: 无法读取网卡信息时抛出。
    """
    # 迭代顺序已是网卡名升序，按名去重即可同时保留排序。
    return list(dict.fromkeys(name for name, _, _, _ in _ipv4_candidates()))


def _pick_candidate(
    candidates: list[tuple[str, str, str, str]],
    gateway_ips_fn: Callable[[], list[str]],
) -> tuple[str, str, str, str]:
    """在同组候选地址中按网关子网、默认路由与链路类型打分选优。

    打分规则（可叠加）：

    * ``+500``：候选地址所在子网包含某个真实默认网关。这是识别“物理网卡
      挂着多个地址时哪个才通向设备”的唯一可靠信号，也比被 TUN 劫持的
      默认路由更可信，因此权重最高；
    * ``+100``：候选地址等于默认路由源地址（未被代理劫持时的强信号）；
    * ``+10``：非无线网卡（有线链路更稳定）；
    * ``+1``：RFC 1918 私有地址。

    分数最高者胜出，同分时保留先出现（名称/地址枚举顺序）的候选，保证每次
    结果可复现。

    Args:
        candidates: :func:`_ipv4_candidates` 返回的候选子集，调用方保证非空。
        gateway_ips_fn: 默认网关读取函数，返回 ``192.168.10.1`` 之类的地址。

    Returns:
        胜出的 ``(名称, 本机 IPv4, 广播地址, 子网掩码)``。
    """
    route_ip = _default_route_ip()
    try:
        gateway_ips = list(gateway_ips_fn())
    except (OSError, ValueError, RuntimeError):
        # 读路由表失败不应阻止选网，退回只看默认路由与链路类型打分。
        gateway_ips = []

    best = candidates[0]
    best_score = -1
    for candidate in candidates:
        name, address, _broadcast, netmask = candidate
        score = 0
        if gateway_ips:
            subnet = ipaddress.IPv4Network(f"{address}/{netmask}", strict=False)
            for gateway in gateway_ips:
                try:
                    parsed_gateway = ipaddress.IPv4Address(gateway)
                except (ipaddress.AddressValueError, ValueError):
                    continue
                if parsed_gateway in subnet:
                    score += 500
                    break
        # 只有落在候选（即非虚拟、非隧道网段）上的默认路由地址才值得重奖，
        # 避免 TUN 网卡把系统默认路由抢走时把分数加给错误目标。
        if route_ip is not None and address == route_ip:
            score += 100
        if not _is_wireless_interface(name):
            score += 10
        # 优先 RFC 1918 私有地址：候选虽已排除隧道网段，但仍可能混入公网地址。
        parsed_address = ipaddress.IPv4Address(address)
        if any(parsed_address in network for network in _LAN_NETWORKS):
            score += 1
        if score > best_score:
            best, best_score = candidate, score
    return best


def select_active_interface(
    preferred_nic: str = "auto",
    *,
    gateway_ips_fn: Callable[[], list[str]] | None = None,
) -> tuple[str, str, str]:
    """选择本次广播使用的网卡、源地址与子网广播地址。

    自动模式的候选先按名称排除虚拟/隧道适配器，再按地址排除 TUN 代理常用
    的 ``198.18.0.0/15``、运营商级 NAT ``100.64.0.0/10`` 与链路本地
    ``169.254.0.0/16``，因此即使 Clash 之类把网卡改成无法识别的名字，也不
    会抢走默认路由。打分规则见 :func:`_pick_candidate`：默认网关所在子网
    ``+500``、本机地址等于默认路由源地址 ``+100``、非无线网卡 ``+10``、
    RFC 1918 地址 ``+1``。

    显式指定网卡时只在同名网卡的多个地址之间打分（允许 VPN、TUN 等虚拟
    网卡，因为这是使用者明确指定的路径），因此双 IP 物理网卡同样会选中
    有网关的那个地址，而不是盲取第一条。

    Args:
        preferred_nic: 网卡名称；``"auto"`` 或空字符串表示自动选择。
        gateway_ips_fn: 默认网关读取函数，默认 :func:`_default_gateway_ips`；
            测试可注入固定列表，避免依赖宿主机真实路由表。

    Returns:
        ``(网卡名, 本机 IPv4 地址, 定向广播地址)``。

    Raises:
        RuntimeError: 指定的网卡不存在/不可用，或系统中没有任何可用网卡。
    """
    if not isinstance(preferred_nic, str):
        raise RuntimeError("网卡名称必须是字符串")
    preferred = preferred_nic.strip()
    gateway_reader = gateway_ips_fn or _default_gateway_ips

    if preferred and preferred.lower() != "auto":
        candidates = _ipv4_candidates(include_virtual=True)
        matched = [candidate for candidate in candidates if candidate[0] == preferred]
        if not matched:
            names = (
                "、".join(dict.fromkeys(candidate[0] for candidate in candidates))
                or "（无）"
            )
            raise RuntimeError(f"网卡“{preferred}”不可用；当前可用网卡：{names}")
        best = _pick_candidate(matched, gateway_reader)
        return best[0], best[1], best[2]

    candidates = _ipv4_candidates()
    if not candidates:
        raise RuntimeError("没有发现可用的 IPv4 网卡，请检查网络连接")
    best = _pick_candidate(candidates, gateway_reader)
    return best[0], best[1], best[2]


def _open_broadcast_socket(local_ip: str) -> socket.socket:
    """创建绑定到指定本机地址的 UDP 广播套接字。

    Args:
        local_ip: 网卡选择阶段得到的本机 IPv4 地址。

    Returns:
        已开启 ``SO_BROADCAST`` 且绑定 ``(local_ip, 0)`` 的套接字。绑定固定
        源地址可保证数据从选中的网卡发出，而不是由系统路由表临时决定。

    Raises:
        ValueError: 地址为空时抛出。
        OSError: 创建、设置选项或绑定失败时抛出；失败路径会先关闭套接字。
    """
    if not isinstance(local_ip, str) or not local_ip:
        raise ValueError("本机 IPv4 地址必须是非空字符串")
    udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        udp_socket.bind((local_ip, 0))
    except OSError:
        udp_socket.close()
        raise
    return udp_socket


def _positive_seconds(value: Any) -> float:
    """把外部刷新间隔规整为有限正数。

    Args:
        value: 候选间隔秒数。布尔值、非数字、NaN、Inf 与非正数均非法；
            超大整数转 ``float`` 溢出同样按非法处理。

    Returns:
        有效的浮点秒数。

    Raises:
        ValueError: 输入不是有限正数时抛出。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("刷新间隔必须是数字")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("刷新间隔必须是有限正数") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError("刷新间隔必须是有限正数")
    return number


def _backoff_delay(failure_count: int) -> float:
    """返回连续失败后的重试等待时间。

    Args:
        failure_count: 连续失败次数，从 1 开始。

    Returns:
        按 ``_BACKOFF_SECONDS`` 递增的等待秒数，最后一档封顶 5 秒。
    """
    index = max(0, min(failure_count - 1, len(_BACKOFF_SECONDS) - 1))
    return _BACKOFF_SECONDS[index]


class MetricsRunner:
    """在后台线程中循环采集并广播主机指标。

    每一拍先解析网卡，若网卡名或本机 IPv4 变化就重建套接字（采集器只在
    网卡名变化时重建）；随后采样、编码并发送一个 UDP 数据报。所有等待都
    基于同一把锁上的条件变量，并由只增不减的状态序号消除丢失唤醒：暂停、
    恢复、改频、换网卡与停止都会立即生效，不需要等满一个刷新周期，也不会
    在“刚检查完状态、还没开始等待”的缝隙里错过通知。

    ``MetricsCollector`` 首次调用只建立基线并返回 ``None``，此时不会发送
    数据包。采集或发送失败只记录到 ``status()["last_error"]`` 并按退避
    重试，线程不会因单次异常退出，直到调用 :meth:`stop`。
    """

    def __init__(
        self,
        *,
        refresh_s: float = 1.0,
        nic: str = "auto",
        port: int = UDP_PORT,
        collector_factory: Callable[[str], MetricsCollector] | None = None,
        resolve_endpoint: Callable[[str], tuple[str, str, str]] | None = None,
        socket_factory: Callable[[str], socket.socket] | None = None,
        label_resolver: Callable[[], dict[str, str]] | None = None,
        wall_clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        """初始化运行器，但不启动线程、不触碰网卡。

        Args:
            refresh_s: 采样间隔（秒）。这里只要求有限正数，允许测试使用
                0.03 这类小值；面向界面的 :meth:`set_refresh_s` 会把值
                收敛到 0.2–2.5 秒。
            nic: 网卡名或 ``"auto"``。
            port: UDP 广播端口，默认 8765。
            collector_factory: 采集器工厂，默认按网卡名创建
                :class:`MetricsCollector`；测试可注入替身。
            resolve_endpoint: 网卡解析函数，默认
                :func:`select_active_interface`。
            socket_factory: 套接字工厂，默认 :func:`_open_broadcast_socket`。
            label_resolver: 身份标签解析函数，默认
                :func:`resolve_identity_labels`；在线程内首次发送前调用，
                避免构造函数阻塞界面。
            wall_clock: 墙上时钟，默认 ``time.time``，用于数据包时间戳。
            monotonic: 单调时钟，默认 ``time.monotonic``，用于节拍控制。

        Raises:
            ValueError: ``refresh_s`` 不是有限正数，或端口、网卡名非法。
        """
        interval = _positive_seconds(refresh_s)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("UDP 端口必须在 1–65535 之间")
        if not isinstance(nic, str) or not nic.strip():
            raise ValueError("网卡名称必须是非空字符串，自动选择请使用 auto")

        self._refresh_s = interval
        self._nic = nic.strip()
        self._port = port

        self._collector_factory = collector_factory or MetricsCollector
        self._resolve_endpoint = resolve_endpoint or select_active_interface
        self._socket_factory = socket_factory or _open_broadcast_socket
        self._label_resolver = label_resolver or resolve_identity_labels
        self._wall_clock = wall_clock or time.time
        self._monotonic = monotonic or time.monotonic

        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._state_seq = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._paused = False
        self._seq = 0
        self._sent = 0
        self._last_error: str | None = None
        self._active_nic: str | None = None
        self._local_ip: str | None = None
        self._broadcast: str | None = None
        self._labels: dict[str, str] | None = None

    def start(self) -> None:
        """启动后台采集线程；线程已在运行时为空操作。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            thread = threading.Thread(
                target=self._run,
                name="companion-metrics-runner",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def stop(self) -> None:
        """请求线程退出并等待其关闭套接字。

        可重复调用；线程最多等待 5 秒，避免界面退出时无限阻塞。停止信号
        会在锁内递增状态序号并唤醒条件变量，因此哪怕线程正停在“暂停”分支
        上，也会立刻返回而不是挂到 join 超时。
        """
        with self._lock:
            thread = self._thread
            self._stop.set()
            self._state_seq += 1
            self._cv.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def set_paused(self, paused: bool) -> None:
        """暂停或恢复采样与发送，并立即唤醒等待中的线程。

        Args:
            paused: ``True`` 暂停，``False`` 恢复。

        Raises:
            ValueError: ``paused`` 不是布尔值时抛出。
        """
        if not isinstance(paused, bool):
            raise ValueError("暂停状态必须是布尔值")
        with self._lock:
            self._paused = paused
            self._state_seq += 1
            self._cv.notify_all()

    def set_refresh_s(self, refresh_s: float) -> float:
        """设置刷新间隔并立即唤醒线程。

        界面的 0.5 / 1.0 / 2.0 秒白名单由 ``companion.settings`` 在设置
        边界校验；这里是运行期最后一道防线，把任意数值收敛到
        ``MIN_REFRESH_SECONDS``–``MAX_REFRESH_SECONDS``，避免零/负间隔让
        线程空转打满 CPU。

        Args:
            refresh_s: 期望的间隔秒数，必须是有限正数。

        Returns:
            实际生效的间隔秒数。

        Raises:
            ValueError: 输入不是有限正数（含 ``<= 0``、NaN、Inf、bool）。
        """
        interval = _positive_seconds(refresh_s)
        effective = min(max(interval, MIN_REFRESH_SECONDS), MAX_REFRESH_SECONDS)
        with self._lock:
            self._refresh_s = effective
            self._state_seq += 1
            self._cv.notify_all()
        return effective

    def set_nic(self, nic: str) -> None:
        """切换网卡，并立即唤醒线程重新解析地址与绑定套接字。

        Args:
            nic: 网卡名或 ``"auto"``。

        Raises:
            ValueError: 名称不是非空字符串时抛出。
        """
        if not isinstance(nic, str) or not nic.strip():
            raise ValueError("网卡名称必须是非空字符串，自动选择请使用 auto")
        with self._lock:
            self._nic = nic.strip()
            self._state_seq += 1
            self._cv.notify_all()

    def status(self) -> dict[str, Any]:
        """返回线程状态与最近一次运行结果的快照。

        Returns:
            包含 ``running``、``paused``、``refresh_s``、``nic``、
            ``active_nic``、``local_ip``、``broadcast``、``seq``、
            ``sent``、``last_error`` 的字典。返回值是独立副本，调用方
            修改它不会影响运行器内部状态。
        """
        with self._lock:
            return {
                "running": self._thread is not None and self._thread.is_alive(),
                "paused": self._paused,
                "refresh_s": self._refresh_s,
                "nic": self._nic,
                "active_nic": self._active_nic,
                "local_ip": self._local_ip,
                "broadcast": self._broadcast,
                "seq": self._seq,
                "sent": self._sent,
                "last_error": self._last_error,
            }

    def _run(self) -> None:
        """后台线程主循环：解析网卡、采样、编码并广播，直到被停止。"""
        endpoint: tuple[str, str, str] | None = None
        udp_socket: socket.socket | None = None
        collector: MetricsCollector | None = None
        collector_nic: str | None = None
        failures = 0
        last_sent_at: float | None = None

        try:
            while not self._stop.is_set():
                paused, nic, interval, seen_seq = self._snapshot_controls()
                if paused:
                    # 暂停期间不采样也不发送。恢复、换网卡、改频或停止都会
                    # 递增状态序号并唤醒，因此这里不需要超时轮询。
                    self._wait_for_state(seen_seq, None)
                    continue

                try:
                    candidate = self._resolve_endpoint(nic)
                except (RuntimeError, OSError, ValueError, psutil.Error) as exc:
                    failures += 1
                    endpoint, udp_socket, collector, collector_nic = (
                        self._handle_step_error(udp_socket, f"网卡解析失败：{exc}")
                    )
                    self._wait_for_state(seen_seq, _backoff_delay(failures))
                    continue

                if candidate != endpoint or udp_socket is None:
                    try:
                        replacement = self._socket_factory(candidate[1])
                    except (OSError, ValueError) as exc:
                        failures += 1
                        endpoint, udp_socket, collector, collector_nic = (
                            self._handle_step_error(
                                udp_socket, f"广播套接字绑定失败：{exc}"
                            )
                        )
                        self._wait_for_state(seen_seq, _backoff_delay(failures))
                        continue
                    self._close_socket(udp_socket)
                    udp_socket = replacement
                    endpoint = candidate
                    self._publish_endpoint(candidate)

                if collector is None or collector_nic != endpoint[0]:
                    try:
                        collector = self._collector_factory(endpoint[0])
                    except (ValueError, OSError, psutil.Error) as exc:
                        failures += 1
                        endpoint, udp_socket, collector, collector_nic = (
                            self._handle_step_error(
                                udp_socket, f"采集器初始化失败：{exc}"
                            )
                        )
                        self._wait_for_state(seen_seq, _backoff_delay(failures))
                        continue
                    collector_nic = endpoint[0]

                started_at = self._monotonic()
                try:
                    sample = collector.sample()
                except (ValueError, OSError, psutil.Error) as exc:
                    # 网卡消失或计数器读取失败：丢弃当前套接字，下一拍重新
                    # 解析网卡，避免持续往失效接口发送。
                    failures += 1
                    endpoint, udp_socket, collector, collector_nic = (
                        self._handle_step_error(udp_socket, f"采样失败：{exc}")
                    )
                    self._wait_for_state(seen_seq, _backoff_delay(failures))
                    continue

                if sample is not None:
                    try:
                        packet = self._build_packet(sample)
                        send_packet(udp_socket, packet, endpoint[2], self._port)
                    except (ValueError, KeyError, TypeError) as exc:
                        # 数据本身不合法：换套接字也没用，保留连接等待下一次
                        # 采样，避免把线程拖进无意义的退避循环。
                        self._record_error(f"数据包无效：{exc}")
                    except OSError as exc:
                        failures += 1
                        endpoint, udp_socket, collector, collector_nic = (
                            self._handle_step_error(udp_socket, f"发送失败：{exc}")
                        )
                        self._wait_for_state(seen_seq, _backoff_delay(failures))
                        continue
                    else:
                        failures = 0
                        self._record_sent()
                        sent_at = self._monotonic()
                        # 设备端按“多久没收到包”切时钟页。把异常长的发包
                        # 间隔打出来，跳页时就能区分是主机采样阻塞还是
                        # 网络丢包，不必拆机看串口。
                        if (
                            last_sent_at is not None
                            and sent_at - last_sent_at > interval * 1.5
                        ):
                            print(
                                f"指标包间隔 {sent_at - last_sent_at:.2f} 秒"
                                f"（节拍 {interval:g} 秒），"
                                "设备端可能短暂判定主机离线。",
                                file=sys.stderr,
                            )
                        last_sent_at = sent_at

                remaining = interval - (self._monotonic() - started_at)
                if remaining > 0:
                    self._wait_for_state(seen_seq, remaining)
        finally:
            self._close_socket(udp_socket)

    def _build_packet(self, sample: dict[str, float | int | None]) -> bytes:
        """把一次采样编码为 v3 协议数据报。

        序号在锁内读取并递增，保证 ``status()["seq"]`` 与数据包序号一致；
        锁只在自增时持有，绝不覆盖 ``collector.sample()``、JSON 编码或
        网络发送，避免界面查询状态时被慢操作阻塞。

        Args:
            sample: :meth:`MetricsCollector.sample` 返回的指标字典。

        Returns:
            可直接发送的 UTF-8 JSON 字节串。

        Raises:
            ValueError: 采样值非法或编码结果超过协议上限时抛出。
        """
        labels = self._ensure_labels()
        with self._lock:
            seq = self._seq
            self._seq = (self._seq + 1) & 0xFFFFFFFF
        return encode_packet(
            seq=seq,
            sampled_at=int(self._wall_clock()),
            cpu=sample["cpu"],
            gpu=sample["gpu"],
            ram=sample["ram"],
            rx=sample["rx"],
            tx=sample["tx"],
            gpu_mem_used=sample["gpu_mem_used"],
            gpu_mem_total=sample["gpu_mem_total"],
            cpu_label=labels["cpu_label"],
            gpu_label=labels["gpu_label"],
            ram_label=labels["ram_label"],
        )

    def _ensure_labels(self) -> dict[str, str]:
        """解析并缓存 CPU/GPU/内存身份标签。

        Returns:
            含 ``cpu_label``、``gpu_label``、``ram_label`` 的字典。解析器
            异常或缺少字段时使用中性占位符，保证不会因为型号探测失败而
            停止上报。
        """
        if self._labels is not None:
            return self._labels
        try:
            labels = self._label_resolver()
        except (OSError, ValueError, RuntimeError):
            labels = {}
        self._labels = {
            "cpu_label": labels.get("cpu_label") or "CPU",
            "gpu_label": labels.get("gpu_label") or "GPU",
            "ram_label": labels.get("ram_label") or "RAM",
        }
        return self._labels

    def _snapshot_controls(self) -> tuple[bool, str, float, int]:
        """在一次加锁中读取暂停状态、网卡、刷新间隔与状态序号。

        Returns:
            ``(暂停中, 网卡名, 刷新间隔, 状态序号)``。状态序号要在本轮工作
            开始前取走并交给 :meth:`_wait_for_state`，任何控制调用都会递增
            它，从而保证本轮结束后的等待不会错过通知。
        """
        with self._lock:
            return self._paused, self._nic, self._refresh_s, self._state_seq

    def _wait_for_state(self, seen_seq: int, timeout: float | None) -> None:
        """等待控制状态变化、停止信号或超时。

        调用前记录的状态序号 ``seen_seq`` 用于消除丢失唤醒：若 ``stop``、
        ``set_paused``、``set_refresh_s`` 或 ``set_nic`` 恰好发生在“检查状态”
        与“进入等待”之间，序号已经变化，本函数立即返回而不是睡满超时。

        调用方不得已经持有 ``self._lock``：条件变量与它共用同一把锁，重复
        获取会死锁。

        Args:
            seen_seq: 进入本轮工作前记录的 ``_state_seq``。
            timeout: 最长等待秒数；``None`` 表示一直等到状态变化或停止。
        """
        with self._cv:
            while not self._stop.is_set() and self._state_seq == seen_seq:
                if not self._cv.wait(timeout):
                    return

    def _handle_step_error(
        self, udp_socket: socket.socket | None, message: str
    ) -> tuple[None, None, None, None]:
        """统一处理单拍失败：关闭套接字、清空端点、记录原因。

        顺序刻意先清理资源再记录错误：观察者一旦在 ``status()`` 里看到
        ``last_error``，就同时能看到 ``active_nic``/``local_ip``/
        ``broadcast`` 已清空，不会读到“报错了但仍展示旧网卡”的中间状态。

        Args:
            udp_socket: 当前套接字；``None`` 时只做状态清理。
            message: 写入 ``status()["last_error"]`` 的中文失败原因。

        Returns:
            固定返回 ``(None, None, None, None)``，供调用方一次性重置
            ``endpoint``、套接字、采集器与采集器网卡名，避免在主循环里
            重复四段相同的清理代码。
        """
        self._close_socket(udp_socket)
        self._clear_endpoint()
        self._record_error(message)
        return (None, None, None, None)

    def _publish_endpoint(self, endpoint: tuple[str, str, str]) -> None:
        """把当前生效的网卡、源地址与广播地址写入状态快照。"""
        with self._lock:
            self._active_nic, self._local_ip, self._broadcast = endpoint

    def _clear_endpoint(self) -> None:
        """清空已发布的网卡、源地址与广播地址。

        失败后旧端点已经失效，继续展示会让界面误以为还在往原网卡发送。
        """
        with self._lock:
            self._active_nic = None
            self._local_ip = None
            self._broadcast = None

    def _record_error(self, message: str) -> None:
        """记录最近一次失败原因，供界面展示。"""
        with self._lock:
            self._last_error = message

    def _record_sent(self) -> None:
        """累计成功发送的数据包数量并清除上一次错误。"""
        with self._lock:
            self._sent += 1
            self._last_error = None

    @staticmethod
    def _close_socket(udp_socket: socket.socket | None) -> None:
        """安全关闭套接字；重复关闭或关闭失败都不影响主循环。"""
        if udp_socket is None:
            return
        try:
            udp_socket.close()
        except OSError:
            pass
