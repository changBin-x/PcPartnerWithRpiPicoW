"""单元测试：离线城市库、WMO 词条、字库校验与 Open-Meteo 天气服务。

覆盖范围：

* ``companion.city_db``：省市查询、经纬度、缺失与损坏数据的边界行为。
* ``companion.weather``：WMO 码翻译、字库回退、响应解析、HTTPS 约束，
  以及 ``WeatherService`` 的失败退避、错误记录、立即唤醒与干净停止。
"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from companion.city_db import CityEntry, load_city_database, resource_path
from companion.weather import (
    BACKOFF_SECONDS,
    WMO_WEATHER_MAP,
    WeatherClient,
    WeatherService,
    WeatherSnapshot,
    _default_fetcher,
    _text_covered,
    load_font_charset,
    resolve_display_city,
    translate_wmo,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CITY_JSON = REPO_ROOT / "companion" / "data" / "cities.json"
FONT_BIN = REPO_ROOT / "pico_freertos_firmware" / "assets" / "font_cn.bin"
FONT_TXT = REPO_ROOT / "companion" / "data" / "font_charset.txt"
MAX_RESPONSE_BYTES = 65536


def _yangzhou_entry():
    """构造测试用的扬州城市条目。

    Returns:
        与 ``cities.json`` 中江苏省扬州市一致的 ``CityEntry``。
    """
    return CityEntry(
        p="江苏省",
        p_short="江苏",
        c="扬州",
        full="扬州市",
        lat=32.3942,
        lon=119.4129,
    )


def _snapshot():
    """构造测试用的天气快照。

    Returns:
        固定时间戳的 ``WeatherSnapshot``，便于比较。
    """
    return WeatherSnapshot(
        city="扬州",
        weather="雾",
        temperature=9.4,
        wmo_code=45,
        compat_code=45,
        ts=1700000000,
    )


def _wait_until(predicate, timeout=2.0):
    """轮询等待条件成立，避免依赖固定睡眠时长。

    Args:
        predicate: 无参可调用对象，返回 ``True`` 表示条件成立。
        timeout: 最长等待秒数。

    Returns:
        条件在超时前成立返回 ``True``，否则返回最后一次判断结果。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _StubWeatherClient:
    """可注入错误与快照的天气客户端替身。"""

    def __init__(self):
        """初始化空调用记录与默认可返回快照。"""
        self._lock = threading.Lock()
        self.calls = []
        self.error = None
        self.snapshot = _snapshot()

    def fetch(self, entry):
        """记录调用并按当前配置返回快照或抛出异常。

        Args:
            entry: 请求天气的城市条目。

        Returns:
            预设的 ``WeatherSnapshot``。

        Raises:
            Exception: 当 ``error`` 非空时原样抛出，供服务退避逻辑处理。
        """
        with self._lock:
            self.calls.append(entry)
            error = self.error
            snapshot = self.snapshot
        if error is not None:
            raise error
        return snapshot


class _FakeHttpResponse:
    """``urlopen`` 返回值的最小替身，支持上下文管理与限量读取。"""

    def __init__(self, status=200, body=b"{}"):
        """保存伪造的状态码与响应体。

        Args:
            status: HTTP 状态码。
            body: 响应体字节串。
        """
        self.status = status
        self._body = body

    def read(self, size=-1):
        """按 ``size`` 截断读取响应体。

        Args:
            size: 最多读取的字节数；负数表示全部读取。

        Returns:
            响应体字节串。
        """
        if size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        """进入上下文时返回自身。"""
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """退出上下文时不抑制异常。"""
        return False


class CityDatabaseTests(unittest.TestCase):
    """校验离线城市库的查询接口与数据边界。"""

    def test_city_db_lookup_and_provinces(self):
        """省份、城市与经纬度必须与随包数据集一致。"""
        database = load_city_database()
        self.assertIn("江苏省", database.list_provinces())
        self.assertEqual(len(database.list_provinces()), 34)
        self.assertEqual(database.province_short_name("江苏省"), "江苏")
        self.assertIn("扬州", database.list_cities("江苏省"))

        entry = database.find_city("江苏省", "扬州")
        self.assertIsInstance(entry, CityEntry)
        self.assertEqual(entry.p, "江苏省")
        self.assertEqual(entry.p_short, "江苏")
        self.assertEqual(entry.c, "扬州")
        self.assertEqual(entry.full, "扬州市")
        self.assertAlmostEqual(entry.lat, 32.3942, places=4)
        self.assertAlmostEqual(entry.lon, 119.4129, places=4)

    def test_unknown_province_or_city_raises_key_error(self):
        """查询不存在的省份或城市时抛出 ``KeyError``。"""
        database = load_city_database()
        with self.assertRaises(KeyError):
            database.province_short_name("火星省")
        with self.assertRaises(KeyError):
            database.list_cities("火星省")
        with self.assertRaises(KeyError):
            database.find_city("江苏省", "不存在市")

    def test_resource_path_resolves_packaged_asset(self):
        """未打包运行时资源根目录应为仓库根目录。"""
        self.assertEqual(
            resource_path("companion/data/cities.json").resolve(),
            CITY_JSON.resolve(),
        )

    def test_malformed_city_json_raises_value_error(self):
        """布尔纬度等非法字段必须在加载边界被拒绝。"""
        payload = {
            "version": 1,
            "provinces": [
                {
                    "p": "江苏省",
                    "short": "江苏",
                    "cities": [
                        {
                            "c": "扬州",
                            "full": "扬州市",
                            "lat": True,
                            "lon": 119.4129,
                        }
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "cities.json"
            path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                load_city_database(path)

    def test_missing_city_json_raises_os_error(self):
        """城市库文件缺失时保留底层 ``OSError``，便于上层提示。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(OSError):
                load_city_database(Path(temp_dir) / "missing.json")


class WmoTranslationTests(unittest.TestCase):
    """校验 WMO 天气码到中文词条的映射。"""

    def test_wmo_translation_and_fallback(self):
        """已知码返回原码，未知码回退“未知/99”。"""
        self.assertEqual(translate_wmo(45), ("雾", 45))
        self.assertEqual(translate_wmo(999), ("未知", 99))
        self.assertEqual(translate_wmo(-1), ("未知", 99))

    def test_wmo_translation_rejects_non_integer(self):
        """非整数（含布尔值）属于调用方违约，直接抛 ``ValueError``。"""
        for value in (45.0, "45", None, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                translate_wmo(value)

    def test_wmo_map_covers_all_codes_and_font(self):
        """映射必须覆盖规划中的 28 个码，且词条全部可由字库渲染。"""
        expected = {
            0,
            1,
            2,
            3,
            45,
            48,
            51,
            53,
            55,
            56,
            57,
            61,
            63,
            65,
            66,
            67,
            71,
            73,
            75,
            77,
            80,
            81,
            82,
            85,
            86,
            95,
            96,
            99,
        }
        self.assertEqual(set(WMO_WEATHER_MAP), expected)
        charset = load_font_charset()
        self.assertTrue(charset)
        for code, term in WMO_WEATHER_MAP.items():
            with self.subTest(code=code, term=term):
                self.assertTrue(
                    _text_covered(term, charset),
                    f"字库缺少 WMO {code} 词条“{term}”中的字符",
                )


class FontCharsetTests(unittest.TestCase):
    """校验字库字符集读取、覆盖判断与城市名回退。"""

    def test_font_charset_validator_falls_back_to_province_short_name(self):
        """城市字缺字时退到省简称，省市都缺时退到“中国”。"""
        partial = set("江苏晴未知中国")
        self.assertEqual(resolve_display_city("扬州", "江苏", partial), "江苏")
        self.assertEqual(resolve_display_city("扬州", "江苏", load_font_charset()), "扬州")
        self.assertEqual(
            resolve_display_city("扬州", "江苏", set("晴未知中国")), "中国"
        )
        self.assertEqual(resolve_display_city("", "", set("中国")), "中国")

    def test_text_covered_boundaries(self):
        """空文本不可见；空字符集按资源缺失降级；控制字符不算覆盖。"""
        self.assertFalse(_text_covered("", set()))
        self.assertTrue(_text_covered("扬州", set()))
        self.assertTrue(_text_covered("CPU 0", set()))
        self.assertFalse(_text_covered("扬\n", {"扬"}))
        self.assertFalse(_text_covered("扬州", {"扬"}))
        self.assertTrue(_text_covered("扬州", {"扬", "州"}))

    def test_load_font_charset_reads_binary_asset(self):
        """真实 FNT2 字库应解析出扬州、雾等必需汉字。"""
        self.assertTrue(FONT_BIN.exists(), f"缺少字库文件: {FONT_BIN}")
        charset = load_font_charset(bin_path=FONT_BIN, txt_path=FONT_TXT)
        for char in "扬州雾晴未知中国":
            self.assertIn(char, charset)

    def test_load_font_charset_falls_back_to_text_manifest(self):
        """二进制字库缺失时读取文本清单。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "font_charset.txt"
            text_path.write_text("江苏晴", encoding="utf-8")
            charset = load_font_charset(
                bin_path=Path(temp_dir) / "missing.bin",
                txt_path=text_path,
            )
            self.assertEqual(charset, set("江苏晴"))

    def test_load_font_charset_handles_missing_and_broken_assets(self):
        """两份资产都缺失或二进制损坏时安全降级为空集合。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            missing_bin = Path(temp_dir) / "missing.bin"
            missing_txt = Path(temp_dir) / "missing.txt"
            self.assertEqual(
                load_font_charset(bin_path=missing_bin, txt_path=missing_txt),
                set(),
            )

            broken_bin = Path(temp_dir) / "font_cn.bin"
            broken_bin.write_bytes(b"FNT2")
            self.assertEqual(
                load_font_charset(bin_path=broken_bin, txt_path=missing_txt),
                set(),
            )


class OpenMeteoClientTests(unittest.TestCase):
    """校验 Open-Meteo 响应解析、输入边界与 HTTPS 读取器。"""

    @staticmethod
    def _client(payload, urls=None):
        """构造注入了固定响应与时钟的客户端。

        Args:
            payload: 伪造的响应体字节串。
            urls: 可选的列表，用于记录请求 URL 与超时。

        Returns:
            字符集完整、时钟固定的 ``WeatherClient``。
        """

        def fetcher(url, timeout):
            if urls is not None:
                urls.append((url, timeout))
            return payload

        return WeatherClient(
            charset=set("江苏扬州晴雾未知中国强间多云阴毛毛冻雨小中大阵雪雷伴有冰雹"),
            fetcher=fetcher,
            timeout=3.0,
            clock=lambda: 1700000000,
        )

    def test_open_meteo_parse_and_backoff_table(self):
        """标准响应解析为快照，退避表与规划一致。"""
        self.assertEqual(BACKOFF_SECONDS, (60, 300, 900, 1800))
        payload = b'{"current": {"temperature_2m": 9.4, "weather_code": 45}}'
        urls = []
        snapshot = self._client(payload, urls).fetch(_yangzhou_entry())

        self.assertEqual(snapshot, _snapshot())
        self.assertEqual(snapshot.ts, 1700000000)
        self.assertEqual(len(urls), 1)
        url, timeout = urls[0]
        self.assertEqual(timeout, 3.0)
        self.assertEqual(
            url,
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=32.3942&longitude=119.4129"
            "&current=temperature_2m,weather_code"
            "&timezone=Asia%2FShanghai",
        )

    def test_nan_and_inf_temperature_rejected(self):
        """NaN、±Inf 与溢出为 Inf 的数值都必须拒绝。"""
        for literal in ("NaN", "Infinity", "-Infinity", "1e400", "-1e400"):
            payload = (
                '{"current": {"temperature_2m": %s, "weather_code": 45}}' % literal
            ).encode("utf-8")
            with self.subTest(literal=literal), self.assertRaises(ValueError):
                self._client(payload).fetch(_yangzhou_entry())

    def test_temperature_range_and_type_rejected(self):
        """超出固件温度区间或类型错误的温度必须拒绝。"""
        for literal in ("70.1", "-80.1", '"9.4"', "true", "null"):
            payload = (
                '{"current": {"temperature_2m": %s, "weather_code": 45}}' % literal
            ).encode("utf-8")
            with self.subTest(literal=literal), self.assertRaises(ValueError):
                self._client(payload).fetch(_yangzhou_entry())

    def test_invalid_payload_shapes_raise_value_error(self):
        """缺失 current、缺失字段与非法 JSON 都干净地抛 ``ValueError``。"""
        payloads = (
            b"{}",
            b'{"current": []}',
            b'{"current": {"temperature_2m": 9.4}}',
            b'{"current": {"weather_code": 45}}',
            b'{"current": {"temperature_2m": 9.4, "weather_code": "45"}}',
            b'{"current": {"temperature_2m": 9.4, "weather_code": true}}',
            b"not json",
            b"\xff\xfe",
        )
        for payload in payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self._client(payload).fetch(_yangzhou_entry())

    def test_unknown_wmo_code_maps_to_compat_99(self):
        """未收录的 WMO 码保留原码并映射为“未知/99”。"""
        payload = b'{"current": {"temperature_2m": 9.4, "weather_code": 999}}'
        snapshot = self._client(payload).fetch(_yangzhou_entry())
        self.assertEqual(snapshot.weather, "未知")
        self.assertEqual(snapshot.wmo_code, 999)
        self.assertEqual(snapshot.compat_code, 99)

    def test_client_falls_back_when_city_characters_are_missing(self):
        """字库缺城市字时快照城市名退到省简称。"""
        payload = b'{"current": {"temperature_2m": 9.4, "weather_code": 45}}'
        client = WeatherClient(
            charset=set("江苏晴雾未知中国"),
            fetcher=lambda url, timeout: payload,
            clock=lambda: 1700000000,
        )
        snapshot = client.fetch(_yangzhou_entry())
        self.assertEqual(snapshot.city, "江苏")

    def test_default_fetcher_rejects_non_https(self):
        """读取器在发起网络请求前拒绝明文 HTTP。"""
        for url in ("http://api.open-meteo.com/v1/forecast", "ftp://example.com"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                _default_fetcher(url, 1.0)

    def test_default_fetcher_rejects_non_200_and_oversize(self):
        """非 200 状态与超过 64 KiB 的响应都必须拒绝。"""
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(status=500, body=b"{}"),
        ):
            with self.assertRaises(ValueError):
                _default_fetcher("https://api.open-meteo.com/v1/forecast", 1.0)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(
                status=200, body=b"x" * (MAX_RESPONSE_BYTES + 1)
            ),
        ):
            with self.assertRaises(ValueError):
                _default_fetcher("https://api.open-meteo.com/v1/forecast", 1.0)

    def test_default_fetcher_passes_tls_context_and_returns_body(self):
        """正常响应返回原始字节，并向 ``urlopen`` 传入 TLS 上下文与超时。"""
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(status=200, body=b'{"ok": true}'),
        ) as opener:
            body = _default_fetcher("https://api.open-meteo.com/v1/forecast", 2.5)
        self.assertEqual(body, b'{"ok": true}')
        _args, kwargs = opener.call_args
        self.assertEqual(kwargs["timeout"], 2.5)
        self.assertIsNotNone(kwargs["context"])


class WeatherServiceTests(unittest.TestCase):
    """校验后台天气服务的退避、唤醒与停止行为。"""

    def test_backoff_last_error_and_immediate_wakeup(self):
        """失败后记录错误并进入 60 秒退避，``configure`` 立即唤醒。"""
        client = _StubWeatherClient()
        client.error = OSError("网络不可达")
        service = WeatherService(client=client)
        service.configure(entry=_yangzhou_entry(), wx_min=15)
        self.assertIsNone(service.latest)
        self.assertIsNone(service.last_error)

        service.start()
        try:
            self.assertTrue(
                _wait_until(lambda: service.last_error is not None),
                "服务未在 2 秒内记录失败原因",
            )
            self.assertIn("网络不可达", service.last_error)
            self.assertIsNone(service.latest)
            time.sleep(0.15)
            self.assertEqual(
                len(client.calls),
                1,
                "失败后应进入 60 秒退避，不应连续重试",
            )

            client.error = None
            signaled = threading.Event()
            observed = []

            def on_weather(snapshot):
                # 回调内再次读取 latest：若回调运行在锁内，这里会死锁。
                observed.append(service.latest)
                signaled.set()

            service.configure(
                entry=_yangzhou_entry(), wx_min=15, on_weather=on_weather
            )
            self.assertTrue(signaled.wait(2.0), "configure 应立即唤醒等待中的服务")
            self.assertEqual(service.latest, client.snapshot)
            self.assertIsNone(service.last_error)
            self.assertEqual(observed, [client.snapshot])
        finally:
            service.stop()

        self.assertIsNotNone(service._thread)
        self.assertFalse(service._thread.is_alive(), "stop 后后台线程必须退出")
        service.stop()  # 重复停止应幂等。

    def test_service_start_stop_without_configuration(self):
        """未配置城市时线程应安静等待，``stop`` 能干净唤醒退出。"""
        service = WeatherService(client=_StubWeatherClient())
        service.start()
        service.stop()
        self.assertIsNotNone(service._thread)
        self.assertFalse(service._thread.is_alive())
        self.assertIsNone(service.latest)
        self.assertIsNone(service.last_error)

    def test_configure_rejects_invalid_interval(self):
        """刷新间隔必须是正整数分钟，布尔值不算整数。"""
        service = WeatherService(client=_StubWeatherClient())
        for value in (0, -1, 1.5, True, "30"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service.configure(entry=_yangzhou_entry(), wx_min=value)


if __name__ == "__main__":
    unittest.main()
