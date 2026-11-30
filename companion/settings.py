"""设置持久化与开机自启动适配。

设置文件在 Windows 位于 ``%APPDATA%\\PcPartner\\settings.json``，在 Linux
位于 ``$XDG_CONFIG_HOME/PcPartner/settings.json``，采用“整体读写 + 入口
校验”的方式：外部文件内容只在 ``load_settings`` 边界校验一次，校验失败
或字段非法时回退到安全默认值，内部始终以不可变的 ``AppSettings`` 流转。
保存使用临时文件 + ``os.replace`` 的原子替换，避免半截 JSON。

开机自启动在 Windows 通过 ``HKCU\\...\\Run``，在 Linux 通过 XDG
``autostart/*.desktop``，均只对当前用户生效。访问被抽象为
``RegistryAdapter`` 协议，测试可用内存假实现替代，不触碰真实注册表。
"""

import json
import math
import os
import shlex
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Optional, Protocol

from . import APP_NAME, AUTOSTART_VALUE_NAME

# 允许的刷新间隔（秒）。界面只提供这三档，避免用户输入任意值拖垮设备。
ALLOWED_REFRESH_SECONDS = frozenset((0.5, 1.0, 2.0))
# 允许的天气刷新间隔（分钟）。
ALLOWED_WX_MINUTES = frozenset((15, 30, 60))
# 界面只提供 NOVA 01 单主题（编号 0），越界一律回退 0。
_ALLOWED_THEMES = frozenset((0,))
# 当前用户的开机自启动注册表键路径。
RUN_KEY_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"


@dataclass(frozen=True)
class CitySetting:
    """天气城市及其经纬度。

    Attributes:
        p: 省级行政区名称，例如“北京市”。
        c: 城市名称，例如“北京”。
        lat: 纬度，有效范围 [-90, 90]。
        lon: 经度，有效范围 [-180, 180]。
    """

    p: str = "北京市"
    c: str = "北京"
    lat: float = 39.9042
    lon: float = 116.4074


@dataclass(frozen=True)
class AppSettings:
    """桌面伴侣的完整用户设置。

    实例不可变；修改设置时用 ``dataclasses.replace`` 生成新实例，再交给
    :func:`save_settings` 持久化。

    Attributes:
        autostart: 是否随 Windows 登录自动启动。
        theme: 设备屏主题编号，当前仅 0（NOVA 01）。
        city: 天气城市设置。
        refresh_s: 指标刷新间隔（秒），取值见 ``ALLOWED_REFRESH_SECONDS``。
        wx_min: 天气刷新间隔（分钟），取值见 ``ALLOWED_WX_MINUTES``。
        nic: 有线网卡名，``"auto"`` 表示自动选择。
        pause: 是否暂停向设备推送指标。
        installed_at: 首次安装时间（ISO 8601），空串表示尚未补写。
        setup_done: 首启向导是否已完成。
    """

    autostart: bool = True
    theme: int = 0
    city: CitySetting = CitySetting()
    refresh_s: float = 1.0
    wx_min: int = 30
    nic: str = "auto"
    pause: bool = False
    installed_at: str = ""
    setup_done: bool = False


class RegistryAdapter(Protocol):
    """注册表读写适配器协议，便于注入测试替身。"""

    def get(self, value_name: str) -> Optional[str]:
        """读取指定值，不存在时返回 ``None``。"""

    def set(self, value_name: str, value: str) -> None:
        """写入或覆盖指定值。"""

    def delete(self, value_name: str) -> None:
        """删除指定值，不存在时静默忽略。"""


class _WinRegRunAdapter:
    """基于 ``winreg`` 的当前用户 Run 键适配器。"""

    def __init__(self) -> None:
        """校验平台并延迟导入 ``winreg``。

        Raises:
            OSError: 当前平台不是 Windows 时无法访问注册表。
        """
        if not sys.platform.startswith("win"):
            raise OSError("开机自启动注册表适配器仅支持 Windows")
        import winreg

        self._winreg = winreg

    def get(self, value_name: str) -> Optional[str]:
        """读取 Run 键中指定名称的字符串值，键或值不存在时返回 ``None``。"""
        try:
            with self._winreg.OpenKey(
                self._winreg.HKEY_CURRENT_USER, RUN_KEY_PATH
            ) as key:
                value, _ = self._winreg.QueryValueEx(key, value_name)
        except FileNotFoundError:
            return None
        return str(value)

    def set(self, value_name: str, value: str) -> None:
        """以 REG_SZ 写入 Run 键，键不存在时自动创建。"""
        with self._winreg.CreateKeyEx(
            self._winreg.HKEY_CURRENT_USER,
            RUN_KEY_PATH,
            0,
            self._winreg.KEY_SET_VALUE,
        ) as key:
            self._winreg.SetValueEx(
                key, value_name, 0, self._winreg.REG_SZ, value
            )

    def delete(self, value_name: str) -> None:
        """删除 Run 键中的指定值，键或值不存在时静默忽略。"""
        try:
            with self._winreg.OpenKey(
                self._winreg.HKEY_CURRENT_USER,
                RUN_KEY_PATH,
                0,
                self._winreg.KEY_SET_VALUE,
            ) as key:
                self._winreg.DeleteValue(key, value_name)
        except FileNotFoundError:
            return


class _XdgAutostartAdapter:
    """基于 ``~/.config/autostart`` 的 Linux 自启动适配器。"""

    def _desktop_path(self, value_name: str) -> Path:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return base / "autostart" / f"{value_name}.desktop"

    def get(self, value_name: str) -> Optional[str]:
        """读取已启用的 ``Exec`` 行；文件不存在或已隐藏时返回 ``None``。"""
        try:
            text = self._desktop_path(value_name).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        for line in text.splitlines():
            if line.startswith("Exec="):
                return line[5:] if "Hidden=true" not in text else None
        return None

    def set(self, value_name: str, value: str) -> None:
        """写入 XDG 自启动项；使用临时文件替换，避免半截文件。"""
        target = self._desktop_path(value_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        project_root = Path(__file__).resolve().parent.parent
        text = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            f"Name={APP_NAME}\n"
            f"Exec={value}\n"
            f"Path={project_root}\n"
            "Hidden=false\n"
            "NoDisplay=false\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        fd, temp_name = tempfile.mkstemp(
            prefix=f"{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            os.replace(temp_path, target)
        except BaseException:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise

    def delete(self, value_name: str) -> None:
        """删除自启动项；不存在时静默忽略。"""
        try:
            self._desktop_path(value_name).unlink()
        except FileNotFoundError:
            return


def _default_autostart_adapter() -> RegistryAdapter:
    """Windows 用注册表，Linux 用 XDG 自启动目录。"""
    if os.name == "nt":
        return _WinRegRunAdapter()
    return _XdgAutostartAdapter()


def default_settings_path() -> Path:
    """返回设置文件路径：Windows 在 APPDATA，Linux 在 XDG 配置目录。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata)
    elif os.name == "nt":
        base = Path.home() / "AppData" / "Roaming"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "PcPartner" / "settings.json"


def _sanitize_city(raw: object) -> CitySetting:
    """把外部城市数据净化为合法 ``CitySetting``。

    任一字段非法（类型不符、空字符串、布尔值、NaN/Inf、经纬度越界，或
    超出 float 表示范围的巨大整数）时整体回退默认城市，避免“半个城市”
    造成前后不一致。

    Args:
        raw: 从 JSON 读取的原始城市对象，预期为字典。

    Returns:
        合法的城市设置；输入不可用时返回默认 ``CitySetting()``。
    """
    if not isinstance(raw, dict):
        return CitySetting()

    province = raw.get("p")
    city = raw.get("c")
    lat = raw.get("lat")
    lon = raw.get("lon")

    if not isinstance(province, str) or not province.strip():
        return CitySetting()
    if not isinstance(city, str) or not city.strip():
        return CitySetting()

    # bool 是 int 的子类，必须先排除，否则 True 会被当成 1.0 通过校验。
    for value in (lat, lon):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return CitySetting()

    try:
        latitude = float(lat)
        longitude = float(lon)
    except (TypeError, ValueError, OverflowError):
        # JSON 中的巨大整数（如 10**400）转 float 会抛 OverflowError，
        # 属于不可用的外部输入，按整体非法处理。
        return CitySetting()

    if not math.isfinite(latitude) or not math.isfinite(longitude):
        return CitySetting()
    if not -90.0 <= latitude <= 90.0:
        return CitySetting()
    if not -180.0 <= longitude <= 180.0:
        return CitySetting()

    return CitySetting(
        p=province.strip(),
        c=city.strip(),
        lat=latitude,
        lon=longitude,
    )


def _from_dict(raw: object) -> AppSettings:
    """把外部 JSON 对象转换为经过校验的 ``AppSettings``。

    所有字段独立校验：非法字段回退默认值，不影响其他合法字段。布尔字段
    只接受真正的 ``bool``，数值字段显式拒绝 ``bool`` 冒充整数。

    Args:
        raw: ``json.loads`` 得到的对象，预期为字典。

    Returns:
        校验后的设置；``raw`` 不是字典时返回默认 ``AppSettings()``。
    """
    defaults = AppSettings()
    if not isinstance(raw, dict):
        return defaults

    autostart = raw.get("autostart")
    if not isinstance(autostart, bool):
        autostart = defaults.autostart

    theme = raw.get("theme")
    if isinstance(theme, bool) or not isinstance(theme, int):
        theme = defaults.theme
    elif theme not in _ALLOWED_THEMES:
        theme = defaults.theme

    refresh_s = raw.get("refresh_s")
    if isinstance(refresh_s, bool) or not isinstance(refresh_s, (int, float)):
        refresh_s = defaults.refresh_s
    elif refresh_s not in ALLOWED_REFRESH_SECONDS:
        # 先做集合成员判断再转 float：成员判断对巨整数、NaN、Inf 都能安全
        # 返回 False，而 float(10**400) 会抛 OverflowError。
        refresh_s = defaults.refresh_s
    else:
        refresh_s = float(refresh_s)

    wx_min = raw.get("wx_min")
    if isinstance(wx_min, bool) or not isinstance(wx_min, int):
        wx_min = defaults.wx_min
    elif wx_min not in ALLOWED_WX_MINUTES:
        wx_min = defaults.wx_min

    nic = raw.get("nic")
    if not isinstance(nic, str) or not nic.strip():
        nic = defaults.nic
    else:
        nic = nic.strip()

    pause = raw.get("pause")
    if not isinstance(pause, bool):
        pause = defaults.pause

    setup_done = raw.get("setup_done")
    if not isinstance(setup_done, bool):
        setup_done = defaults.setup_done

    installed_at = raw.get("installed_at")
    if not isinstance(installed_at, str):
        installed_at = defaults.installed_at
    else:
        installed_at = installed_at.strip()

    return AppSettings(
        autostart=autostart,
        theme=theme,
        city=_sanitize_city(raw.get("city")),
        refresh_s=refresh_s,
        wx_min=wx_min,
        nic=nic,
        pause=pause,
        installed_at=installed_at,
        setup_done=setup_done,
    )


def load_settings(path: Optional[Path] = None) -> AppSettings:
    """读取设置文件；文件缺失、损坏或字段非法时回退安全默认值。

    首次运行时 ``installed_at`` 为空，这里只在内存中补写当前时间（秒级
    ISO 8601），供界面展示安装时间；该值不会自动落盘，需由调用方随后
    调用 :func:`save_settings` 才会写入文件。

    Args:
        path: 设置文件路径；``None`` 时使用 :func:`default_settings_path`。

    Returns:
        经过校验的设置对象，保证 ``installed_at`` 非空。
    """
    target = Path(path) if path is not None else default_settings_path()

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        settings = _from_dict(raw)
    except (OSError, ValueError, OverflowError, RecursionError):
        # 文件不存在、无权限、内容损坏、编码错误，或恶意构造的超大整数
        # 与深层嵌套（解析或校验时溢出/递归过深），都按首次运行处理。
        settings = AppSettings()

    if not settings.installed_at:
        settings = replace(
            settings, installed_at=datetime.now().isoformat(timespec="seconds")
        )
    return settings


def save_settings(settings: AppSettings, path: Optional[Path] = None) -> Path:
    """原子地保存设置并返回实际写入的路径。

    先把完整 JSON 写入同目录下的唯一临时文件，退出 ``with`` 块时关闭
    句柄（关闭会把缓冲数据刷入操作系统），随后 ``os.replace`` 原子替换
    目标文件；写入或替换任一步骤失败都会清理临时文件并原样抛出异常，
    原设置文件保持不变。

    Args:
        settings: 待保存的不可变设置对象。
        path: 目标路径；``None`` 时使用 :func:`default_settings_path`。

    Returns:
        实际写入的设置文件路径。

    Raises:
        OSError: 无法创建父目录、写入临时文件或替换目标文件时抛出。
    """
    target = Path(path) if path is not None else default_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = asdict(settings)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    fd, temp_name = tempfile.mkstemp(
        prefix=f"{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return target


def get_autostart(*, registry: Optional[RegistryAdapter] = None) -> bool:
    """查询当前用户是否已登记开机自启动。

    Args:
        registry: 自启动适配器；``None`` 时按平台选择注册表或 XDG 目录。

    Returns:
        存在 ``PcPartnerDesk`` 自启动项时为 ``True``。
    """
    adapter = registry if registry is not None else _default_autostart_adapter()
    return adapter.get(AUTOSTART_VALUE_NAME) is not None


def set_autostart(
    enabled: bool,
    *,
    exe_path: Optional[str] = None,
    registry: Optional[RegistryAdapter] = None,
) -> None:
    """开启或关闭当前用户的开机自启动。

    Windows 写入注册表 Run 键；Linux 写入 XDG ``autostart`` 目录中的
    ``PcPartnerDesk.desktop``。

    Args:
        enabled: ``True`` 表示登记自启动，``False`` 表示移除。
        exe_path: 可执行文件路径；``None`` 时使用当前解释器。
        registry: 自启动适配器；``None`` 时按平台选择。
    """
    adapter = registry if registry is not None else _default_autostart_adapter()
    if not enabled:
        adapter.delete(AUTOSTART_VALUE_NAME)
        return

    executable = exe_path if exe_path is not None else sys.executable
    if isinstance(adapter, _XdgAutostartAdapter) and exe_path is None:
        value = f"{shlex.quote(executable)} -m companion.app"
    else:
        value = f'"{executable}"'
    adapter.set(AUTOSTART_VALUE_NAME, value)
