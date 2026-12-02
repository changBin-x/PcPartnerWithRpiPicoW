"""Windows host metric collection for the Pico display broadcaster."""

from __future__ import annotations

import math
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

import psutil

GPU_FAILURE_THRESHOLD = 3
GPU_RETRY_COOLDOWN_SECONDS = 10.0
# nvidia-smi 在 Optimus 笔记本上要先唤醒运行时挂起的独显，实测首次查询常需
# 1~2 秒；原来 0.7 秒的超时会把“慢”误判成“没有 GPU”，三次失败后直接停查，
# 屏幕永远显示 --。2.5 秒既覆盖唤醒，又小于 Pico 判定主机离线的 3 秒。
GPU_QUERY_TIMEOUT_SECONDS = 2.5
# GPU 利用率变化本来就慢，没必要跟着 1Hz 采样逐包查；每 3 秒查一次，其余
# 采样复用缓存值，避免一次慢查询把整条 UDP 节奏拖出 3 秒空窗。
GPU_REFRESH_INTERVAL_SECONDS = 3.0
# 单次查询失败时继续沿用最近一次成功值的时长，防止偶发抖动让屏幕闪回 --。
GPU_VALUE_TTL_SECONDS = 20.0

DROP_REASON_BASELINE = "首次采样基线"
DROP_REASON_COUNTER_RESET = "网络计数器重置或采样间隔无效"
DROP_REASON_OUT_OF_RANGE = "指标超出有效范围"
DROP_REASON_INTERFACE_MISSING = "网卡未找到"


class InterfaceNotFoundError(ValueError):
    """The configured Ethernet interface is absent from psutil counters."""


def _create_no_window_kwargs() -> dict[str, int]:
    """Return ``subprocess`` keyword arguments that suppress a console window.

    Windows 上每次启动 ``nvidia-smi`` 都会分配一个新的控制台；当主机采集脚本
    由无窗口的启动器或计划任务拉起时，这次分配会表现为屏幕上闪一下黑框。
    ``CREATE_NO_WINDOW`` 让子进程不创建控制台窗口。其它平台没有这个标志，
    返回空字典，保持调用参数与改造前完全一致。

    Returns:
        非 Windows 平台返回 ``{}``；Windows 上返回
        ``{"creationflags": <CREATE_NO_WINDOW 值>}``。
    """
    if sys.platform.startswith("win"):
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def bytes_delta_to_mb_s(delta_bytes: int, elapsed_seconds: float) -> float | None:
    """Convert an Ethernet byte-counter delta to decimal MB/s.

    ``None`` indicates a counter reset or invalid elapsed time, so callers can
    skip the sample instead of publishing a misleading speed.
    """
    if isinstance(delta_bytes, bool) or not isinstance(delta_bytes, int) or delta_bytes < 0:
        return None
    if isinstance(elapsed_seconds, bool) or not isinstance(elapsed_seconds, (int, float)):
        return None
    try:
        elapsed = float(elapsed_seconds)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(elapsed) or elapsed <= 0:
        return None
    try:
        rate = delta_bytes / elapsed / 1_000_000
    except OverflowError:
        return None
    if not math.isfinite(rate):
        return None
    return round(rate, 1)


def validate_percent(value: Any) -> float | None:
    """Return a finite 0–100 percentage rounded to one decimal place."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not 0 <= number <= 100:
        return None
    return round(number, 1)


class MetricsCollector:
    """Collect one computer sample for a named Ethernet interface.

    The first call establishes CPU and network-counter baselines and returns
    ``None``. Later calls return values directly compatible with
    ``encode_packet``; ``None`` is returned when a rate is not trustworthy or
    required host percentages are invalid. GPU utilization alone may be
    unavailable, and repeated GPU failures are throttled.
    """

    def __init__(
        self,
        ethernet_interface: str,
        *,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(ethernet_interface, str) or not ethernet_interface.strip():
            raise ValueError("必须指定有线网卡名称")
        self._ethernet_interface = ethernet_interface
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._previous: tuple[float, int, int] | None = None
        self._cpu_baseline_ready = False
        self._last_drop_reason: str | None = None
        self._gpu_failures = 0
        self._gpu_retry_after = 0.0
        self._gpu_unavailable = False
        self._gpu_last_query = float("-inf")
        self._gpu_last_value: float | None = None
        self._gpu_last_success = float("-inf")
        self._gpu_status = "尚未查询"

    @property
    def last_drop_reason(self) -> str | None:
        """Return why the most recent sample was discarded, if it was."""
        return self._last_drop_reason

    @property
    def gpu_unavailable(self) -> bool:
        """Return whether GPU queries are throttled after repeated failures."""
        return self._gpu_unavailable

    @property
    def gpu_status(self) -> str:
        """Return a one-line description of the most recent GPU query outcome.

        供启动日志直接打印：用户不必猜测屏幕上的 ``--`` 是驱动缺失、超时，
        还是显卡正处于运行时挂起。"""
        return self._gpu_status

    def sample(self) -> dict[str, float | None] | None:
        """Collect CPU, GPU, RAM and Ethernet rates for the selected adapter."""
        now = self._monotonic()
        cpu_reading = psutil.cpu_percent(interval=None)
        ram = validate_percent(psutil.virtual_memory().percent)
        gpu = self._gpu_cached(now)

        counters = psutil.net_io_counters(pernic=True)
        interface_counters = counters.get(self._ethernet_interface)
        if interface_counters is None:
            self._last_drop_reason = DROP_REASON_INTERFACE_MISSING
            raise InterfaceNotFoundError(f"未找到有线网卡: {self._ethernet_interface}")

        previous = self._previous
        self._previous = (
            now,
            interface_counters.bytes_recv,
            interface_counters.bytes_sent,
        )
        if not self._cpu_baseline_ready or previous is None:
            self._cpu_baseline_ready = True
            self._last_drop_reason = DROP_REASON_BASELINE
            return None

        cpu = validate_percent(cpu_reading)
        previous_time, previous_rx, previous_tx = previous
        elapsed = now - previous_time
        rx = bytes_delta_to_mb_s(interface_counters.bytes_recv - previous_rx, elapsed)
        tx = bytes_delta_to_mb_s(interface_counters.bytes_sent - previous_tx, elapsed)
        if rx is None or tx is None:
            self._last_drop_reason = DROP_REASON_COUNTER_RESET
            return None
        if cpu is None or ram is None:
            self._last_drop_reason = DROP_REASON_OUT_OF_RANGE
            return None
        self._last_drop_reason = None
        return {"cpu": cpu, "gpu": gpu, "ram": ram, "rx": rx, "tx": tx}

    def _gpu_cached(self, now: float) -> float | None:
        """Return GPU usage, querying at most once per refresh interval.

        采样循环是 1Hz，而 ``nvidia-smi`` 唤醒挂起显卡可能要 1~2 秒。若每个
        采样都同步查询，一次慢查询就会让 UDP 广播中断超过 Pico 判定主机离线
        的 3 秒阈值，屏幕切回时钟页。这里把查询频率压到每 3 秒一次，其余
        采样复用最近一次成功值。
        """
        if now - self._gpu_last_query >= GPU_REFRESH_INTERVAL_SECONDS:
            self._gpu_last_query = now
            value = self._gpu_percent()
            if value is not None:
                self._gpu_last_value = value
                self._gpu_last_success = now
                return value
            # 本次失败：若上一次成功值还新鲜，继续沿用它。
        if self._gpu_last_value is None:
            return None
        if now - self._gpu_last_success > GPU_VALUE_TTL_SECONDS:
            return None
        return self._gpu_last_value

    def _gpu_percent(self) -> float | None:
        """Query only GPU 0 through nvidia-smi, throttling after repeated failures."""
        now = self._monotonic()
        if now < self._gpu_retry_after:
            return None
        if self._gpu_failures >= GPU_FAILURE_THRESHOLD:
            # Cooldown just elapsed: sit one failure below the threshold so a
            # single new failure re-enters cooldown instead of accumulating.
            self._gpu_failures = GPU_FAILURE_THRESHOLD - 1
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
                timeout=GPU_QUERY_TIMEOUT_SECONDS,
                check=True,
                **_create_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return self._record_gpu_failure(
                now,
                f"nvidia-smi {GPU_QUERY_TIMEOUT_SECONDS:g} 秒未返回"
                "（独显可能处于运行时挂起）",
            )
        except FileNotFoundError:
            return self._record_gpu_failure(now, "未找到 nvidia-smi 可执行文件")
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip().splitlines()
            hint = detail[0] if detail else f"退出码 {exc.returncode}"
            return self._record_gpu_failure(now, f"nvidia-smi 执行失败：{hint}")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return self._record_gpu_failure(
                now, f"nvidia-smi 无法执行：{exc.__class__.__name__}"
            )
        lines = result.stdout.splitlines()
        raw = lines[0].strip() if lines else ""
        value = validate_percent(raw)
        if value is None:
            # 实测（i5-5200U + NVIDIA 470 Optimus）nvidia-smi 会在 10ms 内返回
            # “[N/A]”：独显处于运行时挂起（runtime D3），NVML 拿不到利用率。
            # 这不是故障，而是“显卡此刻没被使用”，按 0% 上报比显示 -- 更准确；
            # 一旦有程序唤醒独显，查询会自动回到真实数值。
            if raw.strip("[]").upper() in ("N/A", "NOT SUPPORTED", "UNKNOWN"):
                self._gpu_failures = 0
                self._gpu_unavailable = False
                self._gpu_status = (
                    "独显处于运行时挂起（N/A），按 0% 上报；"
                    "被程序唤醒后恢复真实利用率"
                )
                return 0.0
            return self._record_gpu_failure(
                now, f"驱动未提供 GPU 利用率（返回 {raw or '空输出'}）"
            )
        self._gpu_failures = 0
        self._gpu_unavailable = False
        self._gpu_status = f"nvidia-smi {value:g}%"
        return value

    def _record_gpu_failure(self, now: float, reason: str) -> None:
        """Count a GPU query failure and start a cooldown after too many."""
        self._gpu_failures += 1
        self._gpu_status = reason
        if self._gpu_failures >= GPU_FAILURE_THRESHOLD:
            self._gpu_retry_after = now + GPU_RETRY_COOLDOWN_SECONDS
            self._gpu_unavailable = True
