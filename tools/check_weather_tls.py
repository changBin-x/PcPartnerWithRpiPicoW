#!/usr/bin/env python3
"""用固件自带的根证书校验天气服务器的 TLS 链。

设备端天气失败最常见的原因是“服务器换了证书链，而固件里的信任锚不够”。
在主机上直接拿 ``assets/weather_root_ca.pem`` 去握手同一个域名，就能在不烧录
的情况下复现/排除这个问题：

    python tools/check_weather_tls.py            # 检查两个默认域名
    python tools/check_weather_tls.py --host x   # 检查指定域名

输出分为三段：
1. 用固件证书包握手的结果（设备看到的视角）；
2. 失败时改用系统证书库再握一次，区分“网络不通”与“信任锚缺失”；
3. 打印对端证书的颁发者与到期时间，便于判断是否刚发生过 CA 轮换。
"""

from __future__ import annotations

import argparse
import socket
import ssl
import sys
from pathlib import Path

DEFAULT_HOSTS = ("api.open-meteo.com", "api.ip.sb", "ipinfo.io", "apis.map.qq.com")
CA_PATH = (
    Path(__file__).resolve().parents[1]
    / "pico_freertos_firmware"
    / "assets"
    / "weather_root_ca.pem"
)


def _describe(cert: dict) -> str:
    """把对端证书的 subject/issuer/notAfter 压成一行。"""
    def flatten(field: str) -> str:
        parts = []
        for group in cert.get(field, ()):
            for key, value in group:
                if key in ("commonName", "organizationName"):
                    parts.append(value)
        return " / ".join(parts) or "(未知)"

    return (
        f"颁发者={flatten('issuer')}；主体={flatten('subject')}；"
        f"到期={cert.get('notAfter', '未知')}"
    )


def _handshake(host: str, cafile: str | None) -> tuple[bool, str]:
    """用指定信任库握手一次，返回 (是否成功, 描述)。"""
    context = (
        ssl.create_default_context()
        if cafile is None
        else ssl.create_default_context(cafile=cafile)
    )
    try:
        with socket.create_connection((host, 443), timeout=8.0) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert() or {}
                return True, f"{tls.version()} {_describe(cert)}"
    except ssl.SSLCertVerificationError as exc:
        return False, f"证书校验失败：{exc.verify_message or exc}"
    except (OSError, ssl.SSLError) as exc:
        return False, f"连接失败：{exc.__class__.__name__}: {exc}"


def check(host: str) -> bool:
    """检查单个域名；返回固件信任库是否足以验证它。"""
    print(f"\n== {host} ==")
    ok, detail = _handshake(host, str(CA_PATH))
    if ok:
        print(f"[固件证书包] 通过：{detail}")
        return True

    print(f"[固件证书包] 失败：{detail}")
    system_ok, system_detail = _handshake(host, None)
    if system_ok:
        print(f"[系统证书库] 通过：{system_detail}")
        print(
            "结论：网络可达，但固件信任锚不足。需要把该链的根证书补进 "
            "pico_freertos_firmware/assets/weather_root_ca.pem。"
        )
    else:
        print(f"[系统证书库] 也失败：{system_detail}")
        print("结论：本机到该域名的网络本身不通，先排查 DNS / 代理 / 防火墙。")
    return False


def main(argv: list[str] | None = None) -> int:
    """解析参数并逐个检查域名。"""
    parser = argparse.ArgumentParser(description="校验固件天气根证书是否覆盖当前链")
    parser.add_argument("--host", action="append", default=None, help="可重复指定域名")
    args = parser.parse_args(argv)

    if not CA_PATH.is_file():
        print(f"找不到证书包：{CA_PATH}", file=sys.stderr)
        return 2

    hosts = args.host if args.host else list(DEFAULT_HOSTS)
    results = [check(host) for host in hosts]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
