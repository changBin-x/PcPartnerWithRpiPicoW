"""电脑桌面伴侣设置持久化与开机自启动适配的单元测试。

覆盖三类场景：
1. 默认值生成与 JSON 保存/读取的往返一致性；
2. 非法取值（越界、布尔冒充整数、NaN/Inf、损坏文件）的安全回退；
3. 通过注册表适配器协议实现开机自启动的开关（用内存假实现替代真实注册表）。
"""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from companion import AUTOSTART_VALUE_NAME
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

        updated = replace(settings, nic="WLAN")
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


if __name__ == "__main__":
    unittest.main()
