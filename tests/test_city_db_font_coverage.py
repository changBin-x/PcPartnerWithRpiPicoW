"""校验离线城市库的完整性，以及固件字库对城市名的覆盖情况。"""

import json
import struct
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CITIES_JSON = REPO_ROOT / "companion" / "data" / "cities.json"
FONT_BIN = REPO_ROOT / "pico_freertos_firmware" / "assets" / "font_cn.bin"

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


if __name__ == "__main__":
    unittest.main()
