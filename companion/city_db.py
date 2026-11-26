"""离线省-市两级城市库与经纬度查询。

城市数据随程序分发在 ``companion/data/cities.json``，运行时不联网、不依赖
第三方库。JSON 属于外部文件，只在 :func:`load_city_database` 边界做一次
结构校验：字段缺失、类型错误、经纬度非法或省市重复都会抛出 ``ValueError``，
校验通过后内部以不可变的 :class:`CityEntry` 流转，查询接口不再重复判断。

打包为单文件可执行程序时，``sys._MEIPASS`` 指向解压目录；:func:`resource_path`
统一处理“开发运行”与“PyInstaller 打包运行”两种资源根目录。
"""

import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# 城市库相对仓库根目录（或 PyInstaller 解压目录）的固定位置。
CITIES_RELATIVE_PATH = "companion/data/cities.json"
# 当前支持的城市库结构版本。
SUPPORTED_VERSION = 1


@dataclass(frozen=True)
class CityEntry:
    """一个城市的名称与经纬度。

    Attributes:
        p: 省级行政区全称，例如“江苏省”。
        p_short: 省级行政区简称，例如“江苏”。
        c: 城市简称，例如“扬州”。
        full: 城市全称，例如“扬州市”。
        lat: 纬度，有效范围 [-90, 90]。
        lon: 经度，有效范围 [-180, 180]。
    """

    p: str
    p_short: str
    c: str
    full: str
    lat: float
    lon: float


def resource_path(relative: str) -> Path:
    """把相对资源路径解析为绝对路径。

    PyInstaller 单文件模式会把随包资源解压到 ``sys._MEIPASS``；普通开发
    运行时资源位于仓库根目录（``companion`` 包的上一级）。

    Args:
        relative: 相对于资源根目录的路径，例如 ``"companion/data/cities.json"``。

    Returns:
        资源文件的绝对路径；不保证文件存在。
    """
    bundled_root = getattr(sys, "_MEIPASS", None)
    if bundled_root:
        return Path(bundled_root) / relative
    return Path(__file__).resolve().parent.parent / relative


class CityDatabase:
    """已校验的城市库，提供省份与城市查询。

    实例由 :func:`load_city_database` 创建，构造时传入的数据必须已经通过
    JSON 边界校验；查询方法只做字典/顺序查找，不再重复校验字段。
    """

    def __init__(
        self, provinces: dict[str, tuple[str, tuple[CityEntry, ...]]]
    ) -> None:
        """保存“省份全称 -> (简称, 城市条目)”的有序映射。

        Args:
            provinces: 省级单位映射，保持 JSON 中的原始顺序。
        """
        self._provinces = provinces

    def list_provinces(self) -> list[str]:
        """按数据集顺序列出全部省级行政区全称。

        Returns:
            省份全称列表，例如 ``["北京市", "天津市", ...]``。
        """
        return list(self._provinces)

    def province_short_name(self, province: str) -> str:
        """返回省级行政区的简称。

        Args:
            province: 省级行政区全称，例如“江苏省”。

        Returns:
            简称，例如“江苏”。

        Raises:
            KeyError: 省份不在城市库中。
        """
        try:
            short, _cities = self._provinces[province]
        except KeyError as exc:
            raise KeyError(f"城市库中没有省级行政区“{province}”") from exc
        return short

    def list_cities(self, province: str) -> list[str]:
        """按数据集顺序列出某省的全部城市简称。

        Args:
            province: 省级行政区全称，例如“江苏省”。

        Returns:
            城市简称列表，例如 ``["南京", "无锡", ...]``。

        Raises:
            KeyError: 省份不在城市库中。
        """
        try:
            _short, cities = self._provinces[province]
        except KeyError as exc:
            raise KeyError(f"城市库中没有省级行政区“{province}”") from exc
        return [entry.c for entry in cities]

    def find_city(self, province: str, city_name: str) -> CityEntry:
        """查找指定省份下的城市条目。

        Args:
            province: 省级行政区全称，例如“江苏省”。
            city_name: 城市简称，例如“扬州”。

        Returns:
            对应的 :class:`CityEntry`，包含全称与经纬度。

        Raises:
            KeyError: 省份或城市不在城市库中。
        """
        try:
            _short, cities = self._provinces[province]
        except KeyError as exc:
            raise KeyError(f"城市库中没有省级行政区“{province}”") from exc
        for entry in cities:
            if entry.c == city_name:
                return entry
        raise KeyError(f"城市库中“{province}”下没有城市“{city_name}”")


def _require_text(raw: dict[str, object], key: str, context: str) -> str:
    """从字典中读取必填的非空字符串字段。

    Args:
        raw: 待校验的字典。
        key: 字段名。
        context: 出错时用于定位的记录描述。

    Returns:
        去除首尾空白后的字段值。

    Raises:
        ValueError: 字段缺失、不是字符串或只有空白字符。
    """
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context} 的字段 {key} 必须是非空字符串")
    return value.strip()


def _require_coordinate(
    raw: dict[str, object],
    key: str,
    minimum: float,
    maximum: float,
    context: str,
) -> float:
    """从字典中读取并校验经纬度数值。

    布尔值是 ``int`` 的子类，必须显式排除；``float()`` 可能因超大整数
    抛出 ``OverflowError``，统一按非法坐标处理。

    Args:
        raw: 待校验的字典。
        key: 字段名（``lat`` 或 ``lon``）。
        minimum: 允许的最小值。
        maximum: 允许的最大值。
        context: 出错时用于定位的记录描述。

    Returns:
        有限的浮点坐标。

    Raises:
        ValueError: 字段不是数值、为布尔值、非有限或超出范围。
    """
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{context} 的字段 {key} 必须是数值")
    try:
        coordinate = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{context} 的字段 {key} 无法转换为浮点数") from exc
    if not math.isfinite(coordinate):
        raise ValueError(f"{context} 的字段 {key} 必须是有限数值")
    if not minimum <= coordinate <= maximum:
        raise ValueError(
            f"{context} 的字段 {key} 超出范围 [{minimum}, {maximum}]"
        )
    return coordinate


def _parse_database(payload: object) -> CityDatabase:
    """把城市库 JSON 对象校验并转换为 :class:`CityDatabase`。

    Args:
        payload: ``json.loads`` 得到的对象，预期包含 ``version`` 与
            ``provinces``。

    Returns:
        可直接查询的城市库实例。

    Raises:
        ValueError: 顶层结构、版本、字段类型、经纬度或唯一性不合法。
    """
    if not isinstance(payload, dict):
        raise ValueError("城市库顶层必须是 JSON 对象")

    version = payload.get("version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != SUPPORTED_VERSION
    ):
        raise ValueError(f"城市库 version 必须为 {SUPPORTED_VERSION}")

    raw_provinces = payload.get("provinces")
    if not isinstance(raw_provinces, list) or not raw_provinces:
        raise ValueError("城市库 provinces 必须是非空数组")

    provinces: dict[str, tuple[str, tuple[CityEntry, ...]]] = {}
    for province_index, raw_province in enumerate(raw_provinces):
        context = f"provinces[{province_index}]"
        if not isinstance(raw_province, dict):
            raise ValueError(f"{context} 必须是 JSON 对象")

        province = _require_text(raw_province, "p", context)
        short = _require_text(raw_province, "short", context)
        context = f"省份“{province}”"
        if province in provinces:
            raise ValueError(f"省级行政区“{province}”重复")

        raw_cities = raw_province.get("cities")
        if not isinstance(raw_cities, list) or not raw_cities:
            raise ValueError(f"{context} 的 cities 必须是非空数组")

        seen_names = set()
        cities: list[CityEntry] = []
        for city_index, raw_city in enumerate(raw_cities):
            city_context = f"{context} cities[{city_index}]"
            if not isinstance(raw_city, dict):
                raise ValueError(f"{city_context} 必须是 JSON 对象")

            name = _require_text(raw_city, "c", city_context)
            full = _require_text(raw_city, "full", city_context)
            city_context = f"{context} 城市“{name}”"
            if name in seen_names:
                raise ValueError(f"{city_context} 重复")

            cities.append(
                CityEntry(
                    p=province,
                    p_short=short,
                    c=name,
                    full=full,
                    lat=_require_coordinate(
                        raw_city, "lat", -90.0, 90.0, city_context
                    ),
                    lon=_require_coordinate(
                        raw_city, "lon", -180.0, 180.0, city_context
                    ),
                )
            )
            seen_names.add(name)

        provinces[province] = (short, tuple(cities))

    if not provinces:
        raise ValueError("城市库没有可用的省级行政区")
    return CityDatabase(provinces)


def load_city_database(path: Optional[Path] = None) -> CityDatabase:
    """读取并校验离线城市库。

    Args:
        path: 城市库 JSON 路径；``None`` 时使用随包分发的
            ``companion/data/cities.json``。

    Returns:
        已校验、可直接查询的 :class:`CityDatabase`。

    Raises:
        OSError: 文件不存在、无权限或读取失败。
        ValueError: JSON 损坏、结构或字段不合法。
    """
    target = Path(path) if path is not None else resource_path(CITIES_RELATIVE_PATH)
    payload = json.loads(target.read_text(encoding="utf-8"))
    return _parse_database(payload)
