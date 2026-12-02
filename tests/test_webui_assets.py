"""``companion/webui`` 正式前端的静态契约测试。

测试目标（全部为零依赖的静态检查，不需要启动 pywebview 或真实 IPC）：

- 三个前端资源 ``index.html`` / ``styles.css`` / ``app.js`` 必须存在；
- 页面只引用本地样式与脚本，不残留预览专用元素（导演条、任务栏）或
  高德 Key 输入；
- 刷新间隔只提供 0.5 / 1 / 2 秒三档，与 ``ALLOWED_REFRESH_SECONDS`` 一致；
- 网卡、城市、向导与诊断入口使用约定的 DOM ID，供脚本稳定绑定；
- ``app.js`` 覆盖 NOVA 01 单主题、HTML 转义、配对码错误提示与 15 秒配网轮询
  语义（``mode === 1``）；
- ``app.js`` 中每个 ``api().<方法>`` 调用都能在 ``companion/app.py`` 的
  ``WebUiBridge`` 上找到同名方法，避免前端调用幽灵 RPC；
- ``index.html`` 的全部非空标签严格闭合（``meta`` / ``link`` / ``input``
  等空元素不参与配对），保证 WebView2 解析结果可预期。
"""

from __future__ import annotations

import ast
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

# 仓库根目录与前端资源目录。
ROOT = Path(__file__).resolve().parent.parent
WEBUI_DIR = ROOT / "companion" / "webui"
# HTML 中的空元素：没有结束标签，也不参与闭合配对。
VOID_TAGS = frozenset(("meta", "link", "input", "br", "img", "hr"))
# NOVA 01 单主题的英文标识，与固件 ui_theme.c 一致。
THEME_NAMES = ("Nova",)
# 前端必须绑定的全部 WebUiBridge RPC 方法。
REQUIRED_RPC_METHODS = (
    "get_state",
    "get_cities",
    "set_paused",
    "set_theme",
    "save_settings",
    "test_weather",
    "probe_device",
    "usb_scan",
    "usb_set_wifi",
    "softap_connect",
    "softap_scan",
    "softap_set_wifi",
    "softap_restore",
    "run_diagnostics",
    "usb_firmware_info",
    "flash_firmware",
    "get_firmware_status",
    "pick_firmware_file",
    "close_to_tray",
    "quit_app",
)


class _TagBalanceParser(HTMLParser):
    """收集 HTML 标签闭合错误的最小解析器。

    只关心标签配对：开始标签入栈，结束标签必须与栈顶一致；空元素既不入
    栈也不允许出现结束标签。属性值中的 ``<`` 由标准库解析器正确处理，
    不会误判成标签。
    """

    def __init__(self) -> None:
        """初始化空栈与错误列表。"""
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """把非空开始标签压入栈。

        Args:
            tag: 小写标签名。
            attrs: 标签属性列表；本检查器不使用。
        """
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        """忽略自闭合标签（例如 ``<path />``）。

        Args:
            tag: 小写标签名。
            attrs: 标签属性列表；本检查器不使用。
        """
        if tag in VOID_TAGS:
            return

    def handle_endtag(self, tag: str) -> None:
        """校验结束标签与栈顶匹配。

        Args:
            tag: 小写标签名。
        """
        if tag in VOID_TAGS:
            self.errors.append(f"空元素不应出现结束标签：</{tag}>")
            return
        if tag not in self.stack:
            self.errors.append(f"多余的结束标签：</{tag}>")
            return
        while self.stack and self.stack[-1] != tag:
            self.errors.append(f"标签未闭合：<{self.stack.pop()}>")
        if self.stack:
            self.stack.pop()

    def close(self) -> None:
        """结束解析并记录所有仍未闭合的开始标签。"""
        super().close()
        while self.stack:
            self.errors.append(f"标签未闭合：<{self.stack.pop()}>")


def _read_webui(name: str) -> str:
    """读取前端资源文本。

    Args:
        name: 相对 ``companion/webui`` 的文件名。

    Returns:
        文件的 UTF-8 文本。

    Raises:
        FileNotFoundError: 资源文件不存在。
    """
    return (WEBUI_DIR / name).read_text(encoding="utf-8")


def _bridge_methods() -> set[str]:
    """从 ``companion/app.py`` 静态提取 ``WebUiBridge`` 的公开方法集合。

    使用 AST 而不是导入模块，避免测试环境缺少 pywebview 时无法运行，也
    避免任何 GUI 副作用。

    Returns:
        ``WebUiBridge`` 类中全部函数定义名。
    """
    source = (ROOT / "companion" / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "WebUiBridge":
            return {
                child.name
                for child in node.body
                if isinstance(child, ast.FunctionDef)
            }
    raise AssertionError("companion/app.py 中未找到 WebUiBridge 类")


class WebUiAssetsTest(unittest.TestCase):
    """校验正式前端资源与桥接契约。"""

    def test_webui_files_exist(self) -> None:
        """三个前端资源都必须存在且非空。"""
        for name in ("index.html", "styles.css", "app.js"):
            with self.subTest(name=name):
                path = WEBUI_DIR / name
                self.assertTrue(path.is_file(), f"缺少前端资源：{path}")
                self.assertGreater(path.stat().st_size, 0, f"前端资源为空：{path}")

    def test_index_references_local_assets(self) -> None:
        """首页只引用同目录的样式与脚本。"""
        html = _read_webui("index.html")
        self.assertIn('href="styles.css"', html)
        self.assertIn('src="app.js"', html)
        self.assertIn('defer', html)

    def test_index_has_no_preview_only_content(self) -> None:
        """正式页面不包含预览导演条、假任务栏与高德 Key 入口。"""
        html = _read_webui("index.html")
        for forbidden in ("directors", "amap_key_opt", "高德 Key"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, html)

    def test_refresh_options_are_limited_to_three_choices(self) -> None:
        """刷新间隔只有 0.5 / 1 / 2 秒，没有 3 秒或 5 秒选项。"""
        html = _read_webui("index.html")
        for allowed in ('data-refresh="0.5"', 'data-refresh="1"', 'data-refresh="2"'):
            with self.subTest(allowed=allowed):
                self.assertIn(allowed, html)
        for forbidden in ('data-refresh="3"', 'data-refresh="5"'):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, html)
        for forbidden_label in (">3 秒<", ">5 秒<"):
            with self.subTest(forbidden_label=forbidden_label):
                self.assertNotIn(forbidden_label, html)

    def test_required_dom_hooks(self) -> None:
        """网卡、城市、向导、诊断与固件升级入口使用约定 ID。"""
        html = _read_webui("index.html")
        for hook in (
            'id="nicSelect"',
            'id="cityProv"',
            'id="cityCity"',
            'id="wizard"',
            'id="btnDiag"',
            'id="btnFwDetect"',
            'id="fwPath"',
            'id="btnFwPick"',
            'id="btnFwFlash"',
            'id="fwProgressWrap"',
            'id="fwMsg"',
        ):
            with self.subTest(hook=hook):
                self.assertIn(hook, html)

    def test_firmware_card_lives_in_device_view(self) -> None:
        """USB 固件升级卡片必须位于「我的屏幕」视图内。"""
        html = _read_webui("index.html")
        start = html.index('id="v-device"')
        end = html.index('id="v-settings"')
        device_view = html[start:end]
        for hook in (
            'id="fwCard"',
            'id="btnFwDetect"',
            'id="fwPath"',
            'id="btnFwPick"',
            'id="btnFwFlash"',
            'id="fwBar"',
            'id="fwPhase"',
        ):
            with self.subTest(hook=hook):
                self.assertIn(hook, device_view)

    def test_four_views_and_four_wizard_steps(self) -> None:
        """四个主视图与四步向导的结构完整。"""
        html = _read_webui("index.html")
        for view in ("v-dash", "v-device", "v-settings", "v-diag"):
            with self.subTest(view=view):
                self.assertIn(f'id="{view}"', html)
        for step in range(1, 5):
            with self.subTest(step=step):
                self.assertIn(f'data-ws="{step}"', html)
        self.assertEqual(len(re.findall(r'class="wstep(?:\s|")', html)), 4)

    def test_app_js_static_contracts(self) -> None:
        """脚本包含桥接、转义、向导、固件升级与 NOVA 01 单主题的关键契约。"""
        js = _read_webui("app.js")
        for token in (
            "window.pywebview",
            "escHtml",
            "wThemeGrid",
            "bad_otp",
            "mode === 1",
            "THEMES.length === 1",
            "usb_firmware_info",
            "flash_firmware",
            "get_firmware_status",
            "pick_firmware_file",
            "setFirmwareProgress",
            "pollFirmwareStatus",
        ):
            with self.subTest(token=token):
                self.assertIn(token, js)

        block = re.search(r"const THEMES\s*=\s*\[(.*?)\];", js, re.DOTALL)
        self.assertIsNotNone(block, "未找到 THEMES 数组定义")
        names = re.findall(r'en\s*:\s*"([A-Za-z]+)"', block.group(1))
        self.assertEqual(names, list(THEME_NAMES))

    def test_app_js_binds_existing_bridge_methods(self) -> None:
        """脚本里的每个 ``api().<方法>`` 都必须在 WebUiBridge 上存在。"""
        js = _read_webui("app.js")
        called = set(re.findall(r"api\(\)\.([A-Za-z_][A-Za-z0-9_]*)", js))
        self.assertTrue(called, "app.js 未调用任何 pywebview.api 方法")
        bridge = _bridge_methods()

        unknown = sorted(called - bridge)
        self.assertEqual(unknown, [], f"app.js 调用了不存在的桥接方法：{unknown}")

        missing = sorted(set(REQUIRED_RPC_METHODS) - called)
        self.assertEqual(missing, [], f"app.js 未绑定以下桥接方法：{missing}")

    def test_index_tags_are_balanced(self) -> None:
        """静态 HTML 的非空标签必须严格闭合。"""
        parser = _TagBalanceParser()
        parser.feed(_read_webui("index.html"))
        parser.close()
        self.assertEqual(parser.errors, [])

    def test_styles_define_dark_console_tokens(self) -> None:
        """样式表包含深色控制台设计令牌。"""
        css = _read_webui("styles.css")
        self.assertIn("--bg-deep", css)


if __name__ == "__main__":
    unittest.main()
