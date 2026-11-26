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
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from companion import app as companion_app
from companion import tray as companion_tray
from companion.device_link import DeviceStatus
from companion.ipc import IpcClient
from companion.settings import AppSettings, CitySetting

# 合法主题编号范围，与固件和设置模块保持一致。
VALID_THEMES = (0, 1, 2, 3, 4)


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

        themed = bridge.set_theme(3)
        self.assertEqual(themed, {"ok": True, "theme": 3})
        self.assertEqual(self.device.theme_history, [3])

        paused = bridge.set_paused(True)
        self.assertEqual(paused, {"ok": True, "paused": True})
        self.assertIs(self.metrics.paused, True)

        weather = bridge.test_weather()
        self.assertIs(weather["ok"], True)
        self.assertEqual(self.weather.triggered, 1)

        final_state = bridge.get_state()
        self.assertEqual(final_state["settings"]["theme"], 3)
        self.assertIs(final_state["settings"]["pause"], True)

    def test_theme_send_oserror_and_prv_err_payload_handling(self) -> None:
        """主题下发 OSError 仍保存；SoftAP 错误码被映射为业务错误。"""
        self.device.send_theme_error = OSError("device offline")
        daemon = self._make_daemon()
        bridge = self._make_bridge(daemon)

        themed = bridge.set_theme(2)
        self.assertEqual(themed, {"ok": True, "theme": 2})
        self.assertEqual(daemon.settings.theme, 2)
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["theme"], 2)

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

        for bad_theme in (99, True, "bad"):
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


if __name__ == "__main__":
    unittest.main()
