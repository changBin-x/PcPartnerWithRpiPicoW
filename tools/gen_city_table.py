#!/usr/bin/env python3
"""把离线城市库编译成固件可直接查找的二进制表。

固件按公网 IP 拿到经纬度后，需要在**不联网**的前提下把坐标换成中文城市名：
腾讯位置服务在部分网络下不可达，而免 Key 源只返回英文城市名。这里复用
``companion/data/cities.json``（353 个地级市中心，WGS84），生成一张定长记录
表嵌进 Flash，运行时按最近距离查表即可。

二进制格式（小端，全部定长字段在前、变长名称在后）：

    偏移 0   magic     4 字节  "CTY1"
    偏移 4   count     uint16 记录数
    偏移 6   记录 × count，每条：
               int32  lat_e4   纬度 × 10000（保留 4 位小数，约 11 米）
               int32  lon_e4   经度 × 10000
               uint8  name_len UTF-8 名称字节数（1..63）
               char   name[name_len]

用法：
    python tools/gen_city_table.py            # 生成 assets/city_table.bin
    python tools/gen_city_table.py --check    # 只校验产物是否与数据源一致

输出固定按 (lat_e4, lon_e4, 名称) 排序，保证不同机器生成的结果逐字节一致。
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_PATH = REPO_ROOT / "companion" / "data" / "cities.json"
OUTPUT_PATH = (
    REPO_ROOT / "pico_freertos_firmware" / "assets" / "city_table.bin"
)

MAGIC = b"CTY1"
# 名称上限与固件侧 weather_service 的解析保持一致。
MAX_NAME_BYTES = 63


def load_cities() -> list[tuple[int, int, bytes]]:
    """读取城市库并返回 ``(lat_e4, lon_e4, 名称字节)`` 列表。

    Raises:
        ValueError: 数据文件结构不符、坐标越界或名称为空/超长。
    """
    data = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    provinces = data.get("provinces")
    if not isinstance(provinces, list):
        raise ValueError("cities.json 缺少 provinces 列表")

    rows: list[tuple[int, int, bytes]] = []
    for province in provinces:
        for city in province.get("cities", []):
            name = city.get("c")
            lat = city.get("lat")
            lon = city.get("lon")
            if not isinstance(name, str) or not name:
                raise ValueError(f"城市名非法：{city!r}")
            if not isinstance(lat, (int, float)) or not -90 <= lat <= 90:
                raise ValueError(f"纬度越界：{city!r}")
            if not isinstance(lon, (int, float)) or not -180 <= lon <= 180:
                raise ValueError(f"经度越界：{city!r}")
            encoded = name.encode("utf-8")
            if len(encoded) > MAX_NAME_BYTES:
                raise ValueError(f"城市名超过 {MAX_NAME_BYTES} 字节：{name}")
            rows.append((round(lat * 10000), round(lon * 10000), encoded))

    if not rows:
        raise ValueError("城市库为空")
    if len(rows) > 0xFFFF:
        raise ValueError("城市数量超过 uint16 上限")
    rows.sort()
    return rows


def build_blob(rows: list[tuple[int, int, bytes]]) -> bytes:
    """把记录序列化为固件读取的二进制表。"""
    parts = [MAGIC, struct.pack("<H", len(rows))]
    for lat_e4, lon_e4, name in rows:
        parts.append(struct.pack("<iiB", lat_e4, lon_e4, len(name)))
        parts.append(name)
    return b"".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成固件离线城市表")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验现有产物是否与数据源一致，不写文件",
    )
    args = parser.parse_args(argv)

    rows = load_cities()
    blob = build_blob(rows)

    if args.check:
        if not OUTPUT_PATH.exists():
            print(f"缺少产物：{OUTPUT_PATH}", file=sys.stderr)
            return 1
        if OUTPUT_PATH.read_bytes() != blob:
            print("产物与数据源不一致，请重新运行生成脚本。", file=sys.stderr)
            return 1
        print(f"校验通过：{len(rows)} 个城市，{len(blob)} 字节")
        return 0

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_bytes(blob)
    print(f"已生成 {OUTPUT_PATH}：{len(rows)} 个城市，{len(blob)} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
