"""``companion.tray`` 与 ``companion.app`` 的单元测试。

覆盖范围：

- 守护进程、真实回环 IPC 与 pywebview 桥接的端到端往返：读取状态、
  保存网卡设置、切换主题、暂停监控与手动测试天气；
- 主题下发遇到 ``OSError`` 时仍保存设置并返回成功，设备暂时离线不阻塞；
- SoftAP 配网返回 ``prv=err`` 时映射为结构化业务错误，不抛 500；
- 非法主题、非法设置字段（刷新间隔、天气间隔、城市与类型）被干净拒绝，
  不会落盘也不会让请求线程崩溃；
- 托盘图标为 32×32 RGBA，Pillow 可正常读取；托盘控制器在图标尚未创建
  或已销毁时调用 ``set_online`` / ``stop`` 仍然安全；
- ``main`` 根据 ``--ui`` / ``--no-ui`` 正确路由，``run_ui`` 从环境变量读取
  IPC 端口与 Token 并把窗口参数交给 pywebview。

测试全部使用注入的假采集器、假设备链路与假天气服务，不需要真实网卡、
串口、注册表或外网；IPC 走真实 127.0.0.1 回环套接字以验证端到端行为。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pystray

from companion import app as companion_app
from companion import tray as companion_tray
from companion.device_link import DeviceStatus
from companion.ipc import IpcClient
from companion.settings import AppSettings, CitySetting, save_settings

# 合法主题编号范围，与固件和设置模块保持一致。
VALID_THEMES = (0, 1, 2, 3, 4)


class _FakeUiProcess:
    """模拟 ``subprocess.Popen`` 的最小进程对象，记录终止与等待调用。"""

    def __init__(self, pid: int = 4242, wait_timeout_once: bool = False) -> None:
        """初始化仍处运行状态的假进程。

        Args:
            pid: 进程 ID。
            wait_timeout_once: 第一次 ``wait`` 是否抛出
                ``subprocess.TimeoutExpired``，用于验证强制结束路径。
        """
        self.pid = pid
        self.returncode: int | None = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_timeouts: list[float | None] = []
        self._raise_timeout = wait_timeout_once

    def poll(self) -> int | None:
        """返回退出码；``None`` 表示仍在运行。"""
        return self.returncode

    def terminate(self) -> None:
        """记录优雅终止调用。"""
        self.terminate_calls += 1
        self.returncode = 0

    def kill(self) -> None:
        """记录强制结束调用。"""
        self.kill_calls += 1
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        """记录超时参数并按配置模拟超时。"""
        self.wait_timeouts.append(timeout)
        if self._raise_timeout:
            self._raise_timeout = False
            raise subprocess.TimeoutExpired(cmd="ui", timeout=timeout)
        return 0 if self.returncode is None else self.returncode


class _FakeMetrics:
    """记录调用并返回固定状态的采集运行器替身。"""

    def __init__(self) -> None:
        """初始化默认状态。"""
        self.started = False
        self.stopped = False
        self.paused = False
        self.refresh_s = 1.0
        self.nic = "auto"

    def start(self) -> None:
        """记录启动调用。"""
        self.started = True

    def stop(self) -> None:
        """记录停止调用。"""
        self.stopped = True

    def set_paused(self, paused: bool) -> None:
        """更新暂停状态，并校验类型与真实实现一致。"""
        if not isinstance(paused, bool):
            raise ValueError("paused 必须是布尔值")
        self.paused = paused

    def set_refresh_s(self, refresh_s: float) -> float:
        """更新刷新间隔并返回生效值。"""
        if isinstance(refresh_s, bool) or not isinstance(refresh_s, (int, float)):
            raise ValueError("refresh_s 必须是数值")
        self.refresh_s = float(refresh_s)
        return self.refresh_s

    def set_nic(self, nic: str) -> None:
        """更新网卡名。"""
        self.nic = nic

    def status(self) -> dict:
        """返回供状态接口序列化的快照。"""
        return {
            "running": self.started and not self.stopped,
            "paused": self.paused,
            "refresh_s": self.refresh_s,
            "nic": self.nic,
            "active_nic": "以太网",
            "local_ip": "192.168.1.10",
            "broadcast": "192.168.1.255",
            "seq": 7,
            "sent": 7,
            "last_error": None,
        }


class _FakeDevice:
    """记录下发内容并模拟在线状态的设备链路替身。"""

    def __init__(self) -> None:
        """初始化默认在离线状态。"""
        self.listening = False
        self.closed = False
        self.online = False
        self.theme_history: list[int] = []
        self.send_theme_error: Exception | None = None
        self.softap_response: dict = {"prv": "ok"}
        self.usb_response: dict = {"prv": "ok"}

    def start_listener(self) -> None:
        """记录后台监听已启动。"""
        self.listening = True

    def close(self) -> None:
        """记录链路关闭。"""
        self.closed = True

    def probe(self, timeout_s: float = 2.0) -> bool:
        """模拟探测成功并置为在线。"""
        self.online = True
        return True

    def status(self) -> DeviceStatus:
        """返回当前设备状态快照。"""
        return DeviceStatus(
            online=self.online,
            theme_id=self.theme_history[-1] if self.theme_history else 0,
            fw="1.5.0",
            rssi=-55,
            mode=1,
            ip="192.168.1.50",
        )

    def send_theme(self, theme_id: int) -> None:
        """记录主题下发，必要时模拟设备离线异常。"""
        if self.send_theme_error is not None:
            raise self.send_theme_error
        self.theme_history.append(theme_id)

    def send_weather(self, snapshot) -> None:
        """天气回调在本测试中无需记录。"""

    def softap_command(self, command, *, timeout_s: float = 4.0) -> dict:
        """返回预设的 SoftAP 应答。"""
        return self.softap_response

    def usb_command(self, port, command, *, timeout_s: float = 3.0) -> dict:
        """返回预设的 USB 应答。"""
        return self.usb_response


class _FakeWeatherService:
    """只记录配置与触发次数的天气服务替身。"""

    def __init__(self) -> None:
        """初始化未配置状态。"""
        self.configured = None
        self.started = False
        self.stopped = False
        self.triggered = 0
        self._latest = None
        self._last_error = None

    def configure(self, *, entry, wx_min: int, on_weather=None) -> None:
        """记录城市与刷新间隔。"""
        self.configured = (entry, wx_min, on_weather)

    def start(self) -> None:
        """记录启动调用。"""
        self.started = True

    def stop(self) -> None:
        """记录停止调用。"""
        self.stopped = True

    def trigger_now(self) -> None:
        """记录一次手动刷新请求。"""
        self.triggered += 1

    @property
    def latest(self):
        """返回最近一次天气快照。"""
        return self._latest

    @property
    def last_error(self):
        """返回最近一次抓取错误。"""
        return self._last_error


class _FakeFirmware:
    """可控制进度的固件信息与刷机替身。

    后台 worker 会真实运行在独立线程中，因此用 ``release`` 事件把任务
    悬停在中间阶段，主线程可据此断言 ``running``、``busy`` 与轮询行为。
    """

    def __init__(self) -> None:
        """初始化默认成功结果与同步事件。"""
        self.info_calls: list[str | None] = []
        self.flash_calls: list[tuple[str, str | None]] = []
        self.info_result: dict = {
            "ok": True,
            "port": "COM7",
            "fw": "1.5.0",
            "cmdset": 2,
            "supports_bootsel": True,
            "mac": "AABBCCDDEEFF",
            "wifi": True,
            "wx": True,
            "wx_err": "",
        }
        self.flash_result: dict = {
            "ok": True,
            "uf2": "/tmp/pico_status_screen.uf2",
            "old_info": dict(self.info_result),
            "new_info": {
                "ok": True,
                "port": "COM7",
                "fw": "1.6.0",
                "cmdset": 2,
                "supports_bootsel": True,
                "mac": "AABBCCDDEEFF",
                "wifi": True,
                "wx": True,
                "wx_err": "",
            },
            "message": "升级完成：1.6.0 已运行",
        }
        self.flash_error: Exception | None = None
        self.default_path = "/tmp/build/pico_status_screen.uf2"
        self.started = threading.Event()
        self.release = threading.Event()

    def info(self, port: str | None = None) -> dict:
        """记录端口并返回预设 info。"""
        self.info_calls.append(port)
        return dict(self.info_result)

    def flash(self, uf2_path, port=None, on_progress=None) -> dict:
        """记录刷机参数，悬停直到测试放行，再返回预设结果。"""
        self.flash_calls.append((uf2_path, port))
        self.started.set()
        if on_progress is not None:
            on_progress("bootsel", 25, "正在请求设备进入 BOOTSEL…")
        self.release.wait(timeout=3.0)
        if self.flash_error is not None:
            raise self.flash_error
        if on_progress is not None:
            on_progress("done", 100, "升级完成")
        return dict(self.flash_result)

    def default(self) -> str:
        """返回预设的默认 UF2 路径。"""
        return self.default_path


class CompanionAppTests(unittest.TestCase):
    """验证双进程守护、IPC 桥接、输入校验与托盘生命周期。"""

    def setUp(self) -> None:
        """为每个用例创建隔离的 APPDATA、设置文件与依赖替身。"""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._appdata_patch = patch.dict(
            os.environ, {"APPDATA": self._tmp.name}
        )
        self._appdata_patch.start()
        self.addCleanup(self._appdata_patch.stop)

        self.settings_path = Path(self._tmp.name) / "settings.json"
        self.metrics = _FakeMetrics()
        self.device = _FakeDevice()
        self.weather = _FakeWeatherService()

    def _make_daemon(self) -> companion_app.CompanionDaemon:
        """构造注入测试替身、启动真实回环 IPC 的守护进程。

        Returns:
            已启动并注册了清理动作的 :class:`CompanionDaemon`。
        """
        daemon = companion_app.CompanionDaemon(
            settings_path=self.settings_path,
            device=self.device,
            metrics=self.metrics,
            weather_service=self.weather,
        )
        daemon.start()
        self.addCleanup(daemon.stop)
        return daemon

    def _make_bridge(
        self, daemon: companion_app.CompanionDaemon
    ) -> companion_app.WebUiBridge:
        """用守护进程真实端口与 Token 创建 IPC 客户端和 Web UI 桥。"""
        client = IpcClient(daemon.port, daemon.token)
        return companion_app.WebUiBridge(client)

    def _make_firmware_daemon(
        self, firmware: _FakeFirmware
    ) -> companion_app.CompanionDaemon:
        """构造注入了假固件函数的守护进程，并启动真实 IPC。

        Args:
            firmware: 固件信息与刷机替身。

        Returns:
            已启动并注册清理动作的 :class:`CompanionDaemon`。
        """
        daemon = companion_app.CompanionDaemon(
            settings_path=self.settings_path,
            device=self.device,
            metrics=self.metrics,
            weather_service=self.weather,
            firmware_info_fn=firmware.info,
            firmware_flash_fn=firmware.flash,
            firmware_default_fn=firmware.default,
        )
        daemon.start()
        self.addCleanup(daemon.stop)
        return daemon

    @staticmethod
    def _wait_until(predicate, timeout: float = 2.0) -> bool:
        """轮询等待条件成立。

        Args:
            predicate: 无参判断函数。
            timeout: 最长等待秒数。

        Returns:
            超时前条件成立返回 ``True``，否则返回 ``False``。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_daemon_ipc_and_webui_bridge_end_to_end(self) -> None:
        """守护进程经受真实 IPC 完成状态、设置、主题、暂停与天气往返。"""
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        state = bridge.get_state()
        self.assertIs(state["ok"], True)
        self.assertEqual(state["settings"]["nic"], "auto")
        self.assertIn("device", state)

        cities = bridge.get_cities()
        self.assertIs(cities["ok"], True)
        self.assertTrue(cities["provinces"])
        self.assertIn("p", cities["provinces"][0])

        saved = bridge.save_settings({"nic": "WLAN"})
        self.assertIs(saved["ok"], True)
        self.assertEqual(saved["settings"]["nic"], "WLAN")
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["nic"], "WLAN")

        themed = bridge.set_theme(0)
        self.assertEqual(themed, {"ok": True, "theme": 0})
        self.assertEqual(self.device.theme_history, [0])

        paused = bridge.set_paused(True)
        self.assertEqual(paused, {"ok": True, "paused": True})
        self.assertIs(self.metrics.paused, True)

        weather = bridge.test_weather()
        self.assertIs(weather["ok"], True)
        self.assertEqual(self.weather.triggered, 1)

        final_state = bridge.get_state()
        self.assertEqual(final_state["settings"]["theme"], 0)
        self.assertIs(final_state["settings"]["pause"], True)

    def test_theme_send_oserror_and_prv_err_payload_handling(self) -> None:
        """主题下发 OSError 仍保存；SoftAP 错误码被映射为业务错误。"""
        self.device.send_theme_error = OSError("device offline")
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        themed = bridge.set_theme(0)
        self.assertEqual(themed, {"ok": True, "theme": 0})
        self.assertEqual(daemon.settings.theme, 0)
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["theme"], 0)

        self.device.softap_response = {
            "prv": "err",
            "err": "bad_otp",
            "left": 4,
        }
        result = bridge.softap_set_wifi("HomeWiFi", "secret", "123456")
        self.assertEqual(
            result,
            {
                "ok": False,
                "error": "bad_otp",
                "data": {"prv": "err", "err": "bad_otp", "left": 4},
            },
        )

    def test_invalid_theme_is_rejected_without_saving(self) -> None:
        """99、布尔值与字符串主题统一返回 bad_theme，且不写盘。"""
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        for bad_theme in (1, 99, True, "bad"):
            with self.subTest(theme=bad_theme):
                result = bridge.set_theme(bad_theme)
                self.assertEqual(result, {"ok": False, "err": "bad_theme"})
                self.assertEqual(daemon.settings.theme, 0)

        self.assertFalse(self.settings_path.exists())
        self.assertEqual(self.device.theme_history, [])

    def test_settings_validation_rejects_bad_values_cleanly(self) -> None:
        """刷新间隔、天气间隔、城市与类型非法时返回结构化错误且不落盘。"""
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)
        before = AppSettings(
            autostart=daemon.settings.autostart,
            theme=daemon.settings.theme,
            city=CitySetting(
                p=daemon.settings.city.p,
                c=daemon.settings.city.c,
                lat=daemon.settings.city.lat,
                lon=daemon.settings.city.lon,
            ),
            refresh_s=daemon.settings.refresh_s,
            wx_min=daemon.settings.wx_min,
            nic=daemon.settings.nic,
            pause=daemon.settings.pause,
            installed_at=daemon.settings.installed_at,
            setup_done=daemon.settings.setup_done,
        )

        cases = (
            ({"refresh_s": 3.0}, "bad_refresh"),
            ({"refresh_s": "fast"}, "bad_type"),
            ({"refresh_s": True}, "bad_type"),
            ({"wx_min": 45}, "bad_wx_min"),
            ({"wx_min": "30"}, "bad_type"),
            ({"city": {"p": "不存在省", "c": "不存在市"}}, "bad_city"),
            ({"city": []}, "bad_type"),
            ({"city": {"p": "北京市"}}, "bad_type"),
            ({"nic": 5}, "bad_type"),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                result = bridge.save_settings(body)
                self.assertEqual(result, {"ok": False, "err": expected})
                self.assertEqual(daemon.settings, before)

        self.assertFalse(self.settings_path.exists())

    def test_tray_image_and_controller_edge_lifecycle(self) -> None:
        """托盘图标尺寸与模式正确，控制器在无图标时调用安全。"""
        online = companion_tray.create_tray_image(True)
        offline = companion_tray.create_tray_image(False)

        for image in (online, offline):
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(image.size, (32, 32))
            image.load()

        self.assertEqual(online.getpixel((16, 16)), (74, 222, 128, 255))
        self.assertEqual(offline.getpixel((16, 16)), (245, 181, 66, 255))

        controller = companion_tray.TrayController(
            on_open=lambda: None,
            on_toggle_pause=lambda: None,
            is_paused=lambda: False,
            on_toggle_autostart=lambda: None,
            is_autostart=lambda: False,
            on_quit=lambda: None,
            icon_factory=lambda *args, **kwargs: None,
        )
        self.assertIsNone(controller._icon)
        controller.set_online(True)
        controller.refresh_menu()
        controller.stop()
        controller.stop()

    def test_tray_unavailable_degrades_without_blocking(self) -> None:
        """无 AppIndicator 后端时控制器退化为无图标，不阻断启动与退出。"""
        with patch.object(companion_tray, "pystray", None):
            controller = companion_tray.TrayController(
                on_open=lambda: None,
                on_toggle_pause=lambda: None,
                is_paused=lambda: False,
                on_toggle_autostart=lambda: None,
                is_autostart=lambda: False,
                on_quit=lambda: None,
            )
            self.assertIsNone(controller._icon)
            controller.set_online(True)
            controller.refresh_menu()
            controller.stop()
            self.assertTrue(controller._run_event.is_set())

    def test_stop_terminates_running_ui_process(self) -> None:
        """``stop`` 对仍在运行的界面子进程执行 terminate 并限时等待。"""
        daemon = self._make_daemon()
        process = _FakeUiProcess()
        daemon._ui_process = process

        daemon.stop()

        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.wait_timeouts, [2.0])
        self.assertEqual(process.kill_calls, 0)
        self.assertIsNone(daemon._ui_process)

    def test_stop_force_kills_ui_process_on_wait_timeout(self) -> None:
        """优雅终止超时后升级为 ``kill``，避免留下孤儿进程。"""
        daemon = self._make_daemon()
        process = _FakeUiProcess(wait_timeout_once=True)
        daemon._ui_process = process

        daemon.stop()

        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.kill_calls, 1)
        self.assertEqual(process.wait_timeouts, [2.0, 1.0])
        self.assertIsNone(daemon._ui_process)

    def test_concurrent_spawn_or_focus_only_spawns_one_ui(self) -> None:
        """并发托盘点击与 ``/api/window/show`` 只创建一个界面进程。"""
        daemon = self._make_daemon()
        process = _FakeUiProcess()
        barrier = threading.Barrier(2)
        results: list[bool] = []

        def _call() -> None:
            """等待两个线程同时进入后调用拉起逻辑。"""
            barrier.wait()
            results.append(daemon.spawn_or_focus_ui())

        expected_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        with patch.object(companion_app, "_native_ui", return_value=True), patch.object(
            companion_app.subprocess, "Popen", return_value=process
        ) as popen, patch.object(
            companion_app, "_bring_ui_to_foreground", return_value=True
        ):
            threads = [threading.Thread(target=_call) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)

        self.assertEqual(results, [True, True])
        popen.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["creationflags"], expected_flags)
        self.assertIs(daemon._ui_process, process)

    def test_spawn_or_focus_ui_reuses_browser_server_on_linux(self) -> None:
        """Linux 下重复打开界面复用同一个浏览器服务，不创建界面子进程。"""
        daemon = self._make_daemon()
        server = Mock()

        with patch.object(companion_app, "_native_ui", return_value=False), patch.object(
            companion_app, "WebUiServer", return_value=server
        ) as factory, patch.object(companion_app.subprocess, "Popen") as popen:
            self.assertTrue(daemon.spawn_or_focus_ui())
            self.assertTrue(daemon.spawn_or_focus_ui())

        factory.assert_called_once()
        server.start.assert_called_once_with()
        self.assertEqual(server.open.call_count, 2)
        popen.assert_not_called()

    def test_tray_menu_items_callbacks_and_set_online(self) -> None:
        """托盘菜单文案、勾选回调、动作回调与图标切换均按状态工作。"""
        state = {"paused": False, "autostart": False}
        calls: list[str] = []
        captured: dict[str, object] = {}

        def factory(name, image, title, menu):
            """捕获菜单并返回可断言的图标替身。"""
            captured["menu"] = menu
            return Mock()

        controller = companion_tray.TrayController(
            on_open=lambda: calls.append("open"),
            on_toggle_pause=lambda: state.__setitem__(
                "paused", not state["paused"]
            ),
            is_paused=lambda: state["paused"],
            on_toggle_autostart=lambda: state.__setitem__(
                "autostart", not state["autostart"]
            ),
            is_autostart=lambda: state["autostart"],
            on_quit=lambda: calls.append("quit"),
            icon_factory=factory,
        )
        icon = controller._icon
        menu = captured["menu"]
        self.assertIsNotNone(menu)
        items = [
            item for item in menu.items if item is not pystray.Menu.SEPARATOR
        ]
        by_text = {item.text: item for item in items}
        self.assertEqual(
            set(by_text),
            {"打开主界面", "暂停监控", "开机自启动", "退出"},
        )

        by_text["打开主界面"](icon)
        self.assertEqual(calls, ["open"])

        pause_item = by_text["暂停监控"]
        pause_item(icon)
        self.assertTrue(state["paused"])
        self.assertEqual(pause_item.text, "恢复监控")
        icon.update_menu.assert_called_once_with()

        autostart_item = by_text["开机自启动"]
        self.assertFalse(autostart_item.checked)
        autostart_item(icon)
        self.assertTrue(state["autostart"])
        self.assertTrue(autostart_item.checked)

        controller.set_online(True)
        self.assertEqual(icon.icon.getpixel((16, 16)), (74, 222, 128, 255))

        by_text["退出"](icon)
        self.assertIn("quit", calls)
        icon.stop.assert_called_once_with()

    @unittest.skipUnless(os.name == "nt", "单实例互斥量仅支持 Windows")
    def test_single_instance_mutex_lifecycle(self) -> None:
        """同一名称第二次获取返回 ``None``，释放后可重新获取。"""
        name = rf"Local\PcPartnerTest.{os.getpid()}.{time.monotonic_ns()}"
        first = companion_app.acquire_single_instance(name)
        self.assertIsInstance(first, int)
        self.assertIsNone(companion_app.acquire_single_instance(name))

        companion_app.release_single_instance(first)

        second = companion_app.acquire_single_instance(name)
        self.assertIsNotNone(second)
        companion_app.release_single_instance(second)

    def test_start_writes_ipc_state_utf8_lf_and_stop_removes_it(self) -> None:
        """启动写入 UTF-8/LF 的 ``ipc.json``，停止时删除该文件。"""
        daemon = self._make_daemon()
        path = companion_app.ipc_state_path()

        self.assertTrue(path.exists())
        raw = path.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertTrue(raw.endswith(b"\n"))
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["port"], daemon.port)
        self.assertEqual(payload["token"], daemon.token)

        daemon.stop()
        self.assertFalse(path.exists())

    def test_api_settings_theme_is_sent_to_device(self) -> None:
        """``/api/settings`` 携带主题时与 ``/api/theme`` 一样下发设备。"""
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        result = bridge.save_settings({"theme": 0})

        self.assertIs(result["ok"], True)
        self.assertEqual(result["settings"]["theme"], 0)
        self.assertEqual(self.device.theme_history, [0])
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["theme"], 0)

    def test_api_settings_validates_setup_done(self) -> None:
        """``setup_done`` 只接受布尔值，非法值返回 ``bad_setup_done``。"""
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        rejected = bridge.save_settings({"setup_done": 1})
        self.assertEqual(rejected, {"ok": False, "err": "bad_setup_done"})
        self.assertIs(daemon.settings.setup_done, False)
        self.assertFalse(self.settings_path.exists())

        accepted = bridge.save_settings({"setup_done": True})
        self.assertIs(accepted["ok"], True)
        self.assertIs(accepted["settings"]["setup_done"], True)
        self.assertIs(daemon.settings.setup_done, True)

    def test_run_daemon_releases_resources_when_stop_raises(self) -> None:
        """``daemon.stop()`` 抛错时仍释放互斥量并等待观察线程。"""
        daemon = Mock()
        daemon.stop.side_effect = RuntimeError("stop failed")
        tray = Mock()
        watcher = Mock()

        with patch.object(companion_app, "_native_ui", return_value=True), patch.object(
            companion_app, "acquire_single_instance", return_value=42
        ), patch.object(
            companion_app, "release_single_instance"
        ) as release, patch.object(
            companion_app, "CompanionDaemon", return_value=daemon
        ), patch.object(
            companion_app, "TrayController", return_value=tray
        ), patch.object(
            companion_app.threading, "Thread", return_value=watcher
        ):
            with self.assertRaises(RuntimeError):
                companion_app.run_daemon(no_ui=True)

        watcher.join.assert_called_once_with(timeout=2.0)
        daemon.request_stop.assert_called_once_with()
        daemon.stop.assert_called_once_with()
        tray.stop.assert_called_once_with()
        release.assert_called_once_with(42)

    def test_main_routes_ui_and_daemon_modes(self) -> None:
        """``--ui`` 只调用 run_ui，``--no-ui`` 以 no_ui=True 调用 run_daemon。"""
        with patch.object(companion_app, "run_ui", return_value=0) as run_ui:
            with patch.object(
                companion_app, "run_daemon", return_value=0
            ) as run_daemon:
                self.assertEqual(companion_app.main(["--ui"]), 0)
                run_ui.assert_called_once_with()
                run_daemon.assert_not_called()

                self.assertEqual(companion_app.main(["--no-ui"]), 0)
                run_daemon.assert_called_once_with(no_ui=True)

    def test_run_ui_reads_ipc_environment_and_configures_window(self) -> None:
        """run_ui 从环境变量读取端口与 Token，并把固定窗口参数交给 pywebview。"""
        fake_webview = SimpleNamespace(
            create_window=Mock(return_value=object()),
            start=Mock(),
        )
        env = {
            "PCPARTNER_IPC_PORT": "54321",
            "PCPARTNER_IPC_TOKEN": "token-abc",
        }
        with patch.dict(os.environ, env), patch.object(
            companion_app, "webview", fake_webview
        ):
            self.assertEqual(companion_app.run_ui(), 0)

        kwargs = fake_webview.create_window.call_args.kwargs
        self.assertEqual(kwargs["width"], 1060)
        self.assertEqual(kwargs["height"], 700)
        self.assertEqual(kwargs["min_size"], (900, 600))
        self.assertEqual(kwargs["background_color"], "#070D18")
        self.assertIsInstance(kwargs["js_api"], companion_app.WebUiBridge)
        fake_webview.start.assert_called_once_with()

    def test_run_ui_rejects_missing_environment(self) -> None:
        """缺少端口或 Token 时返回非零值且不创建窗口。"""
        fake_webview = SimpleNamespace(
            create_window=Mock(), start=Mock()
        )
        with patch.dict(
            os.environ,
            {"PCPARTNER_IPC_PORT": "", "PCPARTNER_IPC_TOKEN": ""},
            clear=False,
        ), patch.object(companion_app, "webview", fake_webview):
            self.assertNotEqual(companion_app.run_ui(), 0)
        fake_webview.create_window.assert_not_called()
        fake_webview.start.assert_not_called()

    def test_start_applies_persisted_pause_and_stop_always_removes_ipc_state(self) -> None:
        """重启时应同步持久化的暂停开关，且停止异常时仍清理 ipc.json。"""
        save_settings(AppSettings(pause=True), self.settings_path)
        daemon = self._make_daemon()
        self.assertTrue(self.metrics.paused)
        ipc_file = companion_app.ipc_state_path()
        self.assertTrue(ipc_file.is_file())

        with patch.object(
            self.metrics, "stop", side_effect=RuntimeError("metrics boom")
        ):
            with self.assertRaises(RuntimeError):
                daemon.stop()
        self.assertFalse(ipc_file.exists())

    def test_sync_autostart_respects_registry_on_fresh_install(self) -> None:
        """首次启动尚未生成设置文件时，应尊重安装器勾选状态，不得强行回写 Run 键。"""
        setter = Mock()
        daemon = companion_app.CompanionDaemon(
            settings_path=self.settings_path,
            device=self.device,
            metrics=self.metrics,
            weather_service=self.weather,
            autostart_setter=setter,
            get_autostart_fn=lambda: False,
        )
        daemon.sync_autostart()
        self.assertFalse(daemon.settings.autostart)
        setter.assert_not_called()

    def test_watch_loop_only_updates_tray_on_online_transition(self) -> None:
        """在线状态未变化时 watch_loop 不得重复重建托盘图标。"""
        daemon = self._make_daemon()
        fake_tray = SimpleNamespace(set_online=Mock())
        daemon.attach_tray(fake_tray)
        calls = 0

        def wait_twice(_timeout: float) -> bool:
            nonlocal calls
            calls += 1
            return calls > 3

        with patch.object(daemon._stop_event, "wait", side_effect=wait_twice):
            daemon.watch_loop()
        # probe() 仅首次让 online 从 False 跃迁为 True，后续轮询保持在线不再重建图标。
        fake_tray.set_online.assert_called_once_with(True)

    def test_firmware_routes_and_bridge_surface(self) -> None:
        """固件路由的方法白名单与桥接方法名必须完整。"""
        self.assertEqual(
            companion_app._DAEMON_ROUTES["/api/firmware/usb_info"],
            frozenset(("POST",)),
        )
        self.assertEqual(
            companion_app._DAEMON_ROUTES["/api/firmware/flash"],
            frozenset(("POST",)),
        )
        self.assertEqual(
            companion_app._DAEMON_ROUTES["/api/firmware/status"],
            frozenset(("GET",)),
        )
        for name in (
            "usb_firmware_info",
            "flash_firmware",
            "get_firmware_status",
            "pick_firmware_file",
        ):
            with self.subTest(name=name):
                self.assertTrue(
                    callable(
                        getattr(companion_app.WebUiBridge, name, None)
                    )
                )

    def test_usb_firmware_info_bridge_returns_default_path_and_errors(self) -> None:
        """检测接口返回结构化 info 与默认 UF2，失败时折叠为可读错误。"""
        firmware = _FakeFirmware()
        daemon = self._make_firmware_daemon(firmware)
        bridge = self._make_bridge(daemon)

        result = bridge.usb_firmware_info("COM7")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["default_uf2"], firmware.default_path)
        self.assertEqual(result["info"]["cmdset"], 2)
        self.assertIs(result["info"]["supports_bootsel"], True)
        self.assertEqual(firmware.info_calls, ["COM7"])

        bridge.usb_firmware_info("")
        self.assertEqual(firmware.info_calls[-1], None)

        firmware.info_result = {
            "ok": False,
            "error": "没有检测到 Pico W USB 串口",
        }
        failed = bridge.usb_firmware_info("")
        self.assertIs(failed["ok"], False)
        self.assertIn("没有检测到", failed["error"])
        self.assertEqual(failed["default_uf2"], firmware.default_path)

    def test_firmware_flash_runs_in_background_and_rejects_duplicate(self) -> None:
        """刷机请求立即返回；运行期间第二次请求返回 busy，状态可轮询到完成。"""
        firmware = _FakeFirmware()
        self.addCleanup(firmware.release.set)
        daemon = self._make_firmware_daemon(firmware)
        bridge = self._make_bridge(daemon)

        started_at = time.monotonic()
        result = bridge.flash_firmware("/tmp/fw.uf2", "COM7")
        elapsed = time.monotonic() - started_at

        self.assertIs(result["ok"], True)
        self.assertIs(result["running"], True)
        self.assertLess(elapsed, 1.0, "刷机请求不得同步等待设备")
        self.assertTrue(firmware.started.wait(2.0))
        self.assertTrue(
            self._wait_until(
                lambda: bridge.get_firmware_status()["phase"] == "bootsel"
            )
        )

        busy = bridge.flash_firmware("/tmp/fw.uf2", "COM7")
        self.assertEqual(busy["err"], "busy")
        self.assertIs(busy["ok"], False)
        self.assertEqual(len(firmware.flash_calls), 1)

        status = bridge.get_firmware_status()
        self.assertIs(status["running"], True)
        self.assertGreaterEqual(status["progress"], 25)

        firmware.release.set()
        self.assertTrue(
            self._wait_until(
                lambda: bridge.get_firmware_status()["running"] is False
            )
        )
        final = bridge.get_firmware_status()
        self.assertEqual(final["phase"], "done")
        self.assertEqual(final["progress"], 100)
        self.assertEqual(final["old_info"]["fw"], "1.5.0")
        self.assertEqual(final["new_info"]["fw"], "1.6.0")
        self.assertIsNone(final["error"])
        self.assertEqual(firmware.flash_calls, [("/tmp/fw.uf2", "COM7")])

    def test_firmware_flash_reports_worker_error_and_allows_retry(self) -> None:
        """后台异常必须恢复 running=False 并保留可读错误，之后可再次启动。"""
        firmware = _FakeFirmware()
        firmware.flash_error = RuntimeError(
            "当前固件不支持免按键升级（cmdset 低于 2）"
        )
        self.addCleanup(firmware.release.set)
        daemon = self._make_firmware_daemon(firmware)
        bridge = self._make_bridge(daemon)

        self.assertIs(bridge.flash_firmware("/tmp/fw.uf2", "")["ok"], True)
        self.assertTrue(firmware.started.wait(2.0))
        firmware.release.set()
        self.assertTrue(
            self._wait_until(
                lambda: bridge.get_firmware_status()["running"] is False
            )
        )

        failed = bridge.get_firmware_status()
        self.assertEqual(failed["phase"], "error")
        self.assertIn("不支持", failed["error"])
        self.assertEqual(failed["message"], "升级失败")

        firmware.flash_error = None
        firmware.started.clear()
        firmware.release.clear()
        self.assertIs(bridge.flash_firmware("/tmp/fw.uf2", "")["ok"], True)
        self.assertTrue(firmware.started.wait(2.0))
        firmware.release.set()
        self.assertTrue(
            self._wait_until(
                lambda: bridge.get_firmware_status()["running"] is False
            )
        )
        self.assertEqual(bridge.get_firmware_status()["phase"], "done")

    def test_firmware_flash_validates_path_and_uses_default(self) -> None:
        """空路径回退到默认构建产物；默认也不存在时返回 uf2_missing。"""
        firmware = _FakeFirmware()
        self.addCleanup(firmware.release.set)
        daemon = self._make_firmware_daemon(firmware)
        bridge = self._make_bridge(daemon)

        result = bridge.flash_firmware("", "")
        self.assertIs(result["ok"], True)
        self.assertTrue(firmware.started.wait(2.0))
        self.assertEqual(firmware.flash_calls[0][0], firmware.default_path)
        firmware.release.set()
        self.assertTrue(
            self._wait_until(
                lambda: bridge.get_firmware_status()["running"] is False
            )
        )

        firmware.default_path = ""
        missing = bridge.flash_firmware("", "")
        self.assertEqual(missing["err"], "uf2_missing")
        self.assertIs(missing["ok"], False)

        bad_type = bridge.flash_firmware(123, "")
        self.assertEqual(bad_type["err"], "bad_type")
        bad_port = bridge.flash_firmware("/tmp/fw.uf2", 5)
        self.assertEqual(bad_port["err"], "bad_type")

    def test_pick_firmware_file_uses_webview_dialog(self) -> None:
        """pywebview 可用时弹出文件对话框并返回所选路径。"""
        window = Mock()
        window.create_file_dialog.return_value = ["/tmp/fw.uf2"]
        fake_webview = SimpleNamespace(windows=[window], OPEN_DIALOG=10)

        with patch.object(companion_app, "webview", fake_webview):
            result = companion_app.WebUiBridge(Mock()).pick_firmware_file()

        self.assertEqual(result, {"ok": True, "path": "/tmp/fw.uf2"})
        args, kwargs = window.create_file_dialog.call_args
        self.assertEqual(args[0], 10)
        self.assertIs(kwargs["allow_multiple"], False)
        self.assertIn("*.uf2", kwargs["file_types"][0])

    def test_pick_firmware_file_reports_unsupported_environment(self) -> None:
        """没有 pywebview 或窗口时返回 unsupported，便于浏览器模式提示。"""
        with patch.object(companion_app, "webview", None):
            self.assertEqual(
                companion_app.WebUiBridge(Mock()).pick_firmware_file(),
                {"ok": False, "unsupported": True},
            )

        with patch.object(
            companion_app,
            "webview",
            SimpleNamespace(windows=[], OPEN_DIALOG=10),
        ):
            self.assertEqual(
                companion_app.WebUiBridge(Mock()).pick_firmware_file(),
                {"ok": False, "unsupported": True},
            )

        window = Mock()
        window.create_file_dialog.return_value = None
        with patch.object(
            companion_app,
            "webview",
            SimpleNamespace(windows=[window], OPEN_DIALOG=10),
        ):
            self.assertEqual(
                companion_app.WebUiBridge(Mock()).pick_firmware_file(),
                {"ok": True, "path": ""},
            )


if __name__ == "__main__":
    unittest.main()
