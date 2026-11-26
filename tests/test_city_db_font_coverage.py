"""校验离线城市库的完整性，以及固件字库对城市名的覆盖情况。"""

import json
import struct
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CITIES_JSON = REPO_ROOT / "companion" / "data" / "cities.json"
FONT_BIN = REPO_ROOT / "pico_freertos_firmware" / "assets" / "font_cn.bin"


def read_font_charset(path: Path) -> set[str]:
    """从 FNT2 二进制字库中读取内嵌的 UTF-8 汉字字符集。

    Args:
        path: FNT2 字库文件路径。

    Returns:
        字库覆盖的汉字集合。

    Raises:
        AssertionError: 文件头不是合法的 FNT2 version 1 格式。
    """
    data = path.read_bytes()
    magic, version, _tiers, cjk_count, _tiers_off, charset_off, _data_off, _total = (
        struct.unpack("<4sBBHIIII", data[:24])
    )
    if magic != b"FNT2" or version != 1:
        raise AssertionError("无效的 FNT2 字库头")
    raw = data[charset_off:].split(b"\x00", 1)[0].decode("utf-8")
    return set(raw[:cjk_count])


class CityDbTests(unittest.TestCase):
    """校验离线城市库的字段结构、坐标范围与字库覆盖。"""

    def test_cities_json_has_all_provinces_and_prefectures(self):
        self.assertTrue(CITIES_JSON.exists(), "缺少 companion/data/cities.json")
        payload = json.loads(CITIES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(payload.get("version"), 1)
        provinces = payload["provinces"]
        self.assertEqual(len(provinces), 34)
        total_cities = sum(len(item["cities"]) for item in provinces)
        self.assertGreaterEqual(total_cities, 353)
        for prov in provinces:
            self.assertTrue(prov["p"])
            self.assertTrue(prov["short"])
            for city in prov["cities"]:
                self.assertTrue(city["c"])
                self.assertTrue(city["full"])
                self.assertGreaterEqual(city["lat"], 3.0)
                self.assertLessEqual(city["lat"], 54.0)
                self.assertGreaterEqual(city["lon"], 73.0)
                self.assertLessEqual(city["lon"], 136.0)

    def test_sample_rare_prefecture_cities_covered_by_font(self):
        charset = read_font_charset(FONT_BIN)
        for word in ("扬州", "株洲", "邯郸", "蚌埠", "吕梁", "衢州", "亳州", "濮阳", "日喀则"):
            for ch in word:
                self.assertIn(ch, charset, f"字库缺少汉字: {ch} ({word})")


if __name__ == "__main__":
    unittest.main()
