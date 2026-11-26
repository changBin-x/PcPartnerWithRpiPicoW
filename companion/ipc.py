"""本地回环 HTTP IPC：随机 Bearer Token、Origin 白名单与 JSON 错误映射。

界面进程与后台设备服务运行在同一台 Windows 主机上，二者需要一个稳定的
控制通道：界面读取当前状态（``GET /api/state``）、下发主题切换
（``POST /api/theme``），后台把设备串口或网络异常以结构化 JSON 返回，
而不是让界面解析错误文本。

安全边界按“本机多用户 / 浏览器页面也可能访问回环地址”设计：

* 服务只绑定 ``127.0.0.1`` 的随机空闲端口，不对局域网暴露；
* 每次启动生成 ``secrets.token_urlsafe(32)`` 随机 Token，请求必须携带
  ``Authorization: Bearer <token>``，比较使用 ``hmac.compare_digest``
  避免计时侧信道；
* 携带 ``Origin`` 的浏览器请求只允许沙箱来源 ``null``、``file://`` 与
  当前端口的 ``127.0.0.1`` / ``localhost``，防止恶意网页跨站调用；
* 请求体上限 64 KiB，且必须是 UTF-8 JSON 对象；
* 处理器抛出的 ``TimeoutError`` / ``OSError`` 视为设备暂时不可用，返回
  200 + ``{"ok": false, "error": ...}``；未知异常返回 500 + ``err``，
  只含异常文本，不返回堆栈。

Token 与端口由调用方写入 ``%APPDATA%\\PcPartner\\ipc.json``（路径由
:func:`ipc_state_path` 提供），供同机界面进程发现服务。该文件属于本机
状态而非密钥仓库，写入与权限控制由调用方负责。
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import secrets
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# 请求处理器：接收 ``{"method", "path", "body"}``，返回可直接序列化的字典。
IpcHandler = Callable[[dict[str, Any]], dict[str, Any]]

# 允许的沙箱 / 本地文件来源；带端口的回环来源由 _origin_allowed 动态判定。
_ALLOWED_ORIGINS = frozenset(("null", "file://"))
# 请求体上限，防止异常调用方一次性占用过多内存。
MAX_BODY_BYTES = 65536
# 路由表：路径 -> 允许的 HTTP 方法。方法不匹配与未知路径统一按 404 处理，
# 避免未认证调用方通过 405 探测哪些路径真实存在。
_ROUTES: dict[str, frozenset[str]] = {
    "/api/state": frozenset(("GET",)),
    "/api/theme": frozenset(("POST",)),
}
# 单个连接的最长空闲时间（秒），防止慢速客户端长期占用请求线程。
_REQUEST_TIMEOUT_SECONDS = 10.0
# 服务线程轮询间隔（秒）。默认 0.5 秒会让每次 stop() 多等半秒，这里缩短到
# 0.1 秒，兼顾停止速度与空闲 CPU 占用。
_SERVE_POLL_SECONDS = 0.1


def ipc_state_path() -> Path:
    """返回 IPC 状态文件路径 ``%APPDATA%\\PcPartner\\ipc.json``。

    与 :func:`companion.settings.default_settings_path` 保持相同的回退
    策略：``APPDATA`` 缺失时使用用户目录下的 ``AppData/Roaming``，保证
    路径始终可构造。

    Returns:
        IPC 状态文件的绝对路径；不保证文件或父目录已经存在。
    """
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "PcPartner" / "ipc.json"


def _origin_allowed(origin: str | None, port: int) -> bool:
    """判断请求的 ``Origin`` 是否属于本地白名单。

    未携带 ``Origin`` 的请求放行：命令行工具、测试与同机原生客户端不会
    发送该头，禁止它们会破坏正常集成。浏览器同源策略下，普通网页无法
    伪造 ``Origin``，因此只在头存在时执行校验。

    源比较对 scheme 与 host 不区分大小写（RFC 6454 规定二者大小写
    不敏感），端口必须与当前监听端口完全一致。

    Args:
        origin: ``Origin`` 头的原始值；``None`` 表示请求未携带该头。
        port: IPC 服务当前监听的本地端口。

    Returns:
        来源可信时返回 ``True``，否则返回 ``False``。
    """
    if origin is None:
        return True

    value = origin.strip().lower()
    if not value:
        # 空 Origin 不可能是浏览器同源请求，按不可信处理。
        return False
    if value in _ALLOWED_ORIGINS:
        return True
    return value in (
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    )


class _IpcHTTPServer(ThreadingHTTPServer):
    """只监听回环地址的线程化 HTTP 服务器。

    Attributes:
        handler_fn: 调用方提供的请求处理器。
        ipc_token: 本实例启动时生成的 Bearer Token。
        allowed_routes: 本实例生效的路由白名单。
    """

    # 每个请求一个守护线程：客户端提前断开也不会阻止进程退出。
    daemon_threads = True
    # 关闭地址复用。Windows 的 SO_REUSEADDR 允许其他进程绑定同一端口，
    # 保持 False 可避免随机端口在本进程存活期间被抢占。
    allow_reuse_address = False

    def __init__(
        self,
        handler_fn: IpcHandler,
        token: str,
        allowed_routes: dict[str, frozenset[str]],
    ) -> None:
        """绑定 ``127.0.0.1`` 的随机空闲端口。

        Args:
            handler_fn: 收到合法请求后调用的处理器。
            token: 本实例用于校验 Authorization 的 Bearer Token。
            allowed_routes: 路径到允许方法集合的路由白名单；由
                :class:`IpcServer` 注入，避免依赖模块级可变状态。
        """
        super().__init__(("127.0.0.1", 0), _IpcRequestHandler)
        self.handler_fn = handler_fn
        self.ipc_token = token
        self.allowed_routes = allowed_routes


class _IpcRequestHandler(BaseHTTPRequestHandler):
    """解析单个 IPC 请求并映射为 JSON 响应。"""

    server: _IpcHTTPServer
    # 使用 HTTP/1.1 并显式发送 Content-Length，响应结束后主动关闭连接。
    protocol_version = "HTTP/1.1"
    # 不泄露 Python 版本，只暴露产品级服务器标识。
    server_version = "PcPartnerIPC/1.0"
    sys_version = ""
    timeout = _REQUEST_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        """处理 GET 请求。"""
        self._dispatch()

    def do_POST(self) -> None:
        """处理 POST 请求。"""
        self._dispatch()

    def log_message(self, fmt: str, *args: Any) -> None:
        """丢弃默认访问日志，避免把 Token 或请求细节写入控制台。"""

    def _dispatch(self) -> None:
        """按 Origin、鉴权、路由、请求体、处理器的顺序执行校验。"""
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1:
            # 重复 Origin 头可能被中间层利用来制造解析歧义，直接拒绝。
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "origin not allowed"},
            )
            return
        origin = origins[0] if origins else None
        if not _origin_allowed(origin, self.server.server_port):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "origin not allowed"},
            )
            return

        if not self._is_authorized():
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "unauthorized"},
                {"WWW-Authenticate": "Bearer"},
            )
            return

        path = urlsplit(self.path).path
        methods = self.server.allowed_routes.get(path)
        if methods is None or self.command not in methods:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": "not found"},
            )
            return

        length = self._content_length()
        if length is None:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": "invalid content length"},
            )
            return

        raw = b""
        if length:
            try:
                raw = self.rfile.read(length)
            except (TimeoutError, OSError):
                # 客户端声明了长度却未在超时内发完，属于不可恢复的坏请求。
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "incomplete request body"},
                )
                return
            if len(raw) != length:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "incomplete request body"},
                )
                return

        body: dict[str, Any] = {}
        if self.command == "POST":
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                # RecursionError 由 64 KiB 内的深层嵌套 JSON 触发，必须在此
                # 收敛为 400，不能让请求线程因未捕获异常打印堆栈后断开。
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "invalid json"},
                )
                return
            if not isinstance(decoded, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "body must be a json object"},
                )
                return
            body = decoded

        request = {"method": self.command, "path": path, "body": body}
        try:
            result = self.server.handler_fn(request)
        except (TimeoutError, OSError) as exc:
            # 设备串口 / 网络暂时不可用：业务层可重试，因此仍返回 200。
            self._send_json(
                HTTPStatus.OK,
                {"ok": False, "error": str(exc) or type(exc).__name__},
            )
        except Exception as exc:
            # 未知异常只回传异常文本，绝不把堆栈或文件路径写给客户端。
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "err": str(exc) or type(exc).__name__},
            )
        else:
            self._send_json(HTTPStatus.OK, result)

    def _is_authorized(self) -> bool:
        """校验 ``Authorization: Bearer`` 是否与本实例 Token 一致。

        Returns:
            方案名为 Bearer（大小写不敏感）且 Token 完全一致时返回 ``True``。
        """
        raw = self.headers.get("Authorization")
        if not raw:
            return False
        scheme, _, token = raw.partition(" ")
        if scheme.lower() != "bearer":
            return False
        candidate = token.strip()
        # compare_digest 对非 ASCII 字符串会抛 TypeError，先显式拒绝。
        if not candidate or not candidate.isascii():
            return False
        return hmac.compare_digest(candidate, self.server.ipc_token)

    def _content_length(self) -> int | None:
        """读取并校验 ``Content-Length``。

        Returns:
            合法的请求体长度（缺失按 0 处理）；头部非法、为负数或超过
            ``MAX_BODY_BYTES`` 时返回 ``None``。
        """
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            length = int(raw.strip())
        except (TypeError, ValueError):
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        return length

    def _send_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """发送 JSON 响应并关闭连接。

        Args:
            status: HTTP 状态码。
            payload: 可 JSON 序列化的响应体。
            extra_headers: 需要额外发送的响应头，例如鉴权挑战。
        """
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # 客户端提前断开属于回环 IPC 的常规失败，直接结束该请求。
            return


class IpcServer:
    """管理 IPC HTTP 服务器的启动、端口与 Token 生命周期。

    典型用法::

        server = IpcServer(handle_request)
        server.start()
        write_state(server.port, server.token)
        ...
        server.stop()
    """

    def __init__(
        self,
        handler: IpcHandler,
        *,
        routes: dict[str, set[str] | frozenset[str]] | None = None,
    ) -> None:
        """生成随机 Token，暂不绑定端口。

        Args:
            handler: 收到合法请求后调用的处理器；必须可被多个请求线程并发
                调用，内部共享状态需自行加锁。
            routes: 路由白名单（路径 -> 允许的 HTTP 方法）；``None`` 时使用
                模块级默认 ``_ROUTES``。传入的映射在构造时复制为
                ``frozenset``，不会修改调用方的字典，也不会污染默认表。

        Raises:
            TypeError: ``handler`` 不可调用，或 ``routes`` 不是字典。
        """
        if not callable(handler):
            raise TypeError("handler 必须可调用")
        if routes is not None and not isinstance(routes, dict):
            raise TypeError("routes 必须是字典")
        source = _ROUTES if routes is None else routes
        self._handler = handler
        self._token = secrets.token_urlsafe(32)
        self._routes: dict[str, frozenset[str]] = {
            path: frozenset(methods) for path, methods in source.items()
        }
        self._server: _IpcHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        """返回实际监听的端口。

        Raises:
            RuntimeError: 服务尚未启动。
        """
        if self._server is None:
            raise RuntimeError("IPC 服务尚未启动")
        return self._server.server_port

    @property
    def token(self) -> str:
        """返回本次实例的 Bearer Token。"""
        return self._token

    def start(self) -> int:
        """绑定随机回环端口并在后台线程开始接收请求。

        Returns:
            实际监听的本地端口。

        Raises:
            RuntimeError: 服务已经启动。
            OSError: 回环地址绑定失败。
        """
        if self._server is not None:
            raise RuntimeError("IPC 服务已经启动")

        server = _IpcHTTPServer(self._handler, self._token, self._routes)
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": _SERVE_POLL_SECONDS},
            name="pcpartner-ipc",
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

    def stop(self) -> None:
        """停止接收请求、关闭监听套接字并等待服务线程退出。

        方法可重复调用；未启动或已停止时直接返回。
        """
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


class IpcClient:
    """访问本机 IPC 服务的最小 HTTP 客户端。"""

    def __init__(self, port: int, token: str, *, host: str = "127.0.0.1") -> None:
        """保存连接参数。

        Args:
            port: IPC 服务端口，取值 1..65535。
            token: 服务启动时写入状态文件的 Bearer Token。
            host: 目标主机，默认回环地址；只应在测试或特殊部署中修改。

        Raises:
            TypeError: ``port`` 不是整数。
            ValueError: 端口越界，或 Token 为空 / 含非 ASCII 字符。
        """
        if isinstance(port, bool) or not isinstance(port, int):
            raise TypeError("port 必须是整数")
        if not 1 <= port <= 65535:
            raise ValueError("port 必须在 1..65535 之间")
        if not isinstance(token, str) or not token or not token.isascii():
            raise ValueError("token 必须是非空 ASCII 字符串")
        self._host = host
        self._port = port
        self._token = token

    def get(self, path: str, timeout: float = 3.0) -> dict[str, Any]:
        """发送 GET 请求并返回解析后的 JSON 响应。

        Args:
            path: 以 ``/`` 开头的请求路径。
            timeout: 连接与读取超时（秒）。

        Returns:
            服务端返回的 JSON 对象；响应体为空时返回空字典。

        Raises:
            TypeError: ``path`` 不是字符串。
            ValueError: ``path`` 不以 ``/`` 开头或包含换行。
            OSError: 连接失败或超时。
            ValueError: 响应体不是合法 JSON。
        """
        return self._request("GET", path, None, timeout)

    def post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """发送 JSON POST 请求并返回解析后的 JSON 响应。

        Args:
            path: 以 ``/`` 开头的请求路径。
            body: 请求体字典；``None`` 时发送空对象 ``{}``。
            timeout: 连接与读取超时（秒）。

        Returns:
            服务端返回的 JSON 对象；响应体为空时返回空字典。

        Raises:
            TypeError: ``path`` 不是字符串。
            ValueError: ``path`` 不以 ``/`` 开头或包含换行。
            OSError: 连接失败或超时。
            ValueError: 响应体不是合法 JSON。
        """
        payload = {} if body is None else body
        return self._request("POST", path, payload, timeout)

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        """执行一次 HTTP 往返并解析 JSON 响应。

        Args:
            method: HTTP 方法。
            path: 调用方传入、尚未校验的请求路径。
            body: 需要 JSON 序列化的请求体；``None`` 表示无请求体。
            timeout: 连接与读取超时（秒）。

        Returns:
            解析后的 JSON 对象；空响应体返回 ``{}``。
        """
        target = _validate_path(path)
        data = (
            None
            if body is None
            else json.dumps(body, ensure_ascii=False).encode("utf-8")
        )
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            # 每次调用独立连接，避免残留 keep-alive 连接阻塞服务停止。
            "Connection": "close",
        }
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        conn = http.client.HTTPConnection(
            self._host, self._port, timeout=timeout
        )
        try:
            conn.request(method, target, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()

        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))


def _validate_path(path: str) -> str:
    """校验客户端请求路径，阻止相对路径与 CRLF 请求头注入。

    Args:
        path: 调用方传入的路径。

    Returns:
        原样返回的合法路径。

    Raises:
        TypeError: ``path`` 不是字符串。
        ValueError: 路径为空、不以 ``/`` 开头或包含 CR/LF。
    """
    if not isinstance(path, str):
        raise TypeError("path 必须是字符串")
    if not path.startswith("/"):
        raise ValueError("path 必须以 / 开头")
    if "\r" in path or "\n" in path:
        raise ValueError("path 不能包含换行符")
    return path
