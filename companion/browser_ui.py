"""Ubuntu 桌面下的浏览器配置界面。

Linux 上的 pywebview 依赖 WebKitGTK / QtWebEngine，缺少系统组件时窗口无法
创建。本模块改用标准库 HTTP 服务器承载 ``companion/webui``，并把前端原本
交给 pywebview 的调用代理到回环 IPC：Token 只留在服务端，浏览器页面不接触
凭据，也不需要安装任何额外的 GUI 运行库。

服务仅绑定 ``127.0.0.1`` 的随机端口，与守护进程同生命周期。
"""

from __future__ import annotations

import json
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .ipc import IpcClient, MAX_BODY_BYTES

# 注入到 index.html 的桥接层：接口名与 pywebview 的 WebUiBridge 完全一致，
# 因此 webui/app.js 不需要为浏览器模式做任何修改。
_BRIDGE_JS = """
<script>
(function () {
  async function request(path, body) {
    const init = {
      method: body === undefined ? "GET" : "POST",
      headers: { "Accept": "application/json" },
      cache: "no-store",
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json; charset=utf-8";
      init.body = JSON.stringify(body);
    }
    const response = await fetch(path, init);
    if (!response.ok) {
      throw new Error("HTTP " + response.status);
    }
    return response.json();
  }
  window.pywebview = {
    api: {
      get_state: () => request("/api/state"),
      get_cities: () => request("/api/cities"),
      set_paused: (paused) => request("/api/pause", { paused: paused }),
      set_theme: (theme) => request("/api/theme", { theme: theme }),
      save_settings: (payload) => request("/api/settings", payload),
      test_weather: () => request("/api/weather/test", {}),
      probe_device: () => request("/api/device/probe", {}),
      usb_scan: () => request("/api/provision/usb_scan", {}),
      usb_set_wifi: (port, ssid, psk) =>
        request("/api/provision/usb_set_wifi", { port: port, ssid: ssid, psk: psk }),
      softap_connect: (ap_ssid) =>
        request("/api/provision/softap_connect", { ap_ssid: ap_ssid }),
      softap_scan: () => request("/api/provision/softap_scan", {}),
      softap_set_wifi: (ssid, psk, otp) =>
        request("/api/provision/softap_set_wifi", { ssid: ssid, psk: psk, otp: otp }),
      softap_restore: (ap_ssid, previous_ssid) =>
        request("/api/provision/softap_restore", {
          ap_ssid: ap_ssid,
          previous_ssid: previous_ssid || "",
        }),
      run_diagnostics: () => request("/api/diagnostics/run", {}),
      usb_firmware_info: (port) =>
        request("/api/firmware/usb_info", { port: port || "" }),
      flash_firmware: (uf2_path, port) =>
        request("/api/firmware/flash", { uf2_path: uf2_path, port: port || "" }),
      get_firmware_status: () => request("/api/firmware/status"),
      pick_firmware_file: () => Promise.resolve({ ok: false, unsupported: true }),
      close_to_tray: () => Promise.resolve({ ok: true, action: "close_to_tray" }),
      quit_app: () => request("/api/app/quit", {}),
    },
  };
  // 浏览器标签页不是由脚本打开的，window.close() 会被浏览器忽略；用提示页
  // 明确告知用户守护进程仍在运行，避免点击关闭后看起来毫无反应。
  window.close = function () {
    document.body.innerHTML =
      '<div style="padding:48px;text-align:center;color:#e6dfd1;' +
      'font:16px sans-serif">窗口已收起，后台监控仍在运行。<br>' +
      '可以直接关闭此标签页。</div>';
  };
})();
</script>
"""

# 允许提供的静态文件；白名单避免路径穿越，也不需要额外规范化逻辑。
_STATIC_FILES = frozenset(("index.html", "app.js", "styles.css"))
_CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
}


class _BrowserHTTPServer(ThreadingHTTPServer):
    """承载静态页面并代理 API 的回环服务器。"""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        address: tuple[str, int],
        web_root: Path,
        ipc_port: int,
        ipc_token: str,
    ) -> None:
        super().__init__(address, _BrowserRequestHandler)
        self.web_root = web_root
        self.ipc_port = ipc_port
        self.ipc_token = ipc_token


class _BrowserRequestHandler(BaseHTTPRequestHandler):
    """处理浏览器页面的静态资源与 API 代理请求。"""

    server: _BrowserHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "PcPartnerUI/1.0"
    sys_version = ""
    timeout = 10.0

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def log_message(self, fmt: str, *args: Any) -> None:
        """不写访问日志，避免把本地请求细节打到控制台。"""

    def _dispatch(self) -> None:
        """先做 Host 白名单校验，再按 API / 静态资源路由。"""
        expected_host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host", "") != expected_host:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "bad host"})
            return
        path = urlsplit(self.path).path
        if path.startswith("/api/"):
            self._proxy_api(path)
            return
        self._serve_static(path)

    def _proxy_api(self, path: str) -> None:
        """把同源请求转发到带 Bearer Token 的 IPC 服务。"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad length"})
            return

        body: dict[str, Any] = {}
        if self.command == "POST":
            raw = self.rfile.read(length)
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad json"})
                return
            if not isinstance(decoded, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": "body must be an object"}
                )
                return
            body = decoded

        client = IpcClient(self.server.ipc_port, self.server.ipc_token)
        try:
            result = (
                client.get(path)
                if self.command == "GET"
                else client.post(path, body)
            )
        except (OSError, ValueError) as exc:
            self._send_json(HTTPStatus.OK, {"ok": False, "error": str(exc)})
            return
        self._send_json(HTTPStatus.OK, result)

    def _serve_static(self, path: str) -> None:
        """返回白名单内的静态文件，首页注入 pywebview 兼容桥。"""
        name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        if name not in _STATIC_FILES:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        try:
            data = (self.server.web_root / name).read_bytes()
        except OSError:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if name == "index.html":
            html = data.decode("utf-8")
            html = html.replace("</head>", _BRIDGE_JS + "</head>", 1)
            data = html.encode("utf-8")
        self._send_bytes(HTTPStatus.OK, data, _CONTENT_TYPES[name])

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        """发送带统一安全头的响应并关闭连接。"""
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            return


class WebUiServer:
    """浏览器界面的启动与停止句柄。

    生命周期与守护进程一致：``start`` 绑定端口并打开默认浏览器，
    ``stop`` 关闭监听，使页面中的 API 调用立即失效。
    """

    def __init__(self, web_root: Path, ipc_port: int, ipc_token: str) -> None:
        self._web_root = web_root
        self._ipc_port = ipc_port
        self._ipc_token = ipc_token
        self._server: _BrowserHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        """返回浏览器应打开的本地地址。"""
        if self._server is None:
            raise RuntimeError("浏览器界面尚未启动")
        return f"http://127.0.0.1:{self._server.server_port}/"

    def start(self) -> int:
        """绑定随机回环端口并启动服务线程。"""
        if self._server is not None:
            raise RuntimeError("浏览器界面已经启动")
        server = _BrowserHTTPServer(
            ("127.0.0.1", 0), self._web_root, self._ipc_port, self._ipc_token
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="pcpartner-browser-ui",
            daemon=True,
        )
        self._server = server
        self._thread = thread
        try:
            thread.start()
        except BaseException:
            self._server = None
            self._thread = None
            server.server_close()
            raise
        return server.server_port

    def open(self) -> bool:
        """打开默认浏览器；无可用浏览器时打印地址供手动打开。"""
        opened = webbrowser.open(self.url)
        if not opened:
            print(f"请在浏览器打开：{self.url}", file=sys.stderr)
        return opened

    def stop(self) -> None:
        """停止服务并等待线程退出；重复调用安全。"""
        server = self._server
        thread = self._thread
        if server is None:
            return
        self._server = None
        self._thread = None
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
