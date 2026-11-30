"""系统托盘图标与菜单控制。

桌面伴侣常驻托盘：用户关闭主窗口后进程不退出，仍由托盘提供「打开主界面 /
暂停或恢复监控 / 开机自启动 / 退出」四个入口。本模块只负责图标绘制、菜单
状态刷新与托盘生命周期，不直接操作业务对象；所有动作通过构造时注入的回调
交给 :mod:`companion.app` 执行。

图标使用 Pillow 在 32×32 RGBA 画布上现画：在线时中心圆点为绿色
``(74, 222, 128)``，离线或未知时为琥珀色 ``(245, 181, 66)``。颜色与界面
状态色保持一致，避免托盘与主界面表达冲突。

托盘是可选能力：Linux 无 AppIndicator / Xorg 后端时 ``pystray`` 导入会抛
``ValueError``，此时控制器退化为无图标空实现，不阻断浏览器界面与监控。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

try:
    import pystray
except (ImportError, OSError, RuntimeError, ValueError):
    # pystray 在导入阶段就探测后端，gi.require_version 失败会抛 ValueError；
    # 这类环境仍然要能打开配置页，因此把托盘降级为“无图标”。
    pystray = None  # type: ignore[assignment]

from PIL import Image, ImageDraw

from . import APP_NAME

# 托盘图标画布尺寸（像素）。Windows 通知区域在高 DPI 下仍会缩放，32×32
# 能覆盖 100%–200% 缩放且不会明显失真。
ICON_SIZE = 32
# 在线状态圆点颜色（RGBA）。
ONLINE_COLOR = (74, 222, 128, 255)
# 离线 / 未知状态圆点颜色（RGBA）。
OFFLINE_COLOR = (245, 181, 66, 255)
# 图标底板颜色，与主界面深色背景一致。
BACKGROUND_COLOR = (7, 13, 24, 255)
# 底板描边颜色。
BORDER_COLOR = (56, 189, 248, 180)

# 菜单项动作回调；pystray 调用时会传入 (icon, item) 或仅 icon。
TrayAction = Callable[..., None]
# 返回布尔状态的查询回调，用于菜单勾选与文案。
TrayQuery = Callable[[], bool]


def create_tray_image(online: bool = False) -> Image.Image:
    """绘制托盘图标。

    Args:
        online: 设备当前是否在线；``True`` 使用绿色圆点，否则使用琥珀色。

    Returns:
        32×32 的 RGBA ``PIL.Image``，可直接交给 ``pystray.Icon``。
    """
    color = ONLINE_COLOR if online else OFFLINE_COLOR
    image = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    # 圆角底板让图标在深浅任务栏上都保持可辨识的轮廓。
    draw.rounded_rectangle(
        (2, 2, ICON_SIZE - 3, ICON_SIZE - 3),
        radius=7,
        fill=BACKGROUND_COLOR,
        outline=BORDER_COLOR,
        width=1,
    )
    # 中心状态圆点：在线/离线只改颜色，不改变尺寸与位置。
    draw.ellipse((11, 11, 21, 21), fill=color)
    return image


class TrayController:
    """封装 ``pystray.Icon`` 的创建、菜单刷新与安全销毁。

    菜单状态（暂停 / 自启动）通过查询回调实时读取，动作通过动作回调交给
    守护进程执行。``_icon`` 可能在无桌面会话、图标创建失败或调用
    :meth:`stop` 之后为 ``None``，因此所有公开方法都必须容忍该状态。
    """

    def __init__(
        self,
        *,
        on_open: TrayAction,
        on_toggle_pause: TrayAction,
        is_paused: TrayQuery,
        on_toggle_autostart: TrayAction,
        is_autostart: TrayQuery,
        on_quit: TrayAction,
        icon_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        """构建菜单并创建托盘图标。

        Args:
            on_open: 点击「打开主界面」时调用。
            on_toggle_pause: 点击「暂停/恢复监控」时调用。
            is_paused: 返回当前是否已暂停监控，用于菜单文案。
            on_toggle_autostart: 点击「开机自启动」时调用。
            is_autostart: 返回当前自启动开关状态，用于菜单勾选。
            on_quit: 点击「退出」时调用，应先请求守护进程停止。
            icon_factory: 图标工厂，默认 ``pystray.Icon``；测试可注入
                返回 ``None`` 的工厂以验证无图标路径。
        """
        self._on_open = on_open
        self._on_toggle_pause = on_toggle_pause
        self._is_paused = is_paused
        self._on_toggle_autostart = on_toggle_autostart
        self._is_autostart = is_autostart
        self._on_quit = on_quit
        # 无桌面会话时 run() 用该事件替代 pystray 事件循环，保证进程不空转退出。
        self._run_event = threading.Event()
        self._icon: Optional[Any] = None
        # 无托盘后端时保留回调与事件，run() 等待 stop()，监控与界面不受影响。
        if pystray is None:
            return

        menu = pystray.Menu(
            pystray.MenuItem("打开主界面", self._open, default=True),
            pystray.MenuItem(
                lambda _item: "恢复监控" if self._is_paused() else "暂停监控",
                self._toggle_pause,
            ),
            pystray.MenuItem(
                "开机自启动",
                self._toggle_autostart,
                checked=lambda _item: bool(self._is_autostart()),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._quit),
        )
        factory = icon_factory or pystray.Icon
        # 图标初始为离线色；首次探测结果由 watch_loop 异步刷新。
        self._icon = factory(
            "PcPartnerDesk",
            create_tray_image(False),
            APP_NAME,
            menu,
        )

    def set_online(self, online: bool) -> None:
        """按设备在线状态替换托盘图标。

        Args:
            online: 设备当前是否在线。
        """
        icon = self._icon
        if icon is None:
            return
        icon.icon = create_tray_image(bool(online))

    def refresh_menu(self) -> None:
        """请求托盘重新读取菜单文案与勾选状态；无图标时为空操作。"""
        icon = self._icon
        if icon is None:
            return
        icon.update_menu()

    def run(self) -> None:
        """阻塞运行托盘事件循环。

        没有可用图标（例如无桌面会话）时改为等待 :meth:`stop` 或
        :meth:`_quit` 设置的事件，避免主进程立即退出。
        """
        icon = self._icon
        if icon is None:
            self._run_event.wait()
            return
        icon.run()

    def _open(self, *_args: object) -> None:
        """托盘默认动作：打开或前置主窗口。"""
        self._on_open()

    def _toggle_pause(self, *_args: object) -> None:
        """切换暂停 / 恢复监控并刷新菜单文案。"""
        self._on_toggle_pause()
        self.refresh_menu()

    def _toggle_autostart(self, *_args: object) -> None:
        """切换开机自启动并刷新菜单勾选状态。"""
        self._on_toggle_autostart()
        self.refresh_menu()

    def _quit(self, *_args: object) -> None:
        """退出动作：先通知守护进程停止，再结束托盘循环。"""
        self._on_quit()
        self._run_event.set()
        self.stop()

    def stop(self) -> None:
        """停止托盘并释放图标；重复调用安全。"""
        self._run_event.set()
        icon = self._icon
        self._icon = None
        if icon is None:
            return
        try:
            icon.stop()
        except (OSError, RuntimeError):
            # 托盘已由操作系统销毁时 stop 可能抛错；退出路径不再向上抛。
            return
