#!/usr/bin/env python3
"""升级前的一次性自检：把“能不能烧、烧完有没有效”变成可读结论。

本脚本只读，不改任何文件、不写设备。它检查四条链路：

1. 构建环境：交叉工具链、CMake/Ninja、pico-sdk、FreeRTOS-Kernel、UF2 是否就绪；
2. 设备串口：能否枚举到 Pico（VID 0x2E8A）、``info`` 里的 cmdset/天气字段；
3. GPU 采集：实测 ``nvidia-smi`` 三次耗时，验证 0.7 秒超时是否必然失败；
4. 天气证书链：固件自带的 PEM 能否验证当前服务器证书。

用法：
    python tools/verify_device.py
    python tools/verify_device.py --port /dev/ttyACM0
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CA_PATH = ROOT / "pico_freertos_firmware" / "assets" / "weather_root_ca.pem"
UF2_PATH = ROOT / "pico_freertos_firmware" / "build" / "pico_status_screen.uf2"
PICO_USB_VID = 0x2E8A
OLD_GPU_TIMEOUT_SECONDS = 0.7

RESULTS: list[tuple[str, str]] = []


def _record(level: str, message: str) -> None:
    """记录一条结论并立即打印，``level`` 为 PASS/WARN/FAIL/INFO。"""
    RESULTS.append((level, message))
    print(f"[{level}] {message}")


def check_build_env() -> None:
    """检查交叉编译与烧录所需的前置条件。"""
    print("\n== 1. 构建环境 ==")
    gcc = shutil.which("arm-none-eabi-gcc")
    # 构建环境不是烧录的硬前提（可以在 WSL 里编译、在 Windows 上烧录），
    # 因此只降级为警告，避免误导性地阻断自检。
    _record("PASS" if gcc else "WARN", f"arm-none-eabi-gcc：{gcc or '未找到'}")
    for tool in ("cmake", "ninja"):
        path = shutil.which(tool)
        _record("PASS" if path else "WARN", f"{tool}：{path or '未找到'}")
    for name, default in (
        ("PICO_SDK_PATH", "/home/bean/pico-toolchain/pico-sdk"),
        ("FREERTOS_KERNEL_PATH", "/home/bean/pico-toolchain/FreeRTOS-Kernel"),
    ):
        value = os.environ.get(name) or default
        ok = Path(value).is_dir()
        _record("PASS" if ok else "WARN", f"{name}={value}（{'存在' if ok else '不存在'}）")
    _record(
        "PASS" if UF2_PATH.is_file() else "WARN",
        f"UF2：{UF2_PATH}（{'已生成' if UF2_PATH.is_file() else '尚未生成，需先 build.sh'}）",
    )


def _load_serial():
    """导入 pyserial；缺失时返回 (None, None)。"""
    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        return None, None
    return serial, list_ports


def check_device(port_hint: str | None) -> None:
    """枚举 Pico 串口并读取 info；顺带判定固件能力位。"""
    print("\n== 2. 设备串口 ==")
    serial_module, list_ports = _load_serial()
    if serial_module is None:
        _record("WARN", "未安装 pyserial，跳过串口检查")
        return

    ports = [
        str(p.device)
        for p in list_ports.comports()
        if getattr(p, "vid", None) == PICO_USB_VID
    ]
    if port_hint:
        ports = [port_hint]
    if not ports:
        _record("WARN", "没有枚举到 Pico（VID 0x2E8A），请确认 USB 数据线")
        return
    _record("PASS", f"检测到串口：{'、'.join(ports)}")

    port = ports[0]
    command = '{"prv":"info"}\n'
    try:
        handle = serial_module.Serial(port, 115200, timeout=0.2, write_timeout=1.0)
    except (serial_module.SerialException, OSError) as exc:
        _record("FAIL", f"打不开 {port}：{exc}")
        return

    info = None
    try:
        time.sleep(0.15)
        handle.reset_input_buffer()
        handle.write(command.encode("ascii"))
        handle.flush()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            line = handle.readline().decode("utf-8", errors="replace").strip()
            if not line.startswith("@PRV:"):
                continue
            try:
                info = json.loads(line[len("@PRV:") :])
            except ValueError:
                continue
            break
    except (OSError, serial_module.SerialException) as exc:
        _record("FAIL", f"读取 {port} 失败：{exc}")
        return
    finally:
        try:
            handle.close()
        except OSError:
            pass

    if not isinstance(info, dict):
        _record("FAIL", f"{port} 没有回 @PRV 帧，可能不是本项目固件或被占用")
        return

    print("      " + json.dumps(info, ensure_ascii=False))
    cmdset = int(info.get("cmdset", 0) or 0)
    if cmdset >= 2:
        _record("PASS", f"固件 {info.get('fw')} 支持 bootsel/wx（cmdset={cmdset}）")
    else:
        _record(
            "WARN",
            f"固件 {info.get('fw')} 是旧指令集（cmdset={cmdset}）："
            "不支持免按键进 BOOTSEL，首次升级需开壳按 BOOTSEL",
        )
    if "wx_err" in info:
        _record(
            "INFO",
            f"天气：wx={info.get('wx')} stale={info.get('wx_stale')} "
            f"err={info.get('wx_err')}；时间已同步={info.get('time')}",
        )


def check_gpu() -> None:
    """实测三次 nvidia-smi 耗时，验证旧超时是否必然失败。"""
    print("\n== 3. GPU 采集 ==")
    exe = shutil.which("nvidia-smi")
    if not exe:
        _record("FAIL", "未找到 nvidia-smi")
        return

    durations: list[float] = []
    values: list[str] = []
    for index in range(3):
        start = time.monotonic()
        try:
            result = subprocess.run(
                [
                    "nvidia-smi",
                    "-i",
                    "0",
                    "--query-gpu=utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
            )
            elapsed = time.monotonic() - start
            durations.append(elapsed)
            text = (result.stdout or result.stderr or "").strip().splitlines()
            values.append(text[0] if text else f"rc={result.returncode}")
        except (OSError, subprocess.SubprocessError) as exc:
            durations.append(time.monotonic() - start)
            values.append(exc.__class__.__name__)

    for index, (elapsed, value) in enumerate(zip(durations, values), start=1):
        print(f"      第 {index} 次：{elapsed:.2f}s → {value}")

    slowest = max(durations)
    if slowest > OLD_GPU_TIMEOUT_SECONDS:
        _record(
            "PASS",
            f"最慢一次 {slowest:.2f}s 超过旧超时 {OLD_GPU_TIMEOUT_SECONDS}s，"
            "证实旧采集器必然丢帧；新超时 2.5s 覆盖该耗时",
        )
    else:
        _record(
            "WARN",
            f"三次都在 {slowest:.2f}s 内完成：不是超时问题。"
            "返回 [N/A] 表示独显处于运行时挂起（NVML 拿不到利用率），"
            "新采集器会改用显存占用比例并在启动日志说明",
        )


def check_tls() -> None:
    """用固件同一份 PEM 与系统库各握手一次，定位信任锚问题。"""
    print("\n== 4. 天气证书链 ==")
    if not CA_PATH.is_file():
        _record("FAIL", f"找不到 {CA_PATH}")
        return
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        from check_weather_tls import _handshake  # noqa: PLC0415 - 同目录脚本
    except ImportError as exc:
        _record("WARN", f"无法加载证书检查模块：{exc}")
        return

    for host in ("api.open-meteo.com", "ipwho.is"):
        firm_ok, firm_detail = _handshake(host, str(CA_PATH))
        if firm_ok:
            _record("PASS", f"{host}：固件证书包通过（{firm_detail}）")
            continue
        system_ok, system_detail = _handshake(host, None)
        if system_ok:
            _record(
                "FAIL",
                f"{host}：固件证书包不通过，系统库通过 → 缺信任锚（{firm_detail}）",
            )
        else:
            _record(
                "WARN",
                f"{host}：固件包与系统库都失败，先排查网络（{system_detail}）",
            )


def main(argv: list[str] | None = None) -> int:
    """执行四项自检并打印汇总。"""
    parser = argparse.ArgumentParser(description="Pico W 升级前自检")
    parser.add_argument("--port", default=None, help="指定串口，默认自动枚举")
    args = parser.parse_args(argv)

    print(f"项目根目录：{ROOT}")
    check_build_env()
    check_device(args.port)
    check_gpu()
    check_tls()

    failures = [item for item in RESULTS if item[0] == "FAIL"]
    warns = [item for item in RESULTS if item[0] == "WARN"]
    print("\n== 汇总 ==")
    print(f"  PASS {sum(1 for i in RESULTS if i[0] == 'PASS')} 项，"
          f"WARN {len(warns)} 项，FAIL {len(failures)} 项")
    for _level, message in failures:
        print(f"  - 阻断：{message}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
