"""校验离线城市库的完整性，以及固件字库对城市名的覆盖情况。"""

import json
import struct
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CITIES_JSON = REPO_ROOT / "companion" / "data" / "cities.json"
FONT_BIN = REPO_ROOT / "pico_freertos_firmware" / "assets" / "font_cn.bin"
FONT_CHARSET_TXT = REPO_ROOT / "companion" / "data" / "font_charset.txt"

# 屏上会出现的中文文案：配网页、状态提示与锁定提示。
UI_STRINGS = (
    "桌面伴侣",
    "等待连接热点或 USB",
    "配对码错 5 次 已锁定",
    "正在尝试连接 Wi-Fi...",
    "配对码错误 请重试",
    "天气暂不可用",
    "长按按键 3 秒重新进入",
)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.gen_city_db import build_city_db  # noqa: E402  需先补齐 sys.path


def read_font_charset(path: Path) -> set[str]:
    """从 FNT2 二进制字库中读取内嵌的 UTF-8 汉字字符集。

    Args:
        path: FNT2 字库文件路径。

    Returns:
        字库覆盖的汉字集合。

    Raises:
        AssertionError: 文件头长度不足、magic/version 不匹配，或头部记录的偏移与
            总长度越界、字符区实际内容短于声明的汉字数。
    """
    data = path.read_bytes()
    if len(data) < 24:
        raise AssertionError(f"字库文件过短，无法容纳 24 字节头部: {len(data)}")
    magic, version, _tiers, cjk_count, _tiers_off, charset_off, _data_off, total = (
        struct.unpack("<4sBBHIIII", data[:24])
    )
    if magic != b"FNT2" or version != 1:
        raise AssertionError("无效的 FNT2 字库头")
    if charset_off >= len(data):
        raise AssertionError(f"字符集偏移越界: {charset_off} >= {len(data)}")
    if total > len(data):
        raise AssertionError(f"头部声明总长度超出实际文件: {total} > {len(data)}")
    raw = data[charset_off:].split(b"\x00", 1)[0].decode("utf-8")
    if len(raw) < cjk_count:
        raise AssertionError(f"字符集条目数不足: {len(raw)} < {cjk_count}")
    return set(raw[:cjk_count])


def read_charset_text(path: Path) -> set[str]:
    """读取生成脚本导出的字符集清单（companion/data/font_charset.txt）。

    Args:
        path: 字符集文本路径，内容是一串不含分隔符的汉字。

    Returns:
        清单中的汉字集合。

    Raises:
        AssertionError: 文件不存在或内容为空。
    """
    if not path.exists():
        raise AssertionError(f"缺少字符集清单: {path}")
    text = path.read_text(encoding="utf-8")
    if not text:
        raise AssertionError(f"字符集清单为空: {path}")
    return set(text)


class CityDbTests(unittest.TestCase):
    """校验离线城市库的字段结构、坐标范围与字库覆盖。"""

    def test_cities_json_has_all_provinces_and_prefectures(self):
        self.assertTrue(CITIES_JSON.exists(), "缺少 companion/data/cities.json")
        payload = json.loads(CITIES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(
            payload,
            build_city_db(),
            "cities.json 与 tools/gen_city_db.py 的生成结果不一致，请重跑生成脚本",
        )
        self.assertEqual(payload.get("version"), 1)

        provinces = payload["provinces"]
        self.assertEqual(len(provinces), 34)

        province_names = [prov["p"] for prov in provinces]
        self.assertEqual(
            len(province_names), len(set(province_names)), "省级单位全称 p 存在重复"
        )

        total_cities = 0
        for prov in provinces:
            self.assertTrue(prov["p"].strip(), "省级单位全称 p 为空")
            self.assertTrue(prov["short"].strip(), "省级单位简称 short 为空")
            city_names = [city["c"] for city in prov["cities"]]
            self.assertEqual(
                len(city_names),
                len(set(city_names)),
                f"{prov['p']} 内城市简称 c 存在重复",
            )
            for city in prov["cities"]:
                self.assertTrue(city["c"].strip(), f"{prov['p']} 内城市简称 c 为空")
                self.assertTrue(city["full"].strip(), f"{prov['p']} 内城市全称 full 为空")
                for key, low, high in (("lat", 3.0, 54.0), ("lon", 73.0, 136.0)):
                    value = city[key]
                    self.assertIsInstance(value, (int, float), f"{city['full']}.{key} 不是数值")
                    self.assertNotIsInstance(value, bool, f"{city['full']}.{key} 不能是布尔值")
                    self.assertGreaterEqual(value, low, f"{city['full']}.{key} 小于 {low}")
                    self.assertLessEqual(value, high, f"{city['full']}.{key} 大于 {high}")
            total_cities += len(prov["cities"])

        self.assertEqual(total_cities, 353, "城市总数应为 353")

    def test_sample_rare_prefecture_cities_covered_by_font(self):
        charset = read_font_charset(FONT_BIN)
        self.assertTrue(charset, "字库字符集为空")
        for word in ("扬州", "株洲", "邯郸", "蚌埠", "吕梁", "衢州", "亳州", "濮阳", "日喀则"):
            for ch in word:
                self.assertIn(ch, charset, f"字库缺少汉字: {ch} ({word})")

    def test_all_cities_and_provision_strings_covered_by_font(self):
        """字库必须覆盖全部城市简称、配网/天气词表与屏内中文字面量。

        生成脚本的 PROVISION_CJK / WEATHER_EXTRA_CJK 与字符集清单、二进制字库
        三者必须一致；任何一处漏字都会让屏上出现 '?' 或空格。
        """
        from tools.build_font_multi import PROVISION_CJK, WEATHER_EXTRA_CJK

        payload = json.loads(CITIES_JSON.read_text(encoding="utf-8"))
        required = set(PROVISION_CJK) | set(WEATHER_EXTRA_CJK)
        for prov in payload["provinces"]:
            required.update(prov["short"])
            for city in prov["cities"]:
                required.update(city["c"])
        for text in UI_STRINGS:
            required.update(text)
        # 只有非 ASCII 字符落在中文字块里。
        required = {ch for ch in required if ord(ch) >= 128}

        embedded = read_font_charset(FONT_BIN)
        manifest = read_charset_text(FONT_CHARSET_TXT)
        self.assertEqual(
            manifest,
            embedded,
            "font_charset.txt 与 font_cn.bin 内嵌字符集不一致，请重新生成字库",
        )
        missing = "".join(sorted(required - embedded))
        self.assertFalse(
            missing,
            f"字库缺少 {len(missing)} 个汉字: {missing}（城市库/配网词表/屏内文案）",
        )


if __name__ == "__main__":
    unittest.main()
