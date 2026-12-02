#!/usr/bin/env python3
"""封闭外壳内的 Pico W 固件升级与现场诊断工具。

设备装进外壳后无法再按住 BOOTSEL 上电，因此升级分两步：

1. 通过 USB CDC 发送 ``{"prv":"bootsel"}``，固件调用 ``reset_usb_boot()``
   复位进 ROM 的 UF2 模式，系统出现 ``RPI-RP2`` 磁盘；
2. 把 UF2 拷进该磁盘，芯片自动重启进入新固件，再回读 ``info`` 确认版本。

第 1 步依赖固件内置的 ``bootsel`` 指令（本版本新增）。更早的固件没有这条
指令，首次升级仍需开壳按住 BOOTSEL；之后的每次升级都可以只用一根 USB 线。

用法：
    python tools/flash_pico.py --info                 # 只读设备状态
    python tools/flash_pico.py --wx                   # 触发一次天气重试
    python tools/flash_pico.py                        # 烧录默认 UF2
    python tools/flash_pico.py --uf2 path/to/x.uf2
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sys
import time
from typing import Any

# Raspberry Pi 官方 USB VID：Pico W 的 CDC 串口固定使用该厂商号。
PICO_USB_VID = 0x2E8A
BOOTSEL_COMMAND = '{"prv":"bootsel"}'
INFO_COMMAND = '{"prv":"info"}'
WX_COMMAND = '{"prv":"wx"}'
DEFAULT_UF2 = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "pico_freertos_firmware",
    "build",
    "pico_status_screen.uf2",
)


def _load_serial() -> tuple[Any, Any]:
    """导入 pyserial；缺失时给出可执行的安装提示而不是堆栈。"""
    try:
        import serial
        from serial.tools import list_ports
    except ImportError as exc:  # pragma: no cover - 环境问题
        raise SystemExit(
            "缺少 pyserial。请先执行：pip install -r requirements-host.txt"
        ) from exc
    return serial, list_ports


def _ports(list_ports: Any) -> list[str]:
    """列出当前所有 Pico（VID 0x2E8A）串口。"""
    return [
        str(port.device)
        for port in list_ports.comports()
        if getattr(port, "vid", None) == PICO_USB_VID
    ]


def _read_frame(serial_module: Any, port: str, command: str, timeout: float) -> dict | None:
    """向设备发送一条 JSON 指令并解析 ``@PRV:`` 应答。

    设备日志与协议帧共用同一个 CDC 口，因此必须按行读取直到出现帧头，
    不能假设第一行就是应答。
    """
    try:
        handle = serial_module.Serial(port, 115200, timeout=0.2, write_timeout=1.0)
    except (serial_module.SerialException, OSError) as exc:
        raise SystemExit(f"打不开串口 {port}：{exc}") from exc

    deadline = time.monotonic() + timeout
    try:
        # 刚打开 CDC 时主机端 DTR 建立需要一点时间，立刻写会丢掉第一行。
        time.sleep(0.15)
        handle.reset_input_buffer()
        handle.write((command + "\n").encode("ascii"))
        handle.flush()
        while time.monotonic() < deadline:
            raw = handle.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("@PRV:"):
                continue
            try:
                parsed = json.loads(line[len("@PRV:") :].strip())
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None
    finally:
        handle.close()


def _pick_port(list_ports: Any, requested: str | None, timeout: float = 5.0) -> str:
    """选择设备串口：优先命令行指定，否则按 VID 自动枚举。"""
    if requested:
        return requested
    deadline = time.monotonic() + timeout
    while True:
        candidates = _ports(list_ports)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise SystemExit(
                "检测到多个 Pico 串口，请用 --port 指定：" + "、".join(candidates)
            )
        if time.monotonic() >= deadline:
            raise SystemExit(
                "没有检测到 Pico W 串口。请确认 USB 数据线已连接、"
                "设备已上电，或在系统里查看 /dev/ttyACM*（Windows 为 COMx）。"
            )
        time.sleep(0.3)


def _volume_roots() -> list[str]:
    """返回当前可能挂载 UF2 磁盘的根目录。"""
    if sys.platform.startswith("win"):
        import ctypes
        import string

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        return [
            f"{letter}:\\"
            for index, letter in enumerate(string.ascii_uppercase)
            if mask & (1 << index)
        ]
    if sys.platform == "darwin":
        return glob.glob("/Volumes/*")
    roots = glob.glob("/media/*/*") + glob.glob("/run/media/*/*") + glob.glob("/mnt/*")
    return [root for root in roots if os.path.isdir(root)]


def _find_uf2_volume(timeout: float) -> str | None:
    """等待并返回带有 ``INFO_UF2.TXT`` 的磁盘根目录。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for root in _volume_roots():
            if os.path.isfile(os.path.join(root, "INFO_UF2.TXT")):
                return root
        time.sleep(0.5)
    return None


def _flush(path: str) -> None:
    """尽量把数据刷到磁盘，避免设备在缓存落盘前重启。"""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        descriptor = None
    if descriptor is not None:
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)
    sync = getattr(os, "sync", None)
    if callable(sync):
        sync()


def _wait_for_firmware(
    serial_module: Any, list_ports: Any, timeout: float
) -> dict | None:
    """等待设备以新固件重新枚举为 CDC，并回读 info。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for port in _ports(list_ports):
            try:
                info = _read_frame(serial_module, port, INFO_COMMAND, timeout=2.0)
            except SystemExit:
                continue
            if info and info.get("prv") == "info":
                return info
        time.sleep(0.5)
    return None


def _flash(args: argparse.Namespace) -> int:
    """执行「进 BOOTSEL → 拷贝 UF2 → 回读版本」全流程。"""
    serial_module, list_ports = _load_serial()
    uf2 = os.path.abspath(args.uf2)
    if not os.path.isfile(uf2):
        raise SystemExit(
            f"找不到固件 {uf2}。请先在 pico_freertos_firmware/ 下执行 ./build.sh。"
        )

    port = _pick_port(list_ports, args.port)
    info = _read_frame(serial_module, port, INFO_COMMAND, timeout=3.0)
    if not info:
        raise SystemExit(f"{port} 没有回应 info 指令，无法确认这是本项目设备。")
    print(f"当前固件：{info.get('fw')}  MAC {info.get('mac')}  端口 {port}")

    reply = _read_frame(serial_module, port, BOOTSEL_COMMAND, timeout=3.0)
    if not reply or reply.get("status") != "rebooting":
        raise SystemExit(
            "设备不支持 bootsel 指令（旧固件）。首次升级只能开壳：\n"
            "  1. 拧下后盖 2 颗 M2.5 自攻丝，取下后盖；\n"
            "  2. 按住 BOOTSEL 的同时插上 USB，系统出现 RPI-RP2 磁盘；\n"
            f"  3. 把 {uf2} 拷进该磁盘。\n"
            "烧录本版本之后，后续升级就可以只用一根 USB 线。"
        )
    print("设备已收到 bootsel，等待 RPI-RP2 磁盘出现…")

    volume = _find_uf2_volume(args.bootsel_timeout)
    if volume is None:
        raise SystemExit(
            "等待 RPI-RP2 磁盘超时。请检查 USB 线是否只供电不传数据，"
            "或手动确认系统是否挂载了新磁盘。"
        )

    destination = os.path.join(volume, os.path.basename(uf2))
    print(f"写入 {destination} …")
    try:
        shutil.copyfile(uf2, destination)
    except OSError as exc:
        raise SystemExit(
            f"写入失败：{exc}\n"
            "Linux 上若是权限问题，请确认该磁盘由当前用户挂载（部分发行版"
            "会自动挂到 /run/media/$USER/RPI-RP2）。"
        ) from exc
    _flush(destination)

    print("等待设备重启并回读版本…")
    new_info = _wait_for_firmware(serial_module, list_ports, args.reboot_timeout)
    if not new_info:
        raise SystemExit(
            "固件已写入，但设备没有重新枚举。请拔插一次 USB 后执行 "
            "`python tools/flash_pico.py --info` 确认。"
        )
    if info.get("fw") == new_info.get("fw") and not args.allow_same_version:
        print(
            f"注意：版本号仍为 {new_info.get('fw')}（若本次未改版本号属正常）。"
        )
    if int(new_info.get("cmdset", 0) or 0) < 2:
        print(
            "警告：设备没有报告 cmdset>=2，可能仍在运行旧固件。"
            "请执行 `--info` 确认 cmdset 字段是否存在。"
        )
    print(f"升级完成：{new_info.get('fw')}  wifi={new_info.get('wifi')}")
    return 0


def _diagnose(args: argparse.Namespace) -> int:
    """读取设备 info；可选触发一次天气重试。"""
    serial_module, list_ports = _load_serial()
    port = _pick_port(list_ports, args.port)
    if args.wx:
        reply = _read_frame(serial_module, port, WX_COMMAND, timeout=3.0)
        print(f"天气重试：{reply}")
    info = _read_frame(serial_module, port, INFO_COMMAND, timeout=3.0)
    if not info:
        raise SystemExit(f"{port} 没有回应 info 指令。")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if int(info.get("cmdset", 0) or 0) < 2:
        print(
            "\n判定：仍是旧固件（无 cmdset 或低于 2），不支持 bootsel/wx，"
            "需要先开壳烧录一次。"
        )
    return 0


def _stream_log(args: argparse.Namespace, seconds: float) -> int:
    """持续打印设备串口输出，用于抓 ``天气XXX失败`` 这类一次性日志。

    设备日志与 ``@PRV`` 协议帧共用同一个 CDC 口。默认只监听；带 ``--wx``
    时先发一条重试指令再监听，以便失败信息立刻出现。天气初始化失败时每
    60 秒重试一次，建议至少抓 70 秒。
    """
    serial_module, list_ports = _load_serial()
    port = _pick_port(list_ports, args.port)
    try:
        handle = serial_module.Serial(port, 115200, timeout=0.3)
    except (serial_module.SerialException, OSError) as exc:
        raise SystemExit(f"打不开串口 {port}：{exc}") from exc

    seconds = max(1.0, float(seconds))
    print(f"监听 {port} 共 {seconds:g} 秒（Ctrl+C 提前结束）…")
    deadline = time.monotonic() + seconds
    try:
        if args.wx:
            time.sleep(0.15)
            handle.reset_input_buffer()
            handle.write((WX_COMMAND + "\n").encode("ascii"))
            handle.flush()
            print("已发送 wx：立即重试一次天气。")
        while time.monotonic() < deadline:
            raw = handle.readline()
            if not raw:
                continue
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                print(f"{time.strftime('%H:%M:%S')}  {text}")
    except KeyboardInterrupt:
        print("\n已停止监听。")
    finally:
        try:
            handle.close()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    """解析命令行并分派到烧录或诊断。"""
    parser = argparse.ArgumentParser(description="Pico W 封闭外壳固件升级与诊断")
    parser.add_argument("--uf2", default=DEFAULT_UF2, help="待烧录的 UF2 路径")
    parser.add_argument("--port", default=None, help="串口设备名，默认自动枚举")
    parser.add_argument("--info", action="store_true", help="只读取设备状态")
    parser.add_argument("--wx", action="store_true", help="触发一次天气立即重试")
    parser.add_argument(
        "--log",
        nargs="?",
        const=30.0,
        type=float,
        default=None,
        help="实时打印串口日志，可选监听秒数（默认 30）",
    )
    parser.add_argument(
        "--bootsel-timeout", type=float, default=25.0, help="等待 RPI-RP2 磁盘的秒数"
    )
    parser.add_argument(
        "--reboot-timeout", type=float, default=40.0, help="等待设备重启回来的秒数"
    )
    parser.add_argument(
        "--allow-same-version", action="store_true", help="版本号相同也视为成功"
    )
    args = parser.parse_args(argv)

    if args.log is not None:
        return _stream_log(args, args.log)
    if args.info or args.wx:
        return _diagnose(args)
    return _flash(args)


if __name__ == "__main__":
    raise SystemExit(main())
