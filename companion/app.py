"""桌面伴侣双进程入口：常驻守护进程 + 按需拉起的 pywebview 界面。

进程模型：

* **守护进程**（默认模式）持有单实例互斥量、指标采集线程、设备链路、
  天气服务与本地回环 IPC，并常驻系统托盘；关闭主窗口只销毁界面进程，
  不中断监控。
* **界面进程**（``--ui``）由守护进程通过 ``--ui`` 子进程拉起，从环境变量
  ``PCPARTNER_IPC_PORT`` / ``PCPARTNER_IPC_TOKEN`` 取得 IPC 地址，用
  pywebview 承载前端页面，所有业务调用经 :class:`WebUiBridge` 转发到
  IPC，不在界面进程内直接访问设备。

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

import webview

from . import APP_NAME
from .city_db import CityDatabase, CityEntry, load_city_database, resource_path
from .device_link import (
    DeviceLink,
    SoftapWifiHelper,
    find_pico_usb_ports,
)
from .ipc import IpcClient, IpcServer, ipc_state_path
from .metrics_runner import MetricsRunner
from .settings import (
    ALLOWED_REFRESH_SECONDS,
    ALLOWED_WX_MINUTES,
    AppSettings,
    CitySetting,
    default_settings_path,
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
# 合法主题编号集合（0..4，共 5 套）。
_THEME_IDS = frozenset(range(5))
# 守护进程向外暴露的全部 IPC 路由及允许的 HTTP 方法。
_IPC_ROUTES: dict[str, frozenset[str]] = {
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
    "/api/window/show": frozenset(("POST",)),
    "/api/app/quit": frozenset(("POST",)),
}


def _register_ipc_routes() -> None:
    """把守护进程路由登记到 IPC 服务的模块级白名单。

    :class:`IpcServer` 用白名单拒绝未知路径，白名单保存在
    :mod:`companion.ipc` 的模块级 ``_ROUTES`` 中。守护进程在构造时一次性
    合并自身路由，避免在 ``ipc.py`` 与 ``app.py`` 之间维护两份分发表。
    """
    from . import ipc

    ipc._ROUTES.update(_IPC_ROUTES)  # noqa: SLF001 - 路由表的唯一登记点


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
        ctypes.c_bool,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise OSError(error, f"CreateMutexW 失败：{name}")
    if error == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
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
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    kernel32.CloseHandle(ctypes.c_void_p(handle))


def _bring_ui_to_foreground(pid: int) -> bool:
    """按进程 ID 查找可见顶层窗口并前置。

    64 位 Windows 的 ``HWND`` 与 ``LPARAM`` 都是指针宽度，必须声明为
    ``ctypes.c_void_p``；``GetWindowThreadProcessId`` 返回 ``DWORD``，
    声明为 ``c_ulong``，避免默认 ``int`` 在极端句柄下产生截断。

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
    enum_proc = callback_type(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    user32.EnumWindows.argtypes = [enum_proc, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_bool
    user32.GetWindowThreadProcessId.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_bool
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool

    found = False

    def _on_window(hwnd: int, _lparam: int) -> bool:
        """枚举回调：命中目标进程的可见窗口后恢复并前置。"""
        nonlocal found
        owner = ctypes.c_ulong()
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

    Returns:
        成功发出 ``/api/window/show`` 请求时返回 ``True``；状态文件不存在
        或 IPC 暂不可用时返回 ``False``。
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
            client.post("/api/window/show", {})
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        return True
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
        ipc_server_factory: Optional[Callable[[Any], IpcServer]] = None,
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
        """
        _register_ipc_routes()

        self._lock = threading.RLock()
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

        self._started = False
        self._stopped = False
        self._tray: Optional[TrayController] = None
        self._ui_process: Optional[Any] = None

        self._city_entry = self._resolve_city_entry(self._settings.city)
        self._configure_weather()

        factory = ipc_server_factory or IpcServer
        self._ipc = factory(self._handle_request)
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
        """停止全部子系统并删除 IPC 状态文件；重复调用安全。"""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._stop_event.set()
        self._ipc.stop()
        self._wx_svc.stop()
        self._metrics.stop()
        self._device.close()
        _remove_ipc_state()

    def request_stop(self) -> None:
        """请求守护进程退出，供托盘「退出」与 ``/api/app/quit`` 调用。"""
        self._stop_event.set()

    def sync_autostart(self) -> None:
        """把设置中的自启动开关同步到注册表；失败不阻塞启动。"""
        try:
            self._set_autostart(self.settings.autostart)
        except (OSError, ValueError):
            return

    def spawn_or_focus_ui(self) -> bool:
        """拉起界面子进程，或把已在运行的界面窗口前置。

        Returns:
            成功拉起子进程或成功唤醒已有窗口时返回 ``True``。
        """
        with self._lock:
            process = self._ui_process
        if process is not None and process.poll() is None:
            _bring_ui_to_foreground(process.pid)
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
            if os.name == "nt"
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
            self._ui_process = process
        return True

    def watch_loop(self) -> None:
        """首次探测设备，之后每 2 秒刷新托盘在线状态。"""
        try:
            self._device.probe(timeout_s=2.0)
        except (OSError, RuntimeError, ValueError):
            pass

        while not self._stop_event.wait(2.0):
            try:
                online = bool(self._device.status().online)
            except (OSError, RuntimeError):
                online = False
            tray = self._tray
            if tray is not None:
                tray.set_online(online)
            process = self._ui_process
            if process is not None and process.poll() is not None:
                with self._lock:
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

        Args:
            new_settings: 已通过校验的新设置。

        Returns:
            保存成功返回 ``True``；落盘失败返回 ``False`` 且内存设置不变。
        """
        with self._lock:
            try:
                save_settings(new_settings, self._settings_path)
            except OSError:
                return False
            self._settings = new_settings
            return True

    def _handle_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """按路径分发 IPC 请求；未知路径返回结构化错误。"""
        handler = self._handlers.get(request.get("path"))
        if handler is None:
            return {"ok": False, "err": "not_found"}
        body = request.get("body")
        return handler(body if isinstance(body, dict) else {})

    def _api_state(self, _body: dict[str, Any]) -> dict[str, Any]:
        """返回设置、设备、指标与天气的完整状态快照。"""
        with self._lock:
            settings = self._settings
        try:
            device = self._device.status()
        except (OSError, RuntimeError):
            device = None
        return {
            "ok": True,
            "settings": asdict(settings),
            "device": _device_payload(device),
            "metrics": self._metrics.status(),
            "weather": _weather_payload(self._wx_svc.latest),
            "weather_error": self._wx_svc.last_error,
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

        with self._lock:
            new_settings = replace(self._settings, pause=paused)
        if not self._persist(new_settings):
            return {"ok": False, "err": "save_failed"}
        try:
            self._metrics.set_paused(paused)
        except (OSError, ValueError):
            pass
        self._refresh_tray()
        return {"ok": True, "paused": paused}

    def _api_theme(self, body: dict[str, Any]) -> dict[str, Any]:
        """切换设备主题；设备临时离线时仍保存主题供下次同步。"""
        theme = body.get("theme")
        if isinstance(theme, bool) or not isinstance(theme, int):
            return {"ok": False, "err": "bad_theme"}
        if theme not in _THEME_IDS:
            return {"ok": False, "err": "bad_theme"}

        with self._lock:
            new_settings = replace(self._settings, theme=theme)
        if not self._persist(new_settings):
            return {"ok": False, "err": "save_failed"}
        try:
            self._device.send_theme(theme)
        except (OSError, RuntimeError, ValueError):
            # 设备离线不是用户输入错误：主题已保存，恢复在线后仍可重新下发。
            pass
        return {"ok": True, "theme": theme}

    def _api_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """校验并保存设置补丁，返回最新完整设置。"""
        new_settings = self.settings
        city_entry: Optional[CityEntry] = None
        changed_city = False
        changed_wx = False

        if "theme" in body:
            theme = body["theme"]
            if (
                isinstance(theme, bool)
                or not isinstance(theme, int)
                or theme not in _THEME_IDS
            ):
                return {"ok": False, "err": "bad_theme"}
            new_settings = replace(new_settings, theme=theme)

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

        if "nic" in body:
            nic = body["nic"]
            if not isinstance(nic, str) or not nic.strip():
                return {"ok": False, "err": "bad_type"}
            new_settings = replace(new_settings, nic=nic.strip())

        if "refresh_s" in body:
            refresh = body["refresh_s"]
            if isinstance(refresh, bool) or not isinstance(refresh, (int, float)):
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

        if "pause" in body:
            try:
                self._metrics.set_paused(new_settings.pause)
            except (OSError, ValueError):
                pass
        if "refresh_s" in body:
            try:
                self._metrics.set_refresh_s(new_settings.refresh_s)
            except (OSError, ValueError):
                pass
        if "nic" in body:
            try:
                self._metrics.set_nic(new_settings.nic)
            except (OSError, ValueError):
                pass
        if changed_city and city_entry is not None:
            self._city_entry = city_entry
        if changed_city or changed_wx:
            self._configure_weather()
        if "autostart" in body:
            self.sync_autostart()
        if "pause" in body:
            self._refresh_tray()

        return {"ok": True, "settings": asdict(new_settings)}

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
        """主动探测设备在线状态。"""
        try:
            online = bool(self._device.probe())
        except (OSError, RuntimeError, ValueError):
            online = False
        return {
            "ok": True,
            "online": online,
            "device": _device_payload(self._device.status()),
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
    if os.name == "nt":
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
            watcher.join(timeout=3.0)
        daemon.stop()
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
