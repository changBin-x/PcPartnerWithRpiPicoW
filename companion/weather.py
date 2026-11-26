"""Open-Meteo 免 Key 天气：WMO 词条、字库校验与后台刷新服务。

数据流分三层：

* :class:`WeatherClient` 负责一次 HTTPS 抓取与响应校验，把 JSON 变成
  不可变的 :class:`WeatherSnapshot`；网络与解析错误向上抛出，不在内部吞掉。
* :func:`translate_wmo` 把 WMO 天气码翻译成屏幕可显示的中文词条；
  :func:`resolve_display_city` 用固件字库字符集挑选城市名，避免屏上出现
  “？”或空白。
* :class:`WeatherService` 在守护线程里按用户设定的分钟间隔刷新，失败时按
  1/5/15/30 分钟退避；``configure`` 可随时更换城市并立即唤醒，回调在锁外
  执行，界面或 UDP 发送即使阻塞也不会卡住服务状态。

Open-Meteo 的免费接口不需要 API Key，但必须使用 HTTPS 并校验证书链；
:func:`_default_fetcher` 使用系统默认证书库，并限制响应体最大 64 KiB。
"""

import http.client
import json
import math
import ssl
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .city_db import CityEntry, resource_path

# 失败后的重试间隔（秒）：1、5、15、30 分钟，与固件侧节奏保持一致。
BACKOFF_SECONDS = (60, 300, 900, 1800)
# 天气接口响应体上限，防止异常服务器把内存吃满。
MAX_RESPONSE_BYTES = 65536
# 固件字库与字符集清单相对资源根目录的位置。
FONT_BIN_RELATIVE_PATH = "pico_freertos_firmware/assets/font_cn.bin"
FONT_CHARSET_RELATIVE_PATH = "companion/data/font_charset.txt"
# Open-Meteo 当前天气接口；时区固定为上海，保证返回的“当前”与本机一致。
FORECAST_URL_TEMPLATE = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat:.4f}&longitude={lon:.4f}"
    "&current=temperature_2m,weather_code"
    "&timezone=Asia%2FShanghai"
)
# 与固件 weather_service/udp_control 一致的温度合法闭区间（摄氏度）。
MIN_TEMPERATURE_C = -80.0
MAX_TEMPERATURE_C = 70.0
# FNT2 字库头：magic、version、档位数、汉字数、档位表偏移、字符集偏移、
# 字模数据偏移、文件总长。
FONT_HEADER = struct.Struct("<4sBBHIIII")

# WMO 4677 天气码到屏显中文词条。词条字符全部包含在固件字库内；
# 未收录的码统一回退“未知”，兼容码固定为 99。
WMO_WEATHER_MAP = {
    0: "晴",
    1: "晴间多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾",
    51: "毛毛雨",
    53: "毛毛雨",
    55: "毛毛雨",
    56: "冻雨",
    57: "冻雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "小雪",
    80: "阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴有冰雹",
    99: "雷阵雨伴有冰雹",
}

# 一次抓取失败中允许向上层抛出的异常：网络 I/O、JSON/字段校验与
# 底层 HTTP 协议错误。程序性错误（如类型违约）不在此列，应快速失败。
_FETCH_ERRORS = (OSError, ValueError, http.client.HTTPException)

Fetcher = Callable[[str, float], bytes]
Clock = Callable[[], float]
WeatherCallback = Callable[["WeatherSnapshot"], None]


@dataclass(frozen=True)
class WeatherSnapshot:
    """一次成功抓取的天气结果。

    Attributes:
        city: 已按字库校验的城市显示名，例如“扬州”或回退后的“江苏”。
        weather: 中文天气现象，例如“雾”。
        temperature: 温度（摄氏度），有限且位于 [-80, 70]。
        wmo_code: Open-Meteo 返回的原始 WMO 天气码。
        compat_code: 设备兼容码；未知天气码统一为 99。
        ts: 抓取时刻的 Unix 秒；0 表示未标注。该字段不参与相等比较，
            便于界面只按城市、天气与温度判断内容是否变化。
    """

    city: str
    weather: str
    temperature: float
    wmo_code: int
    compat_code: int
    ts: int = field(default=0, compare=False)


def translate_wmo(wmo_code: int) -> tuple[str, int]:
    """把 WMO 天气码翻译为中文词条与设备兼容码。

    Args:
        wmo_code: Open-Meteo 返回的整数天气码。

    Returns:
        ``(中文词条, 兼容码)``；已知码的兼容码等于原码，未知码为
        ``("未知", 99)``。

    Raises:
        ValueError: ``wmo_code`` 不是整数（布尔值也不接受）。
    """
    if isinstance(wmo_code, bool) or not isinstance(wmo_code, int):
        raise ValueError("WMO 天气码必须是整数")
    weather = WMO_WEATHER_MAP.get(wmo_code)
    if weather is None:
        return "未知", 99
    return weather, wmo_code


def _text_covered(text: str, charset: set[str]) -> bool:
    """判断一段文字能否由固件字库完整渲染。

    可打印 ASCII（空格到 ``~``）由字库内置的 ASCII 区覆盖；其它字符必须
    出现在 ``charset`` 中。控制字符（如换行、制表符）即使小于 128 也不
    可渲染，因此按未覆盖处理。

    字符集为空表示字库资产缺失（例如测试环境），此时按“降级放行”处理：
    保留原文，而不是把所有城市都回退成“中国”。

    Args:
        text: 待检查的文字，可为空串。
        charset: 固件字库覆盖的 Unicode 字符集合。

    Returns:
        空文本返回 ``False``；字符集为空返回 ``True``；否则每个字符都
        可渲染时返回 ``True``。
    """
    if not text:
        return False
    if not charset:
        return True
    return all(32 <= ord(char) <= 126 or char in charset for char in text)


def resolve_display_city(
    city_short: str, province_short: str, charset: set[str]
) -> str:
    """按字库覆盖情况选择城市显示名。

    优先显示城市简称；城市有缺字时退到省简称；省市都不可渲染时使用
    “中国”，保证屏上不会出现问号或空白。

    Args:
        city_short: 城市简称，例如“扬州”。
        province_short: 省级行政区简称，例如“江苏”。
        charset: 固件字库覆盖的字符集合。

    Returns:
        可显示的城市名；无法判断时返回“中国”。
    """
    if _text_covered(city_short, charset):
        return city_short
    if _text_covered(province_short, charset):
        return province_short
    return "中国"


def _read_font_binary(path: Path) -> set[str]:
    """从 FNT2 字库二进制中读取汉字字符集。

    头部字段全部做边界检查：文件长度、magic/version、声明总长与字符集
    偏移都必须自洽，字符区实际内容也不能短于头部声明的汉字数。

    Args:
        path: FNT2 字库路径。

    Returns:
        字库覆盖的字符集合。

    Raises:
        OSError: 文件无法读取。
        ValueError: 文件过短、头部非法、偏移越界、UTF-8 损坏或字符数不足。
    """
    data = path.read_bytes()
    if len(data) < FONT_HEADER.size:
        raise ValueError(f"FNT2 字库过短：{len(data)} 字节")

    (
        magic,
        version,
        _tier_count,
        cjk_count,
        _tiers_offset,
        charset_offset,
        _data_offset,
        total_size,
    ) = FONT_HEADER.unpack_from(data, 0)
    if magic != b"FNT2" or version != 1:
        raise ValueError("FNT2 字库头 magic/version 不匹配")
    if not FONT_HEADER.size <= total_size <= len(data):
        raise ValueError(f"FNT2 声明总长越界：{total_size} / {len(data)}")
    if not FONT_HEADER.size <= charset_offset < total_size:
        raise ValueError(f"FNT2 字符集偏移越界：{charset_offset}")

    blob = data[charset_offset:total_size].split(b"\x00", 1)[0]
    try:
        raw = blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("FNT2 字符集不是合法 UTF-8") from exc
    if len(raw) < cjk_count:
        raise ValueError(f"FNT2 字符数不足：{len(raw)} < {cjk_count}")
    return set(raw[:cjk_count])


def load_font_charset(
    bin_path: Optional[Path] = None, txt_path: Optional[Path] = None
) -> set[str]:
    """读取固件字库字符集，二进制不可用时回退文本清单。

    查找顺序为 FNT2 字库、生成脚本导出的 ``font_charset.txt``、空集合。
    任一资产缺失、损坏或为空都继续尝试下一种来源，保证程序在开发环境
    缺少生成资产时仍可启动。

    Args:
        bin_path: 字库路径；``None`` 时使用随包资源。
        txt_path: 字符集文本路径；``None`` 时使用随包资源。

    Returns:
        字库覆盖的字符集合；两种资产都不可用时为空集合。
    """
    binary = Path(bin_path) if bin_path is not None else resource_path(
        FONT_BIN_RELATIVE_PATH
    )
    try:
        charset = _read_font_binary(binary)
    except (OSError, ValueError, struct.error):
        charset = set()
    if charset:
        return charset

    text = Path(txt_path) if txt_path is not None else resource_path(
        FONT_CHARSET_RELATIVE_PATH
    )
    try:
        return set(text.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()


def _default_fetcher(url: str, timeout: float) -> bytes:
    """用系统证书库通过 HTTPS 读取天气接口响应。

    关闭证书校验或回退明文都会让天气数据可被中间人篡改，因此只接受
    ``https://``；响应最多读取 64 KiB，超出立即拒绝。

    Args:
        url: 完整的 HTTPS 请求地址。
        timeout: 连接与读取超时（秒）。

    Returns:
        响应体原始字节。

    Raises:
        ValueError: URL 不是 HTTPS、状态码不是 200、响应不是字节串或
            超过 64 KiB。
        OSError: DNS、连接、TLS 或读取失败。
    """
    if not url.startswith("https://"):
        raise ValueError("天气接口 URL 必须使用 HTTPS")

    context = ssl.create_default_context()
    request = urllib.request.Request(url, headers={"User-Agent": "PcPartner/1.0"})
    with urllib.request.urlopen(
        request, timeout=timeout, context=context
    ) as response:
        status = getattr(response, "status", None)
        if status is not None and status != 200:
            raise ValueError(f"天气接口返回 HTTP {status}")
        data = response.read(MAX_RESPONSE_BYTES + 1)

    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("天气接口返回内容不是字节串")
    payload = bytes(data)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("天气接口响应超过 64 KiB")
    return payload


class WeatherClient:
    """Open-Meteo 单次抓取客户端。

    实例可复用；每次 :meth:`fetch` 只做一次网络请求。``fetcher``、``clock``
    与 ``charset`` 可注入，测试无需访问真实网络或字库资产。
    """

    def __init__(
        self,
        charset: Optional[set[str]] = None,
        *,
        fetcher: Optional[Fetcher] = None,
        timeout: float = 10.0,
        clock: Optional[Clock] = None,
    ) -> None:
        """配置客户端依赖与超时。

        Args:
            charset: 固件字库字符集；``None`` 时读取随包字库。
            fetcher: 执行 HTTPS 请求的函数；``None`` 时使用
                :func:`_default_fetcher`。
            timeout: 单次请求超时（秒），必须是有限正数。
            clock: 返回 Unix 秒的可调用对象；``None`` 时使用
                :func:`time.time`。

        Raises:
            ValueError: ``timeout`` 不是有限正数。
        """
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout 必须是有限正数秒")
        self._charset = set(charset) if charset is not None else load_font_charset()
        self._fetcher = _default_fetcher if fetcher is None else fetcher
        self._timeout = float(timeout)
        self._clock = time.time if clock is None else clock

    def fetch(self, entry: CityEntry) -> WeatherSnapshot:
        """抓取并校验指定城市的当前天气。

        Args:
            entry: 城市条目，提供简称与经纬度。

        Returns:
            校验后的不可变天气快照。

        Raises:
            OSError: 网络请求失败。
            ValueError: 响应不是合法 JSON、字段类型错误、温度非有限或
                超出 [-80, 70]。
            http.client.HTTPException: 底层 HTTP 协议错误。
        """
        url = FORECAST_URL_TEMPLATE.format(lat=entry.lat, lon=entry.lon)
        raw = self._fetcher(url, self._timeout)
        if not isinstance(raw, (bytes, bytearray)):
            raise ValueError("天气接口返回内容不是字节串")

        try:
            payload = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ValueError(f"天气接口返回的 JSON 无法解析：{exc}") from exc

        if not isinstance(payload, dict):
            raise ValueError("天气接口顶层必须是 JSON 对象")
        current = payload.get("current")
        if not isinstance(current, dict):
            raise ValueError("天气接口缺少 current 对象")

        temperature_raw = current.get("temperature_2m")
        if isinstance(temperature_raw, bool) or not isinstance(
            temperature_raw, (int, float)
        ):
            raise ValueError("current.temperature_2m 必须是数值")
        try:
            temperature = float(temperature_raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("current.temperature_2m 无法转换为浮点数") from exc
        if not math.isfinite(temperature):
            raise ValueError("current.temperature_2m 必须是有限数值")
        if not MIN_TEMPERATURE_C <= temperature <= MAX_TEMPERATURE_C:
            raise ValueError(
                "current.temperature_2m 超出范围 "
                f"[{MIN_TEMPERATURE_C:g}, {MAX_TEMPERATURE_C:g}]"
            )

        weather_code = current.get("weather_code")
        if isinstance(weather_code, bool) or not isinstance(weather_code, int):
            raise ValueError("current.weather_code 必须是整数")

        weather, compat_code = translate_wmo(weather_code)
        if not _text_covered(weather, self._charset):
            weather = "未知"

        return WeatherSnapshot(
            city=resolve_display_city(entry.c, entry.p_short, self._charset),
            weather=weather,
            temperature=temperature,
            wmo_code=weather_code,
            compat_code=compat_code,
            ts=int(self._clock()),
        )


class WeatherService:
    """按设定间隔后台刷新天气的守护线程服务。

    失败退避依次为 60、300、900、1800 秒，成功后恢复用户设定的分钟间隔。
    :meth:`configure` 会重置失败计数并立即唤醒线程；``on_weather`` 回调在
    状态锁之外执行，允许回调安全读取 :attr:`latest` 或执行界面、UDP 发送
    等可能阻塞的操作。
    """

    def __init__(self, client: Optional[WeatherClient] = None) -> None:
        """创建未配置城市的服务。

        Args:
            client: 抓取客户端；``None`` 时创建带随包字库的
                :class:`WeatherClient`。
        """
        self._client = WeatherClient() if client is None else client
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._entry: Optional[CityEntry] = None
        self._wx_min = 30
        self._on_weather: Optional[WeatherCallback] = None
        self._latest: Optional[WeatherSnapshot] = None
        self._last_error: Optional[str] = None
        self._failures = 0
        self._version = 0
        self._stopped = False
        self._thread: Optional[threading.Thread] = None

    @property
    def latest(self) -> Optional[WeatherSnapshot]:
        """返回最近一次成功抓取的快照；尚未成功时为 ``None``。"""
        with self._lock:
            return self._latest

    @property
    def last_error(self) -> Optional[str]:
        """返回最近一次抓取或回调失败的原因；成功后清空。"""
        with self._lock:
            return self._last_error

    def configure(
        self,
        *,
        entry: CityEntry,
        wx_min: int,
        on_weather: Optional[WeatherCallback] = None,
    ) -> None:
        """设置城市、刷新间隔与成功回调，并立即唤醒后台线程。

        Args:
            entry: 目标城市及其经纬度。
            wx_min: 成功后的刷新间隔（分钟），必须是正整数。
            on_weather: 成功抓取后的回调；``None`` 表示不回调。

        Raises:
            ValueError: ``entry`` 类型错误、``wx_min`` 非法或
                ``on_weather`` 不可调用。
        """
        if not isinstance(entry, CityEntry):
            raise ValueError("entry 必须是 CityEntry")
        if isinstance(wx_min, bool) or not isinstance(wx_min, int) or wx_min <= 0:
            raise ValueError("wx_min 必须是正整数分钟")
        if on_weather is not None and not callable(on_weather):
            raise ValueError("on_weather 必须是可调用对象或 None")

        with self._lock:
            self._entry = entry
            self._wx_min = wx_min
            self._on_weather = on_weather
            self._failures = 0
            self._last_error = None
            self._version += 1
            self._condition.notify_all()

    def trigger_now(self) -> None:
        """跳过当前等待立即刷新一次，但不重置失败退避计数。"""
        with self._lock:
            self._version += 1
            self._condition.notify_all()

    def start(self) -> None:
        """启动后台线程；重复调用不会创建第二个线程。

        Raises:
            RuntimeError: 服务已经停止，需要新建实例才能再次启动。
        """
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._stopped:
                raise RuntimeError("天气服务已停止，不能再次启动")
            self._thread = threading.Thread(
                target=self._run, name="weather-service", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """请求线程退出并等待其结束；可重复调用。

        回调可能长时间阻塞，因此等待设有 5 秒上限；线程是守护线程，
        即使回调未返回也不会阻止进程退出。
        """
        with self._lock:
            self._stopped = True
            self._version += 1
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _wait_for_change(
        self, seen_version: int, timeout: Optional[float]
    ) -> None:
        """等待配置变化、停止信号或超时。

        调用前记录的 ``seen_version`` 用于消除丢失唤醒：若等待期间
        ``configure`` 或 ``trigger_now`` 已递增版本，函数立即返回。

        Args:
            seen_version: 进入本轮抓取前记录的版本号。
            timeout: 最长等待秒数；``None`` 表示一直等待。
        """
        with self._lock:
            while not self._stopped and self._version == seen_version:
                if not self._condition.wait(timeout):
                    return

    def _run(self) -> None:
        """后台线程主循环：抓取、更新状态、回调、按节奏等待。"""
        while True:
            with self._lock:
                if self._stopped:
                    return
                version = self._version
                entry = self._entry
                wx_min = self._wx_min
                callback = self._on_weather

            if entry is None:
                self._wait_for_change(version, None)
                continue

            try:
                snapshot = self._client.fetch(entry)
            except _FETCH_ERRORS as exc:
                message = str(exc) or exc.__class__.__name__
                with self._lock:
                    if self._stopped:
                        return
                    self._failures += 1
                    index = min(self._failures, len(BACKOFF_SECONDS)) - 1
                    delay = BACKOFF_SECONDS[index]
                    self._last_error = message
                self._wait_for_change(version, delay)
                continue

            with self._lock:
                if self._stopped:
                    return
                self._latest = snapshot
                self._last_error = None
                self._failures = 0
                delay = wx_min * 60

            if callback is not None:
                try:
                    callback(snapshot)
                except Exception as exc:  # 回调属外部边界，失败不应杀死服务线程
                    with self._lock:
                        self._last_error = f"天气回调失败：{exc}"

            self._wait_for_change(version, delay)
