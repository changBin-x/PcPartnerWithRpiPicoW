"""电脑桌面伴侣设置持久化与开机自启动适配的单元测试。

覆盖三类场景：
1. 默认值生成与 JSON 保存/读取的往返一致性；
2. 非法取值（越界、布尔冒充整数、NaN/Inf、损坏文件）的安全回退；
3. 通过适配器协议实现开机自启动的开关（Windows 注册表 / Linux XDG 目录，用假实现替代真实系统）。
"""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from companion import AUTOSTART_VALUE_NAME
from companion import settings as companion_settings
from companion.settings import (
    ALLOWED_REFRESH_SECONDS,
    ALLOWED_WX_MINUTES,
    AppSettings,
    CitySetting,
    get_autostart,
    load_settings,
    save_settings,
    set_autostart,
)


class FakeRegistry:
    """注册表适配器的内存假实现，用于在不触碰真实注册表的情况下验证协议。"""

    def __init__(self):
        """初始化空的值表。"""
        self.values = {}

    def get(self, value_name):
        """返回指定键的值，不存在时返回 None。"""
        return self.values.get(value_name)

    def set(self, value_name, value):
        """写入指定键的字符串值。"""
        self.values[value_name] = value

    def delete(self, value_name):
        """删除指定键，不存在时静默忽略。"""
        self.values.pop(value_name, None)


class CompanionSettingsTests(unittest.TestCase):
    """验证 AppSettings 的默认值、校验回退、持久化与自启动适配。"""

    def setUp(self):
        """为每个用例创建独立的临时目录，避免测试之间互相污染。"""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.settings_path = self.tmp_path / "settings.json"

    def test_defaults_and_round_trip(self):
        """缺省文件时返回安全默认值，保存后可原样读回且不写入废弃字段。"""
        settings = load_settings(self.settings_path)

        self.assertEqual(settings.refresh_s, 1.0)
        self.assertEqual(settings.wx_min, 30)
        self.assertEqual(settings.theme, 0)
        self.assertEqual(settings.nic, "auto")
        self.assertIs(settings.autostart, True)
        self.assertIs(settings.pause, False)
        self.assertIs(settings.setup_done, False)
        self.assertTrue(settings.installed_at)
        self.assertFalse(hasattr(settings, "amap_key_opt"))

        updated = replace(settings, nic="WLAN", theme=0)
        written_path = save_settings(updated, self.settings_path)

        self.assertEqual(written_path, self.settings_path)
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertNotIn("amap_key_opt", raw)
        self.assertEqual(raw["nic"], "WLAN")
        self.assertEqual(load_settings(self.settings_path), updated)
        # 原子保存不应残留任何临时文件。
        self.assertEqual(list(self.tmp_path.glob("*.tmp")), [])

    def test_invalid_values_clamp_to_safe_defaults(self):
        """越界、类型冒充与 NaN/Inf 全部回退默认值，损坏 JSON 也不抛异常。"""
        invalid_payload = {
            "autostart": "yes",
            "theme": 99,
            "refresh_s": 5.0,
            "wx_min": 7,
            "nic": "   ",
            "pause": 1,
            "setup_done": "no",
            "installed_at": "   ",
            "city": {"p": "", "c": "扬州", "lat": 999, "lon": 119.0},
        }
        self.settings_path.write_text(
            json.dumps(invalid_payload, ensure_ascii=False), encoding="utf-8"
        )
        settings = load_settings(self.settings_path)

        self.assertEqual(settings.theme, 0)
        self.assertEqual(settings.refresh_s, 1.0)
        self.assertEqual(settings.wx_min, 30)
        self.assertEqual(settings.nic, "auto")
        self.assertEqual(settings.city.p, "北京市")
        self.assertEqual(settings.city, CitySetting())
        self.assertIs(settings.autostart, True)
        self.assertIs(settings.pause, False)
        self.assertIs(settings.setup_done, False)
        self.assertTrue(settings.installed_at)

        # 布尔值在 Python 中是 int 的子类，必须显式拒绝，不能当成合法数值。
        bool_payload = {"theme": True, "refresh_s": True, "wx_min": False}
        self.settings_path.write_text(
            json.dumps(bool_payload, ensure_ascii=False), encoding="utf-8"
        )
        bool_settings = load_settings(self.settings_path)
        self.assertEqual(bool_settings.theme, 0)
        self.assertEqual(bool_settings.refresh_s, 1.0)
        self.assertEqual(bool_settings.wx_min, 30)

        # Python 的 json 模块默认允许 NaN/Infinity 字面量，读取后必须拦截。
        nan_payload = (
            '{"city": {"p": "北京市", "c": "北京", '
            '"lat": NaN, "lon": Infinity}}'
        )
        self.settings_path.write_text(nan_payload, encoding="utf-8")
        nan_settings = load_settings(self.settings_path)
        self.assertEqual(nan_settings.city, CitySetting())

        # 损坏的 JSON 文本与非字典根节点都必须安全回退。
        self.settings_path.write_text("{not-json", encoding="utf-8")
        broken = load_settings(self.settings_path)
        self.assertIsInstance(broken, AppSettings)
        self.assertEqual(broken.theme, 0)

        self.settings_path.write_text("[]", encoding="utf-8")
        non_dict = load_settings(self.settings_path)
        self.assertIsInstance(non_dict, AppSettings)
        self.assertEqual(non_dict.theme, 0)
        self.assertEqual(non_dict.city, CitySetting())

        # 允许集合本身也做一次断言，防止未来误改协议常量。
        self.assertEqual(ALLOWED_REFRESH_SECONDS, frozenset((0.5, 1.0, 2.0)))
        self.assertEqual(ALLOWED_WX_MINUTES, frozenset((15, 30, 60)))

    def test_giant_integers_fall_back_without_overflow(self):
        """超大整数转 float 会抛 OverflowError，必须整体回退默认值而非崩溃。"""
        giant = 10**400

        self.settings_path.write_text(
            json.dumps({"refresh_s": giant}), encoding="utf-8"
        )
        refresh_settings = load_settings(self.settings_path)
        self.assertEqual(refresh_settings.refresh_s, 1.0)

        city_payload = {
            "city": {"p": "江苏省", "c": "扬州", "lat": giant, "lon": 119.0}
        }
        self.settings_path.write_text(
            json.dumps(city_payload, ensure_ascii=False), encoding="utf-8"
        )
        city_settings = load_settings(self.settings_path)
        self.assertEqual(city_settings.city, CitySetting())

        lon_payload = {
            "city": {"p": "江苏省", "c": "扬州", "lat": 32.39, "lon": giant}
        }
        self.settings_path.write_text(
            json.dumps(lon_payload, ensure_ascii=False), encoding="utf-8"
        )
        self.assertEqual(load_settings(self.settings_path).city, CitySetting())

    def test_deeply_nested_json_falls_back_to_defaults(self):
        """深层嵌套 JSON 触发 RecursionError 时也必须回退默认值。"""
        self.settings_path.write_text(
            "[" * 10000 + "]" * 10000, encoding="utf-8"
        )
        settings = load_settings(self.settings_path)
        self.assertIsInstance(settings, AppSettings)
        self.assertEqual(settings.theme, 0)
        self.assertEqual(settings.city, CitySetting())
        self.assertTrue(settings.installed_at)

    def test_whitelisted_values_are_accepted(self):
        """白名单内的主题、刷新间隔与天气间隔必须原样保留。"""
        for theme in (0,):
            with self.subTest(theme=theme):
                self.settings_path.write_text(
                    json.dumps({"theme": theme}), encoding="utf-8"
                )
                self.assertEqual(load_settings(self.settings_path).theme, theme)

        for refresh_s in (0.5, 2.0):
            with self.subTest(refresh_s=refresh_s):
                self.settings_path.write_text(
                    json.dumps({"refresh_s": refresh_s}), encoding="utf-8"
                )
                settings = load_settings(self.settings_path)
                self.assertEqual(settings.refresh_s, refresh_s)
                self.assertIsInstance(settings.refresh_s, float)

        for wx_min in (15, 60):
            with self.subTest(wx_min=wx_min):
                self.settings_path.write_text(
                    json.dumps({"wx_min": wx_min}), encoding="utf-8"
                )
                self.assertEqual(load_settings(self.settings_path).wx_min, wx_min)

        # 白名单之外的主题编号必须回退 0，避免界面拿到未定义主题。
        for theme in (-1, 1, 5, 99):
            with self.subTest(out_of_range_theme=theme):
                self.settings_path.write_text(
                    json.dumps({"theme": theme}), encoding="utf-8"
                )
                self.assertEqual(load_settings(self.settings_path).theme, 0)

    def test_save_settings_removes_temp_file_when_replace_fails(self):
        """os.replace 失败时必须删除临时文件，并把 OSError 原样向上抛出。"""
        settings = load_settings(self.settings_path)

        with mock.patch(
            "companion.settings.os.replace", side_effect=OSError("replace failed")
        ):
            with self.assertRaises(OSError):
                save_settings(settings, self.settings_path)

        self.assertEqual(list(self.tmp_path.glob("*.tmp")), [])
        self.assertFalse(self.settings_path.exists())

    def test_autostart_registry_adapter(self):
        """自启动开关只通过注册表适配器读写，值名为固定键且 exe 路径带引号。"""
        registry = FakeRegistry()
        exe_path = str(self.tmp_path / "PcPartner.exe")

        self.assertEqual(AUTOSTART_VALUE_NAME, "PcPartnerDesk")
        self.assertFalse(get_autostart(registry=registry))

        set_autostart(True, exe_path=exe_path, registry=registry)

        self.assertEqual(
            registry.get(AUTOSTART_VALUE_NAME),
            f'"{exe_path}"',
        )
        self.assertTrue(get_autostart(registry=registry))

        set_autostart(False, exe_path=exe_path, registry=registry)

        self.assertIsNone(registry.get(AUTOSTART_VALUE_NAME))
        self.assertFalse(get_autostart(registry=registry))

    def test_default_settings_path_uses_xdg_config_home(self):
        """Linux 下 APPDATA 缺失时使用 XDG 配置目录，保留 Windows 行为。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"APPDATA": "", "XDG_CONFIG_HOME": tmp}
        ):
            expected = (
                Path(tmp) / "PcPartner" / "settings.json"
                if os.name != "nt"
                else Path.home() / "AppData" / "Roaming" / "PcPartner" / "settings.json"
            )
            self.assertEqual(companion_settings.default_settings_path(), expected)

    def test_xdg_autostart_adapter_round_trip(self):
        """Linux 自启动写入 XDG desktop 文件并可完整删除。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": tmp}
        ):
            adapter = companion_settings._XdgAutostartAdapter()
            command = "/usr/bin/python3 -m companion.app"

            self.assertFalse(get_autostart(registry=adapter))
            adapter.set(AUTOSTART_VALUE_NAME, command)

            target = (
                Path(tmp) / "autostart" / f"{AUTOSTART_VALUE_NAME}.desktop"
            )
            self.assertTrue(target.is_file())
            self.assertIn(f"Exec={command}", target.read_text(encoding="utf-8"))
            self.assertTrue(get_autostart(registry=adapter))

            adapter.delete(AUTOSTART_VALUE_NAME)
            self.assertFalse(target.exists())
            self.assertFalse(get_autostart(registry=adapter))


if __name__ == "__main__":
    unittest.main()
