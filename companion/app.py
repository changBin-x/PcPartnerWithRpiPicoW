"""桌面伴侣入口：常驻守护进程 + 按需打开的配置界面。

进程模型：

* **守护进程**（默认模式）持有指标采集线程、设备链路、天气服务与本地
  回环 IPC，并常驻系统托盘；关闭主窗口不中断监控。
* **Windows 界面进程**（``--ui``）由守护进程拉起，从环境变量
  ``PCPARTNER_IPC_PORT`` / ``PCPARTNER_IPC_TOKEN`` 取得 IPC 地址，用
  pywebview 承载前端页面，所有业务调用经 :class:`WebUiBridge` 转发到
  IPC，不在界面进程内直接访问设备。
* **Linux 浏览器界面**由守护进程内的回环 HTTP 服务承载，直接调用默认
  浏览器打开；不依赖 pywebview / WebKitGTK，也不产生界面子进程。

安全与稳健性要点：

* IPC 只绑定 ``127.0.0.1``，Token 由 :class:`companion.ipc.IpcServer`
  随机生成并写入 ``%APPDATA%\\PcPartner\\ipc.json``；
* 所有 64 位 Win32 调用显式声明 ``argtypes`` 与 ``restype``，避免句柄被
  截断成 32 位；
* 主题、刷新间隔、天气间隔与城市等外部输入在进入业务对象前一次性校验，
  非法值返回结构化错误而不是让请求线程抛 500；
* 设备离线、串口不可用与设置落盘失败都可恢复，不阻塞托盘退出。
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import webview
except ImportError:
    webview = None

from . import APP_NAME
from .browser_ui import WebUiServer
from .city_db import CityDatabase, CityEntry, load_city_database, resource_path
from .device_link import (
    DeviceLink,
    SoftapWifiHelper,
    default_uf2_path,
    find_pico_usb_ports,
    flash_pico_via_usb,
    read_usb_firmware_info,
)
from .ipc import IpcClient, IpcServer, ipc_state_path
from .metrics_runner import MetricsRunner
from .settings import (
    ALLOWED_REFRESH_SECONDS,
    ALLOWED_WX_MINUTES,
    AppSettings,
    CitySetting,
    default_settings_path,
    get_autostart,
    load_settings,
    save_settings,
    set_autostart,
)
from .tray import TrayController
from .weather import WeatherClient, WeatherService, WeatherSnapshot

# 单实例互斥量名称。使用 ``Local\`` 前缀只在当前登录会话内生效，符合
# “同一用户只运行一个守护进程”的产品语义。
SINGLE_INSTANCE_MUTEX = r"Local\PcPartnerDesk.SingleInstance"
# Win32 CreateMutexW 在互斥量已存在时设置的错误码。
_ERROR_ALREADY_EXISTS = 183
# ShowWindow 的恢复窗口命令。
_SW_RESTORE = 9


def _native_ui() -> bool:
    """Windows 使用 pywebview 独立进程，其余平台使用浏览器界面。"""
    return os.name == "nt"

# 合法主题编号集合：固件只保留 NOVA 01（编号 0）。
_THEME_IDS = frozenset((0,))
# 守护进程向外暴露的全部 IPC 路由及允许的 HTTP 方法。构造
# :class:`IpcServer` 时显式注入，不修改 ``companion.ipc`` 的模块级默认表。
_DAEMON_ROUTES: dict[str, frozenset[str]] = {
    "/api/state": frozenset(("GET",)),
    "/api/status": frozenset(("GET",)),
    "/api/cities": frozenset(("GET",)),
    "/api/pause": frozenset(("POST",)),
    "/api/theme": frozenset(("POST",)),
    "/api/settings": frozenset(("POST",)),
    "/api/weather/test": frozenset(("POST",)),
    "/api/device/probe": frozenset(("POST",)),
    "/api/provision/usb_scan": frozenset(("POST",)),
    "/api/provision/usb_set_wifi": frozenset(("POST",)),
    "/api/provision/softap_connect": frozenset(("POST",)),
    "/api/provision/softap_scan": frozenset(("POST",)),
    "/api/provision/softap_set_wifi": frozenset(("POST",)),
    "/api/provision/softap_restore": frozenset(("POST",)),
    "/api/diagnostics/run": frozenset(("POST",)),
    "/api/firmware/usb_info": frozenset(("POST",)),
    "/api/firmware/flash": frozenset(("POST",)),
    "/api/firmware/status": frozenset(("GET",)),
    "/api/window/show": frozenset(("POST",)),
    "/api/app/quit": frozenset(("POST",)),
}


def _kernel32() -> Any:
    """返回配置了 ``use_last_error`` 的 kernel32 句柄。

    Returns:
        ``ctypes.WinDLL`` 加载的 kernel32 模块。

    Raises:
        OSError: 当前平台不是 Windows。
    """
    if os.name != "nt":
        raise OSError("单实例互斥量仅支持 Windows")
    return ctypes.WinDLL("kernel32", use_last_error=True)


def acquire_single_instance(name: str = SINGLE_INSTANCE_MUTEX) -> Optional[int]:
    """尝试获取命名互斥量，确保同一会话只运行一个守护进程。

    64 位 Windows 上 ``HANDLE`` 是 64 位指针；若不声明 ``restype``，
    ctypes 默认按 ``int`` 返回，高位句柄会被截断成负数或错误值。本函数
    显式声明 ``CreateMutexW`` 的参数与返回值类型。

    Args:
        name: 互斥量名称，默认使用 :data:`SINGLE_INSTANCE_MUTEX`。

    Returns:
        成功创建互斥量时返回句柄（整数）；已有实例持有时返回 ``None``。

    Raises:
        OSError: 平台不支持或 ``CreateMutexW`` 失败。
    """
    kernel32 = _kernel32()
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        ctypes.wintypes.BOOL,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise OSError(error, f"CreateMutexW 失败：{name}")
    if error == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))
        return None
    return int(handle)


def release_single_instance(handle: Optional[int]) -> None:
    """关闭单实例互斥量句柄。

    Args:
        handle: :func:`acquire_single_instance` 返回的句柄；``None`` 时
            直接返回，便于在退出路径无条件调用。
    """
    if not handle:
        return
    try:
        kernel32 = _kernel32()
    except OSError:
        return
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
    kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))


def _bring_ui_to_foreground(pid: int) -> bool:
    """按进程 ID 查找可见顶层窗口并前置。

    64 位 Windows 的 ``HWND`` 与 ``LPARAM`` 都是指针宽度，必须声明为
    ``ctypes.wintypes.HWND`` / ``LPARAM``；``GetWindowThreadProcessId``
    返回 ``DWORD``，声明为 ``ctypes.wintypes.DWORD``，避免默认 ``int``
    在极端句柄下产生截断。

    Args:
        pid: 目标界面进程 ID。

    Returns:
        找到并成功调用前置 API 时返回 ``True``，否则返回 ``False``。
    """
    if os.name != "nt":
        return False
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
    enum_proc = callback_type(
        ctypes.wintypes.BOOL,
        ctypes.wintypes.HWND,
        ctypes.wintypes.LPARAM,
    )

    user32.EnumWindows.argtypes = [enum_proc, ctypes.wintypes.LPARAM]
    user32.EnumWindows.restype = ctypes.wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        ctypes.wintypes.HWND,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
    user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
    user32.IsWindowVisible.restype = ctypes.wintypes.BOOL
    user32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
    user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL

    found = False

    def _on_window(hwnd: int, _lparam: int) -> bool:
        """枚举回调：命中目标进程的可见窗口后恢复并前置。"""
        nonlocal found
        owner = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        found = True
        return False

    user32.EnumWindows(enum_proc(_on_window), None)
    return found


def _read_ipc_state(path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """读取并校验 ``ipc.json``，供第二实例唤醒已有界面。

    Args:
        path: 状态文件路径；``None`` 时使用 :func:`ipc_state_path`。

    Returns:
        包含合法 ``port`` 与 ``token`` 的字典；文件缺失、损坏或字段非法
        时返回 ``None``。
    """
    target = Path(path) if path is not None else ipc_state_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    port = raw.get("port")
    token = raw.get("token")
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    if not 1 <= port <= 65535:
        return None
    if not isinstance(token, str) or not token or not token.isascii():
        return None
    return raw


def _write_ipc_state(port: int, token: str) -> Path:
    """原子写入 ``ipc.json``，供界面进程与第二实例发现服务。

    与设置文件相同的“临时文件 + ``os.replace``”策略，避免崩溃留下半截
    JSON；文本统一 UTF-8、LF 换行。

    Args:
        port: IPC 实际监听端口。
        token: 本次实例的 Bearer Token。

    Returns:
        实际写入的状态文件路径。

    Raises:
        OSError: 无法创建目录、写入临时文件或替换目标文件。
    """
    target = ipc_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"port": port, "token": token, "pid": os.getpid()}
    text = json.dumps(payload, ensure_ascii=False) + "\n"

    fd, temp_name = tempfile.mkstemp(
        prefix=f"{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return target


def _remove_ipc_state() -> None:
    """删除 ``ipc.json``；文件不存在或无权限时静默忽略。"""
    try:
        ipc_state_path().unlink()
    except OSError:
        return


def _wake_existing_ui() -> bool:
    """通知已有守护进程打开或前置主窗口。

    只有服务端明确返回 ``{"ok": true}`` 才视为唤醒成功：HTTP 401/404/500
    等错误响应同样以 JSON 返回但 ``ok`` 为假，不能当作成功。

    Returns:
        成功发出 ``/api/window/show`` 请求且服务端确认执行时返回 ``True``；
        状态文件不存在、IPC 暂不可用或服务端返回非成功载荷时返回 ``False``。
    """
    state = _read_ipc_state()
    if state is None:
        return False
    try:
        client = IpcClient(state["port"], state["token"])
    except (TypeError, ValueError):
        return False
    for _attempt in range(3):
        try:
            result = client.post("/api/window/show", {})
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        return isinstance(result, dict) and bool(result.get("ok"))
    return False


def _device_payload(status: Any) -> dict[str, Any]:
    """把设备状态对象转换为可 JSON 序列化的字典。"""
    return {
        "online": bool(getattr(status, "online", False)),
        "theme_id": int(getattr(status, "theme_id", 0)),
        "fw": str(getattr(status, "fw", "")),
        "rssi": int(getattr(status, "rssi", 0)),
        "mode": int(getattr(status, "mode", 2)),
        "ip": str(getattr(status, "ip", "")),
    }


def _weather_payload(snapshot: Optional[WeatherSnapshot]) -> Optional[dict[str, Any]]:
    """把天气快照转换为可 JSON 序列化的字典；``None`` 原样返回。"""
    if snapshot is None:
        return None
    return {
        "city": snapshot.city,
        "weather": snapshot.weather,
        "temperature": snapshot.temperature,
        "wmo_code": snapshot.wmo_code,
        "compat_code": snapshot.compat_code,
        "ts": snapshot.ts,
    }


def _map_prv_response(response: object) -> dict[str, Any]:
    """把设备 ``@PRV`` 应答映射为统一的业务结果。

    设备用 ``prv=err`` 表示业务失败（例如配对码错误），这不是 HTTP 层
    异常；映射后界面可以按 ``error`` 展示可读原因，同时保留原始 ``data``
    供诊断使用。

    Args:
        response: ``usb_command`` / ``softap_command`` 的返回值。

    Returns:
        成功时为 ``{"ok": True, "data": ...}``；业务失败时为
        ``{"ok": False, "error": <原因>, "data": <原始应答>}``。
    """
    if not isinstance(response, dict):
        return {"ok": False, "error": "bad_response", "data": response}
    if response.get("prv") == "err":
        reason = response.get("err") or response.get("message") or "device_error"
        return {"ok": False, "error": str(reason), "data": response}
    return {"ok": True, "data": response}


class CompanionDaemon:
    """常驻后台服务：采集、设备、天气、IPC 与托盘的生命周期宿主。

    实例负责组装各子系统并暴露统一的 HTTP 路由；测试可注入采集器、设备
    链路与天气服务替身，避免真实网络、串口或注册表访问。
    """

    def __init__(
        self,
        *,
        settings_path: Optional[Path] = None,
        city_db: Optional[CityDatabase] = None,
        device: Any = None,
        metrics: Any = None,
        weather_service: Any = None,
        weather_client: Optional[WeatherClient] = None,
        softap: Optional[SoftapWifiHelper] = None,
        autostart_setter: Optional[Callable[[bool], None]] = None,
        get_autostart_fn: Optional[Callable[[], bool]] = None,
        ipc_server_factory: Optional[Callable[[Any], IpcServer]] = None,
        firmware_info_fn: Optional[Callable[..., dict[str, Any]]] = None,
        firmware_flash_fn: Optional[Callable[..., dict[str, Any]]] = None,
        firmware_default_fn: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        """加载设置并组装各子系统，但不启动线程或绑定端口。

        Args:
            settings_path: 设置文件路径；``None`` 时使用默认 APPDATA 路径。
            city_db: 已加载的城市库；``None`` 时读取随包 JSON。
            device: 设备链路；``None`` 时创建真实 :class:`DeviceLink`。
            metrics: 指标运行器；``None`` 时创建真实 :class:`MetricsRunner`。
            weather_service: 天气服务；``None`` 时创建真实服务。
            weather_client: 创建真实天气服务时使用的客户端。
            softap: SoftAP 编排器；``None`` 时创建真实 helper。
            autostart_setter: 自启动写入函数；``None`` 时使用注册表实现。
            ipc_server_factory: IPC 服务工厂，默认 :class:`IpcServer`。
            firmware_info_fn: USB 固件信息读取函数；``None`` 时使用真实实现。
            firmware_flash_fn: 免按键刷机函数；``None`` 时使用真实实现。
            firmware_default_fn: 默认 UF2 探测函数；``None`` 时检查构建产物。
        """
        self._lock = threading.RLock()
        # 设置读改写专用锁：校验、合并、落盘与读取目标快照在同一临界区完成。
        self._settings_lock = threading.RLock()
        # 主题下发串行化：锁内先确认目标主题仍是最新持久值，避免并发切换
        # 时旧主题晚到覆盖新主题。
        self._theme_send_lock = threading.Lock()
        # 界面子进程拉起锁：与 _lock 分离，覆盖“检查 + Popen + 记录”全过程，
        # 且不会在持有它期间执行设备 I/O。
        self._ui_spawn_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._settings_path = (
            Path(settings_path) if settings_path is not None else default_settings_path()
        )
        self._settings = load_settings(self._settings_path)
        self._city_db = city_db if city_db is not None else load_city_database()
        self._device = device if device is not None else DeviceLink()
        self._metrics = (
            metrics
            if metrics is not None
            else MetricsRunner(
                refresh_s=self._settings.refresh_s,
                nic=self._settings.nic,
            )
        )
        self._wx_svc = (
            weather_service
            if weather_service is not None
            else WeatherService(weather_client or WeatherClient())
        )
        self._softap = softap if softap is not None else SoftapWifiHelper()
        self._set_autostart = autostart_setter or set_autostart
        self._get_autostart = get_autostart_fn or get_autostart
        self._firmware_info = firmware_info_fn or read_usb_firmware_info
        self._firmware_flash = firmware_flash_fn or flash_pico_via_usb
        self._firmware_default = firmware_default_fn or default_uf2_path
        # 刷机任务状态锁：后台 worker 与 IPC 请求线程共享同一份快照；
        # 启动线程也在锁内完成，保证“检查 running + 置位”对并发请求原子。
        self._firmware_lock = threading.RLock()
        self._firmware_state: dict[str, Any] = self._fresh_firmware_state()
        self._firmware_state["default_uf2"] = self._detect_default_uf2() or ""

        self._started = False
        self._stopped = False
        self._tray: Optional[TrayController] = None
        self._ui_process: Optional[Any] = None
        self._web_ui: Optional[WebUiServer] = None

        self._city_entry = self._resolve_city_entry(self._settings.city)
        self._configure_weather()

        factory = ipc_server_factory or IpcServer
        self._ipc = factory(self._handle_request, routes=_DAEMON_ROUTES)
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "/api/state": self._api_state,
            "/api/status": self._api_state,
            "/api/cities": self._api_cities,
            "/api/pause": self._api_pause,
            "/api/theme": self._api_theme,
            "/api/settings": self._api_settings,
            "/api/weather/test": self._api_weather_test,
            "/api/device/probe": self._api_device_probe,
            "/api/provision/usb_scan": self._api_usb_scan,
            "/api/provision/usb_set_wifi": self._api_usb_set_wifi,
            "/api/provision/softap_connect": self._api_softap_connect,
            "/api/provision/softap_scan": self._api_softap_scan,
            "/api/provision/softap_set_wifi": self._api_softap_set_wifi,
            "/api/provision/softap_restore": self._api_softap_restore,
            "/api/diagnostics/run": self._api_diagnostics,
            "/api/firmware/usb_info": self._api_firmware_usb_info,
            "/api/firmware/flash": self._api_firmware_flash,
            "/api/firmware/status": self._api_firmware_status,
            "/api/window/show": self._api_window_show,
            "/api/app/quit": self._api_app_quit,
        }

    @property
    def settings(self) -> AppSettings:
        """返回当前不可变设置快照。"""
        with self._lock:
            return self._settings

    @property
    def port(self) -> int:
        """返回 IPC 实际监听端口。

        Raises:
            RuntimeError: 守护进程尚未启动。
        """
        return self._ipc.port

    @property
    def token(self) -> str:
        """返回本次实例的 IPC Bearer Token。"""
        return self._ipc.token

    def attach_tray(self, tray: TrayController) -> None:
        """绑定托盘控制器，便于状态变化时刷新菜单与图标。"""
        self._tray = tray

    def start(self) -> None:
        """启动设备监听、采集、天气与 IPC 服务。

        重复调用是空操作；IPC 启动后立即把端口与 Token 写入 ``ipc.json``。
        """
        if self._started:
            return
        self._device.start_listener()
        self._metrics.start()
        self._metrics.set_paused(self._settings.pause)
        try:
            self._wx_svc.start()
        except RuntimeError:
            # 天气服务一旦 stop 过就不能重启；此处只发生在异常重启路径，
            # 保留其余监控能力比整进程失败更有价值。
            pass
        port = self._ipc.start()
        try:
            _write_ipc_state(port, self._ipc.token)
        except OSError:
            # 状态文件写失败不影响当前进程内 IPC；被拉起的界面仍通过环境
            # 变量拿到端口与 Token。
            pass
        self._started = True

    def stop(self) -> None:
        """停止全部子系统、回收界面子进程并删除 IPC 状态文件；重复调用安全。"""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()
        try:
            self._terminate_ui_process()
            self._ipc.stop()
            self._wx_svc.stop()
            self._metrics.stop()
            self._device.close()
        finally:
            web_ui = self._web_ui
            self._web_ui = None
            if web_ui is not None:
                web_ui.stop()
            _remove_ipc_state()

    def _terminate_ui_process(self) -> None:
        """结束并回收界面子进程，避免关闭守护进程后留下孤儿窗口。

        先在锁内取出并清空 ``_ui_process``，随后在不持锁的情况下执行
        ``terminate`` + 限时 ``wait``；超时则升级为 ``kill``。阻塞等待期间
        不持有任何锁，避免托盘或 IPC 线程被界面进程拖住。
        """
        with self._lock:
            process = self._ui_process
            self._ui_process = None
        if process is not None:
            self._terminate_process(process)

    def request_stop(self) -> None:
        """请求守护进程退出，供托盘「退出」与 ``/api/app/quit`` 调用。"""
        self._stop_event.set()

    def sync_autostart(self) -> None:
        """同步开机自启动状态：首启以安装器写入的注册表为准，之后按设置同步。"""
        with self._settings_lock:
            is_fresh = not self._settings_path.is_file()
            if is_fresh:
                try:
                    reg_enabled = bool(self._get_autostart())
                except OSError:
                    return
                with self._lock:
                    self._settings = replace(self._settings, autostart=reg_enabled)
                return
            enabled = self._settings.autostart
        try:
            self._set_autostart(enabled)
        except (OSError, ValueError):
            return

    def spawn_or_focus_ui(self) -> bool:
        """打开配置界面：Windows 拉起 pywebview 进程，Linux 打开浏览器。

        整个“检查 + 打开 + 记录”过程由 ``_ui_spawn_lock`` 串行化。Linux 下
        浏览器界面由守护进程内的回环 HTTP 服务承载，因此不需要 pywebview
        或 WebKitGTK，也不产生界面子进程。

        Returns:
            ``True`` 表示界面已打开或已在运行；``False`` 仅表示 Windows
            界面子进程启动失败。
        """
        with self._ui_spawn_lock:
            if not _native_ui():
                if self._web_ui is None:
                    self._web_ui = WebUiServer(
                        resource_path("companion/webui"),
                        self._ipc.port,
                        self._ipc.token,
                    )
                    self._web_ui.start()
                self._web_ui.open()
                return True

            with self._lock:
                process = self._ui_process
            if process is not None and process.poll() is None:
                _bring_ui_to_foreground(process.pid)
                # 前置过程中进程可能被用户关闭；确认仍存活才复用。
                if process.poll() is None:
                    return True

            env = dict(os.environ)
            env["PCPARTNER_IPC_PORT"] = str(self._ipc.port)
            env["PCPARTNER_IPC_TOKEN"] = self._ipc.token
            if getattr(sys, "frozen", False):
                command = [sys.executable, "--ui"]
            else:
                command = [sys.executable, "-m", "companion.app", "--ui"]
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                if _native_ui()
                else 0
            )
            try:
                process = subprocess.Popen(
                    command,
                    env=env,
                    cwd=str(Path(__file__).resolve().parent.parent),
                    creationflags=creationflags,
                )
            except OSError:
                return False
            with self._lock:
                stopped = self._stopped
                if not stopped:
                    self._ui_process = process
            if stopped:
                # 拉起期间守护进程已开始退出：立即回收，避免留下孤儿进程。
                self._terminate_process(process)
                return False
            return True

    def _terminate_process(self, process: Any) -> None:
        """结束指定进程对象（terminate → 限时 wait → kill），忽略已退出。

        Args:
            process: 具有 ``poll`` / ``terminate`` / ``kill`` / ``wait`` 的
                进程对象，通常为 :class:`subprocess.Popen`。
        """
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            return
        try:
            process.wait(timeout=2.0)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            process.kill()
        except OSError:
            return
        try:
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def watch_loop(self) -> None:
        """首次探测设备，之后每 2 秒刷新托盘状态并重新下发持久主题。"""
        try:
            self._device.probe(timeout_s=2.0)
        except (OSError, RuntimeError, ValueError):
            pass

        online = False
        while not self._stop_event.wait(2.0):
            was_online = online
            try:
                online = bool(self._device.status().online)
            except (OSError, RuntimeError):
                online = False
            tray = self._tray
            if tray is not None and online != was_online:
                tray.set_online(online)
            if online and not was_online:
                # 恢复在线后重新下发持久化的主题，兑现“离线也能切换主题”。
                self._send_theme_best_effort(self.settings.theme)
            with self._lock:
                process = self._ui_process
                if process is not None and process.poll() is not None:
                    self._ui_process = None

    def toggle_pause(self) -> None:
        """托盘动作：在暂停与恢复监控之间切换。"""
        result = self._api_pause({"paused": not self.settings.pause})
        if not result.get("ok"):
            return
        self._refresh_tray()

    def toggle_autostart(self) -> None:
        """托盘动作：在开启与关闭开机自启动之间切换。"""
        result = self._api_settings({"autostart": not self.settings.autostart})
        if not result.get("ok"):
            return
        self._refresh_tray()

    def _refresh_tray(self) -> None:
        """请求托盘刷新菜单文案与勾选状态。"""
        tray = self._tray
        if tray is not None:
            tray.refresh_menu()

    def _resolve_city_entry(self, city: CitySetting) -> CityEntry:
        """把设置中的城市转换为城市库条目；查不到时保留设置中的坐标。"""
        try:
            return self._city_db.find_city(city.p, city.c)
        except KeyError:
            return CityEntry(
                p=city.p,
                p_short=city.p,
                c=city.c,
                full=city.c,
                lat=city.lat,
                lon=city.lon,
            )

    def _configure_weather(self) -> None:
        """把当前城市与刷新间隔交给天气服务，并注册推送回调。"""
        try:
            self._wx_svc.configure(
                entry=self._city_entry,
                wx_min=self._settings.wx_min,
                on_weather=self._on_weather,
            )
        except (OSError, RuntimeError, ValueError):
            return

    def _on_weather(self, snapshot: WeatherSnapshot) -> None:
        """天气刷新成功时尝试推送到设备；设备离线不影响天气线程。"""
        try:
            self._device.send_weather(snapshot)
        except (OSError, RuntimeError, ValueError):
            return

    def _persist(self, new_settings: AppSettings) -> bool:
        """原子保存设置并更新内存快照。

        调用方必须已经持有 ``_settings_lock``（可重入锁），以保证“读取
        当前设置 -> 合并补丁 -> 落盘 -> 更新快照”对并发请求是原子的。

        Args:
            new_settings: 已通过校验的新设置。

        Returns:
            保存成功返回 ``True``；落盘失败返回 ``False`` 且内存设置不变。
        """
        with self._settings_lock:
            try:
                save_settings(new_settings, self._settings_path)
            except OSError:
                return False
            with self._lock:
                self._settings = new_settings
            return True

    def _send_theme_best_effort(self, theme: int) -> None:
        """尽力把主题下发给设备；设备离线或串口不可用时静默忽略。

        下发在 ``_theme_send_lock`` 内串行执行，并在发送前确认该主题仍是
        最新持久值：若并发请求已经切到更新的主题，旧主题直接跳过，避免
        迟到的旧值覆盖新值。

        Args:
            theme: 期望下发的主题编号。
        """
        with self._theme_send_lock:
            with self._lock:
                current = self._settings.theme
            if current != theme:
                return
            try:
                self._device.send_theme(theme)
            except (OSError, RuntimeError, ValueError):
                # 设备离线不是用户输入错误：主题已保存，恢复在线后仍可下发。
                return

    def _handle_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """按路径分发 IPC 请求；未知路径返回结构化错误。"""
        handler = self._handlers.get(request.get("path"))
        if handler is None:
            return {"ok": False, "err": "not_found"}
        body = request.get("body")
        return handler(body if isinstance(body, dict) else {})

    def _api_state(self, _body: dict[str, Any]) -> dict[str, Any]:
        """返回设置、设备、指标与天气的完整状态快照。

        设备、采集与天气子系统在短暂故障时会抛 ``OSError`` /
        ``RuntimeError``；状态接口按“服务可用但部分数据缺失”降级返回，
        不让瞬时错误冒泡成 500。
        """
        with self._lock:
            settings = self._settings
        try:
            device = self._device.status()
        except (OSError, RuntimeError):
            device = None
        try:
            metrics = self._metrics.status()
        except (OSError, RuntimeError, ValueError):
            metrics = {}
        try:
            weather = _weather_payload(self._wx_svc.latest)
            weather_error = self._wx_svc.last_error
        except (OSError, RuntimeError):
            weather = None
            weather_error = "weather_unavailable"
        return {
            "ok": True,
            "settings": asdict(settings),
            "device": _device_payload(device),
            "metrics": metrics,
            "weather": weather,
            "weather_error": weather_error,
        }

    def _api_cities(self, _body: dict[str, Any]) -> dict[str, Any]:
        """返回离线省-市两级列表，供界面级联选择。"""
        provinces = []
        for province in self._city_db.list_provinces():
            provinces.append(
                {
                    "p": province,
                    "p_short": self._city_db.province_short_name(province),
                    "cities": self._city_db.list_cities(province),
                }
            )
        return {"ok": True, "provinces": provinces}

    def _api_pause(self, body: dict[str, Any]) -> dict[str, Any]:
        """暂停或恢复指标推送，并持久化开关状态。"""
        paused = body.get("paused")
        if not isinstance(paused, bool):
            return {"ok": False, "err": "bad_type"}

        with self._settings_lock:
            new_settings = replace(self._settings, pause=paused)
            if not self._persist(new_settings):
                return {"ok": False, "err": "save_failed"}
            current = self._settings
        try:
            self._metrics.set_paused(current.pause)
        except (OSError, ValueError):
            pass
        self._refresh_tray()
        return {"ok": True, "paused": current.pause}

    def _api_theme(self, body: dict[str, Any]) -> dict[str, Any]:
        """切换设备主题；设备临时离线时仍保存主题供下次同步。"""
        theme = body.get("theme")
        if isinstance(theme, bool) or not isinstance(theme, int):
            return {"ok": False, "err": "bad_theme"}
        if theme not in _THEME_IDS:
            return {"ok": False, "err": "bad_theme"}

        with self._settings_lock:
            new_settings = replace(self._settings, theme=theme)
            if not self._persist(new_settings):
                return {"ok": False, "err": "save_failed"}
        self._send_theme_best_effort(theme)
        return {"ok": True, "theme": theme}

    def _api_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """校验并保存设置补丁，返回最新完整设置。

        校验、合并、落盘以及读取目标快照全部在 ``_settings_lock`` 内完成，
        并发补丁不会互相覆盖；主题下发、采集参数更新、天气重配置、注册表
        写入与托盘刷新等可能阻塞的副作用统一放到锁外，并基于锁内读取的
        最新快照执行，避免用旧值回写。
        """
        theme_requested = False
        changed_city = False
        changed_wx = False

        with self._settings_lock:
            new_settings = self._settings

            if "theme" in body:
                theme = body["theme"]
                if (
                    isinstance(theme, bool)
                    or not isinstance(theme, int)
                    or theme not in _THEME_IDS
                ):
                    return {"ok": False, "err": "bad_theme"}
                new_settings = replace(new_settings, theme=theme)
                theme_requested = True

            if "autostart" in body:
                autostart = body["autostart"]
                if not isinstance(autostart, bool):
                    return {"ok": False, "err": "bad_type"}
                new_settings = replace(new_settings, autostart=autostart)

            if "pause" in body:
                pause = body["pause"]
                if not isinstance(pause, bool):
                    return {"ok": False, "err": "bad_type"}
                new_settings = replace(new_settings, pause=pause)

            if "setup_done" in body:
                setup_done = body["setup_done"]
                if not isinstance(setup_done, bool):
                    return {"ok": False, "err": "bad_setup_done"}
                new_settings = replace(new_settings, setup_done=setup_done)

            if "nic" in body:
                nic = body["nic"]
                if not isinstance(nic, str) or not nic.strip():
                    return {"ok": False, "err": "bad_type"}
                new_settings = replace(new_settings, nic=nic.strip())

            if "refresh_s" in body:
                refresh = body["refresh_s"]
                if isinstance(refresh, bool) or not isinstance(
                    refresh, (int, float)
                ):
                    return {"ok": False, "err": "bad_type"}
                if refresh not in ALLOWED_REFRESH_SECONDS:
                    return {"ok": False, "err": "bad_refresh"}
                new_settings = replace(new_settings, refresh_s=float(refresh))

            if "wx_min" in body:
                wx_min = body["wx_min"]
                if isinstance(wx_min, bool) or not isinstance(wx_min, int):
                    return {"ok": False, "err": "bad_type"}
                if wx_min not in ALLOWED_WX_MINUTES:
                    return {"ok": False, "err": "bad_wx_min"}
                new_settings = replace(new_settings, wx_min=wx_min)
                changed_wx = True

            if "city" in body:
                raw_city = body["city"]
                if not isinstance(raw_city, dict):
                    return {"ok": False, "err": "bad_type"}
                province = raw_city.get("p")
                city_name = raw_city.get("c")
                if (
                    not isinstance(province, str)
                    or not province.strip()
                    or not isinstance(city_name, str)
                    or not city_name.strip()
                ):
                    return {"ok": False, "err": "bad_type"}
                try:
                    city_entry = self._city_db.find_city(
                        province.strip(), city_name.strip()
                    )
                except KeyError:
                    return {"ok": False, "err": "bad_city"}
                new_settings = replace(
                    new_settings,
                    city=CitySetting(
                        p=city_entry.p,
                        c=city_entry.c,
                        lat=city_entry.lat,
                        lon=city_entry.lon,
                    ),
                )
                changed_city = True

            if not self._persist(new_settings):
                return {"ok": False, "err": "save_failed"}
            # 并发补丁可能已覆盖本次写入；后续副作用一律基于最新快照。
            current = self._settings
            if changed_city or changed_wx:
                self._city_entry = self._resolve_city_entry(current.city)

        if theme_requested:
            self._send_theme_best_effort(current.theme)
        if "pause" in body:
            try:
                self._metrics.set_paused(current.pause)
            except (OSError, ValueError):
                pass
        if "refresh_s" in body:
            try:
                self._metrics.set_refresh_s(current.refresh_s)
            except (OSError, ValueError):
                pass
        if "nic" in body:
            try:
                self._metrics.set_nic(current.nic)
            except (OSError, ValueError):
                pass
        if changed_city or changed_wx:
            self._configure_weather()
        if "autostart" in body:
            self.sync_autostart()
        if "pause" in body:
            self._refresh_tray()

        return {"ok": True, "settings": asdict(current)}

    def _api_weather_test(self, _body: dict[str, Any]) -> dict[str, Any]:
        """立即触发一次天气刷新，并返回当前快照与最近错误。"""
        try:
            self._wx_svc.trigger_now()
        except (OSError, RuntimeError):
            return {
                "ok": False,
                "err": "weather_unavailable",
                "weather": _weather_payload(self._wx_svc.latest),
                "error": self._wx_svc.last_error,
            }
        return {
            "ok": True,
            "weather": _weather_payload(self._wx_svc.latest),
            "error": self._wx_svc.last_error,
        }

    def _api_device_probe(self, _body: dict[str, Any]) -> dict[str, Any]:
        """主动探测设备在线状态；探测或状态读取失败按离线降级返回。"""
        try:
            online = bool(self._device.probe())
        except (OSError, RuntimeError, ValueError):
            online = False
        try:
            status = self._device.status()
        except (OSError, RuntimeError):
            status = None
        return {
            "ok": True,
            "online": online,
            "device": _device_payload(status),
        }

    def _api_usb_scan(self, _body: dict[str, Any]) -> dict[str, Any]:
        """枚举 Raspberry Pi USB CDC 串口。"""
        try:
            ports = find_pico_usb_ports()
        except (OSError, RuntimeError):
            ports = []
        return {"ok": True, "ports": ports}

    def _api_usb_set_wifi(self, body: dict[str, Any]) -> dict[str, Any]:
        """通过 USB CDC 向设备下发 Wi-Fi 凭据。"""
        port = body.get("port")
        ssid = body.get("ssid")
        psk = body.get("psk")
        if not isinstance(port, str) or not port.strip():
            return {"ok": False, "err": "bad_type"}
        if not isinstance(ssid, str) or not ssid:
            return {"ok": False, "err": "bad_type"}
        if not isinstance(psk, str):
            return {"ok": False, "err": "bad_type"}
        try:
            response = self._device.usb_command(
                port.strip(),
                {"prv": "set_wifi", "ssid": ssid, "psk": psk},
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "data": None}
        return _map_prv_response(response)

    def _api_softap_connect(self, body: dict[str, Any]) -> dict[str, Any]:
        """把本机 Wi-Fi 切换到设备热点。"""
        ap_ssid = body.get("ap_ssid")
        if not isinstance(ap_ssid, str) or not ap_ssid:
            return {"ok": False, "err": "bad_type"}
        try:
            result = self._softap.connect_softap(ap_ssid)
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "data": None}
        return {"ok": bool(result.get("ok")), "data": result}

    def _api_softap_scan(self, _body: dict[str, Any]) -> dict[str, Any]:
        """在 SoftAP 模式下请求设备扫描附近 Wi-Fi。"""
        try:
            response = self._device.softap_command({"prv": "scan"})
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "data": None}
        return _map_prv_response(response)

    def _api_softap_set_wifi(self, body: dict[str, Any]) -> dict[str, Any]:
        """在 SoftAP 模式下提交 Wi-Fi 凭据与配对码。"""
        ssid = body.get("ssid")
        psk = body.get("psk")
        otp = body.get("otp")
        if not isinstance(ssid, str) or not ssid:
            return {"ok": False, "err": "bad_type"}
        if not isinstance(psk, str):
            return {"ok": False, "err": "bad_type"}
        if isinstance(otp, bool) or not isinstance(otp, (str, int)):
            return {"ok": False, "err": "bad_type"}
        try:
            response = self._device.softap_command(
                {
                    "prv": "set_wifi",
                    "ssid": ssid,
                    "psk": psk,
                    "otp": str(otp),
                }
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc), "data": None}
        return _map_prv_response(response)

    def _api_softap_restore(self, body: dict[str, Any]) -> dict[str, Any]:
        """退出设备热点并尽量回连原网络。"""
        ap_ssid = body.get("ap_ssid")
        previous_ssid = body.get("previous_ssid", "")
        if not isinstance(ap_ssid, str) or not ap_ssid:
            return {"ok": False, "err": "bad_type"}
        if not isinstance(previous_ssid, str):
            return {"ok": False, "err": "bad_type"}
        try:
            self._softap.cleanup_and_restore(ap_ssid, previous_ssid)
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def _api_diagnostics(self, _body: dict[str, Any]) -> dict[str, Any]:
        """汇总设备、网络与天气的只读检查结果。"""
        try:
            device = _device_payload(self._device.status())
        except (OSError, RuntimeError):
            device = _device_payload(None)
        metrics = self._metrics.status()
        weather_error = self._wx_svc.last_error
        checks = [
            {
                "name": "设备在线",
                "ok": bool(device["online"]),
                "detail": device["ip"] or "未收到设备心跳",
            },
            {
                "name": "网络可达",
                "ok": bool(metrics.get("local_ip")),
                "detail": metrics.get("active_nic") or "未找到可用网卡",
            },
            {
                "name": "天气源连通",
                "ok": weather_error is None,
                "detail": weather_error or "最近一次抓取成功",
            },
        ]
        return {
            "ok": all(item["ok"] for item in checks),
            "checks": checks,
        }

    @staticmethod
    def _fresh_firmware_state() -> dict[str, Any]:
        """返回一份初始刷机状态快照。

        Returns:
            未运行、进度 0 的状态字典；各字段均可直接 JSON 序列化。
        """
        return {
            "running": False,
            "phase": "idle",
            "progress": 0,
            "message": "",
            "error": None,
            "old_info": None,
            "new_info": None,
            "default_uf2": "",
        }

    def _detect_default_uf2(self) -> Optional[str]:
        """探测默认 UF2 路径；探测失败按“没有构建产物”处理。

        Returns:
            默认固件路径；不存在或探测实现抛错时返回 ``None``。
        """
        try:
            return self._firmware_default()
        except (OSError, ValueError):
            return None

    def _api_firmware_usb_info(self, body: dict[str, Any]) -> dict[str, Any]:
        """读取 USB 设备的固件信息，并顺带刷新默认 UF2 路径。

        Args:
            body: 可选的 ``{"port": "COM7"}``；缺省时自动枚举串口。

        Returns:
            ``ok=True`` 时含 ``info`` 与 ``default_uf2``；失败时含可展示的
            ``error``。
        """
        port = body.get("port", "")
        if not isinstance(port, str):
            return {"ok": False, "err": "bad_type"}
        default = self._detect_default_uf2() or ""
        with self._firmware_lock:
            self._firmware_state["default_uf2"] = default
        try:
            info = self._firmware_info(port.strip() or None)
        except (OSError, RuntimeError, ValueError) as exc:
            return {
                "ok": False,
                "error": str(exc) or type(exc).__name__,
                "default_uf2": default,
            }
        if not isinstance(info, dict) or not info.get("ok"):
            message = info.get("error") if isinstance(info, dict) else None
            return {
                "ok": False,
                "error": str(message or "读取 USB 固件信息失败"),
                "default_uf2": default,
                "info": info if isinstance(info, dict) else None,
            }
        return {"ok": True, "info": info, "default_uf2": default}

    def _api_firmware_flash(self, body: dict[str, Any]) -> dict[str, Any]:
        """启动后台刷机任务；立即返回，进度由 ``/api/firmware/status`` 轮询。

        刷机耗时 5~40 秒，远超 IPC 的 10 秒上限，因此这里只做参数校验、
        并发保护与线程启动，绝不在请求线程内等待设备。

        Args:
            body: ``{"uf2_path": "...", "port": "COM7"}``；路径为空时
                自动使用本地构建产物。

        Returns:
            启动成功时返回当前状态快照；报告缺失时返回 ``uf2_missing``，
            已有任务时返回 ``busy``。
        """
        raw_path = body.get("uf2_path", "")
        port = body.get("port", "")
        if not isinstance(port, str):
            return {"ok": False, "err": "bad_type", "error": "串口名称必须是字符串"}
        if not isinstance(raw_path, str):
            return {
                "ok": False,
                "err": "bad_type",
                "error": "UF2 文件路径必须是字符串",
            }
        uf2 = raw_path.strip()
        if not uf2:
            uf2 = self._detect_default_uf2() or ""
        if not uf2:
            return {
                "ok": False,
                "err": "uf2_missing",
                "error": "未找到 .uf2 固件，请先构建固件或手动选择文件",
            }

        with self._firmware_lock:
            if self._firmware_state["running"]:
                return {
                    "ok": False,
                    "err": "busy",
                    "error": "已有刷机任务正在进行，请等待完成",
                }
            self._firmware_state = self._fresh_firmware_state()
            self._firmware_state["default_uf2"] = (
                self._detect_default_uf2() or ""
            )
            self._firmware_state.update(
                running=True,
                phase="starting",
                message="正在启动刷机任务…",
            )
            thread = threading.Thread(
                target=self._firmware_worker,
                args=(uf2, port.strip()),
                name="companion-firmware",
                daemon=True,
            )
            # 在锁内 start：与 DeviceLink.start_listener 同理，并发请求
            # 随后看到的状态一定是 running，不会重复启动第二个 worker。
            thread.start()
            snapshot = dict(self._firmware_state)
        snapshot["ok"] = True
        return snapshot

    def _api_firmware_status(self, _body: dict[str, Any]) -> dict[str, Any]:
        """返回当前刷机任务快照，供前端轮询。"""
        with self._firmware_lock:
            snapshot = dict(self._firmware_state)
        snapshot["ok"] = True
        return snapshot

    def _firmware_worker(self, uf2_path: str, port: str) -> None:
        """后台刷机线程：执行完整链路并把每阶段进度写回共享状态。

        这是后台线程的边界：任何未捕获异常都必须在此折叠为 ``error`` 状态，
        否则 ``running`` 会永久为真，界面再也无法发起下一次升级。

        Args:
            uf2_path: 已通过边界类型检查的 UF2 路径。
            port: 指定串口；空串表示自动枚举。
        """

        def on_progress(phase: str, progress: int, message: str) -> None:
            """把刷机回调转换为共享状态更新。"""
            with self._firmware_lock:
                self._firmware_state.update(
                    phase=str(phase),
                    progress=max(0, min(100, int(progress))),
                    message=str(message),
                )

        try:
            result = self._firmware_flash(
                uf2_path, port or None, on_progress=on_progress
            )
            old_info = result.get("old_info")
            new_info = result.get("new_info")
            message = str(result.get("message") or "升级完成")
        except Exception as exc:  # 后台边界：任何异常都要恢复 running 状态
            with self._firmware_lock:
                self._firmware_state.update(
                    running=False,
                    phase="error",
                    error=str(exc) or type(exc).__name__,
                    message="升级失败",
                )
            return
        with self._firmware_lock:
            self._firmware_state.update(
                running=False,
                phase="done",
                progress=100,
                message=message,
                old_info=old_info,
                new_info=new_info,
                error=None,
            )

    def _api_window_show(self, _body: dict[str, Any]) -> dict[str, Any]:
        """打开或前置主界面窗口。"""
        return {"ok": self.spawn_or_focus_ui()}

    def _api_app_quit(self, _body: dict[str, Any]) -> dict[str, Any]:
        """请求整个守护进程退出。"""
        self._stop_event.set()
        tray = self._tray
        if tray is not None:
            tray.stop()
        return {"ok": True}


class WebUiBridge:
    """暴露给 pywebview 的 JS API，把前端调用转发到本地 IPC。"""

    def __init__(self, client: IpcClient) -> None:
        """保存 IPC 客户端。

        Args:
            client: 已配置端口与 Token 的 :class:`IpcClient`。
        """
        self._client = client

    def get_state(self) -> dict[str, Any]:
        """读取完整状态快照。"""
        return self._client.get("/api/state")

    def get_cities(self) -> dict[str, Any]:
        """读取离线省-市列表。"""
        return self._client.get("/api/cities")

    def set_paused(self, paused: bool) -> dict[str, Any]:
        """暂停或恢复监控。"""
        return self._client.post("/api/pause", {"paused": paused})

    def set_theme(self, theme: int) -> dict[str, Any]:
        """切换设备主题。"""
        return self._client.post("/api/theme", {"theme": theme})

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        """保存设置补丁。"""
        return self._client.post("/api/settings", payload)

    def test_weather(self) -> dict[str, Any]:
        """立即刷新一次天气。"""
        return self._client.post("/api/weather/test", {})

    def probe_device(self) -> dict[str, Any]:
        """主动探测设备。"""
        return self._client.post("/api/device/probe", {})

    def usb_scan(self) -> dict[str, Any]:
        """扫描 Pico USB CDC 串口。"""
        return self._client.post("/api/provision/usb_scan", {})

    def usb_set_wifi(
        self, port: str, ssid: str, psk: str
    ) -> dict[str, Any]:
        """通过 USB 下发 Wi-Fi 凭据。"""
        return self._client.post(
            "/api/provision/usb_set_wifi",
            {"port": port, "ssid": ssid, "psk": psk},
        )

    def usb_firmware_info(self, port: str = "") -> dict[str, Any]:
        """读取 Pico W 的 USB 固件信息与默认 UF2 路径。"""
        return self._client.post(
            "/api/firmware/usb_info", {"port": port}
        )

    def flash_firmware(self, uf2_path: str, port: str = "") -> dict[str, Any]:
        """启动后台免按键刷机任务；结果通过状态接口轮询。"""
        return self._client.post(
            "/api/firmware/flash",
            {"uf2_path": uf2_path, "port": port},
        )

    def get_firmware_status(self) -> dict[str, Any]:
        """读取刷机任务快照。"""
        return self._client.get("/api/firmware/status")

    def pick_firmware_file(self) -> dict[str, Any]:
        """在 pywebview 窗口中弹出文件选择器选择 ``.uf2``。

        浏览器模式没有原生文件对话框，返回 ``unsupported`` 让前端提示用户
        直接粘贴路径。

        Returns:
            ``{"ok": True, "path": "..."}``；用户取消时 ``path`` 为空串；
            当前环境不支持文件对话框时返回 ``{"ok": False, "unsupported": True}``。
        """
        if webview is None:
            return {"ok": False, "unsupported": True}
        windows = getattr(webview, "windows", None)
        if windows:
            window = windows[0]
        else:
            active = getattr(webview, "active_window", None)
            window = active() if callable(active) else None
        if window is None:
            return {"ok": False, "unsupported": True}
        dialog = getattr(window, "create_file_dialog", None)
        if not callable(dialog):
            return {"ok": False, "unsupported": True}
        try:
            result = dialog(
                getattr(webview, "OPEN_DIALOG", 10),
                allow_multiple=False,
                file_types=("UF2 固件 (*.uf2)",),
            )
        except (AttributeError, OSError, TypeError):
            return {"ok": False, "unsupported": True}
        if not result:
            return {"ok": True, "path": ""}
        path = result[0] if isinstance(result, (list, tuple)) else result
        return {"ok": True, "path": str(path) if path else ""}

    def softap_connect(self, ap_ssid: str) -> dict[str, Any]:
        """切换到设备热点。"""
        return self._client.post(
            "/api/provision/softap_connect", {"ap_ssid": ap_ssid}
        )

    def softap_scan(self) -> dict[str, Any]:
        """在 SoftAP 模式下扫描 Wi-Fi。"""
        return self._client.post("/api/provision/softap_scan", {})

    def softap_set_wifi(
        self, ssid: str, psk: str, otp: str
    ) -> dict[str, Any]:
        """在 SoftAP 模式下提交 Wi-Fi 凭据与配对码。"""
        return self._client.post(
            "/api/provision/softap_set_wifi",
            {"ssid": ssid, "psk": psk, "otp": otp},
        )

    def softap_restore(
        self, ap_ssid: str, previous_ssid: str = ""
    ) -> dict[str, Any]:
        """退出设备热点并回连原网络。"""
        return self._client.post(
            "/api/provision/softap_restore",
            {"ap_ssid": ap_ssid, "previous_ssid": previous_ssid},
        )

    def run_diagnostics(self) -> dict[str, Any]:
        """执行一键诊断。"""
        return self._client.post("/api/diagnostics/run", {})

    def close_to_tray(self) -> dict[str, Any]:
        """通知前端关闭窗口即缩回托盘。

        真正隐藏窗口由 pywebview 前端调用 ``window.hide()`` 完成；这里返回
        确认结构，便于前端统一处理异步结果。
        """
        return {"ok": True, "action": "close_to_tray"}

    def quit_app(self) -> dict[str, Any]:
        """退出整个应用。"""
        return self._client.post("/api/app/quit", {})


def _webui_url() -> str:
    """返回主界面 URL。

    优先使用前端工程目录，尚未打包时回退仓库根目录的交互预览，最后回退
    ``about:blank``，保证界面进程在开发中间态也能启动。
    """
    candidates = (
        resource_path("companion/webui/index.html"),
        resource_path("desktop-companion-preview.html"),
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate.as_uri()
    return "about:blank"


def run_ui() -> int:
    """界面进程入口：读取 IPC 环境变量并启动 pywebview 窗口。

    Returns:
        成功启动返回 ``0``；端口或 Token 缺失 / 非法时返回 ``2``。
    """
    if webview is None:
        print(
            "pywebview 不可用；在 Ubuntu 桌面请直接运行 python3 -m companion.app",
            file=sys.stderr,
        )
        return 2
    port_raw = os.environ.get("PCPARTNER_IPC_PORT", "")
    token = os.environ.get("PCPARTNER_IPC_TOKEN", "")
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        return 2
    if not token:
        return 2
    try:
        client = IpcClient(port, token)
    except (TypeError, ValueError):
        return 2

    bridge = WebUiBridge(client)
    webview.create_window(
        APP_NAME,
        url=_webui_url(),
        js_api=bridge,
        width=1060,
        height=700,
        min_size=(900, 600),
        background_color="#070D18",
    )
    webview.start()
    return 0


def run_daemon(*, no_ui: bool = False) -> int:
    """守护进程入口：单实例保护、托盘常驻与按需拉起界面。

    Args:
        no_ui: ``True`` 时不自动打开主界面，只启动托盘与后台服务。

    Returns:
        正常退出返回 ``0``；已有实例时唤醒其窗口后同样返回 ``0``。
    """
    handle: Optional[int] = None
    if _native_ui():
        handle = acquire_single_instance()
        if handle is None:
            _wake_existing_ui()
            return 0

    daemon = CompanionDaemon()
    tray = TrayController(
        on_open=daemon.spawn_or_focus_ui,
        on_toggle_pause=daemon.toggle_pause,
        is_paused=lambda: daemon.settings.pause,
        on_toggle_autostart=daemon.toggle_autostart,
        is_autostart=lambda: daemon.settings.autostart,
        on_quit=daemon.request_stop,
    )
    daemon.attach_tray(tray)
    daemon.sync_autostart()

    watcher: Optional[threading.Thread] = None
    try:
        daemon.start()
        if not no_ui:
            daemon.spawn_or_focus_ui()
        watcher = threading.Thread(
            target=daemon.watch_loop,
            name="companion-watch",
            daemon=True,
        )
        watcher.start()
        tray.run()
        return 0
    finally:
        daemon.request_stop()
        tray.stop()
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=2.0)
        try:
            daemon.stop()
        finally:
            # 即使 daemon.stop() 抛错（例如子系统退出异常），也必须释放
            # 单实例互斥量，否则下次启动会被误判为已有实例。
            release_single_instance(handle)


def main(argv: Optional[list[str]] = None) -> int:
    """命令行入口：按 ``--ui`` / ``--no-ui`` 路由到界面或守护进程。

    Args:
        argv: 参数列表；``None`` 时读取 ``sys.argv[1:]``。

    Returns:
        子命令返回的进程退出码。
    """
    parser = argparse.ArgumentParser(
        prog="companion.app",
        description="电脑桌面伴侣：常驻守护进程与 pywebview 主界面。",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--ui",
        action="store_true",
        help="仅启动界面进程，从环境变量读取 IPC 端口与 Token。",
    )
    group.add_argument(
        "--no-ui",
        action="store_true",
        help="启动守护进程但不自动打开主界面。",
    )
    args = parser.parse_args(argv)
    if args.ui:
        return run_ui()
    return run_daemon(no_ui=args.no_ui)


if __name__ == "__main__":
    raise SystemExit(main())
