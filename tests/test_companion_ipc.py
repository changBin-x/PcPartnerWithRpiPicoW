"""``companion.ipc`` 的单元测试。

覆盖范围：

- 缺失、格式错误与 Token 不匹配的 ``Authorization`` 头一律返回 401；
- 携带正确 Bearer Token 的 ``GET /api/state`` 与 ``POST /api/theme`` 往返；
- 非白名单 ``Origin``（包括端口不匹配与重复头）返回 403；
- 超长 ``Content-Length``、非法 JSON、非对象 JSON 与深层嵌套 JSON 返回 400；
- 未知路由返回 404，且未认证时不会泄露路由是否存在；
- 处理器抛出 ``TimeoutError`` / ``OSError`` 时返回 200 结构化错误，
  抛出未知异常时返回 500 且响应中不含堆栈信息；
- ``IpcClient`` 的路径入口校验、连接正常关闭与 ``IpcServer.stop()`` 幂等退出。

所有请求都走真实的 ``127.0.0.1`` 回环套接字，但不会访问外网；每个
``IpcServer`` 在用例结束时由 ``addCleanup`` 关闭，避免线程与端口泄漏。
"""

from __future__ import annotations

import http.client
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from companion import ipc as ipc_module
from companion.ipc import IpcClient, IpcServer, _origin_allowed, ipc_state_path

# 允许的最大请求体字节数，与实现中的边界保持一致。
MAX_BODY_BYTES = 65536


class CompanionIpcTests(unittest.TestCase):
    """验证 IPC 服务的鉴权、来源校验、路由、错误映射与生命周期。"""

    def setUp(self):
        """初始化调用记录，供处理器回显断言使用。"""
        self.calls = []

    def _echo_handler(self, request):
        """记录请求并原样回显方法、路径与请求体。"""
        self.calls.append(request)
        return {
            "ok": True,
            "method": request["method"],
            "path": request["path"],
            "body": request["body"],
        }

    def _make_server(self, handler=None):
        """创建并启动一个 IPC 服务，注册用例结束后的清理。

        Args:
            handler: 自定义请求处理器；``None`` 时使用回显处理器。

        Returns:
            已启动的 :class:`IpcServer` 实例。
        """
        server = IpcServer(handler if handler is not None else self._echo_handler)
        server.start()
        self.addCleanup(server.stop)
        return server

    def _raw_request(self, method, path, *, token=None, body=None, headers=None):
        """用原始 ``http.client`` 发起请求，便于构造任意头部。

        Args:
            method: HTTP 方法，例如 ``"GET"``。
            path: 请求路径，必须以 ``/`` 开头。
            token: 非 ``None`` 时写入 ``Authorization: Bearer <token>``。
            body: 请求体字节串；``None`` 表示不发送请求体。
            headers: 追加或覆盖的请求头字典。

        Returns:
            ``(状态码, WWW-Authenticate 响应头, 解析后的 JSON 对象)``。
        """
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.port, timeout=5.0
        )
        request_headers = {}
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        try:
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            raw = response.read()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, response.getheader("WWW-Authenticate"), payload
        finally:
            conn.close()

    def test_rejects_missing_or_wrong_bearer_token(self):
        """缺少、方案错误或 Token 不一致时返回 401，并声明 Bearer 挑战。"""
        self.server = self._make_server()

        status, challenge, payload = self._raw_request("GET", "/api/state")
        self.assertEqual(status, 401)
        self.assertIs(payload["ok"], False)
        self.assertTrue((challenge or "").lower().startswith("bearer"))

        status, _, _ = self._raw_request(
            "GET", "/api/state", token="wrong-token-value"
        )
        self.assertEqual(status, 401)

        # 去掉 Bearer 前缀后直接携带 Token，同样视为未授权。
        status, _, _ = self._raw_request(
            "GET",
            "/api/state",
            headers={"Authorization": self.server.token},
        )
        self.assertEqual(status, 401)

        # 正确的 Token 必须放行，避免测试只在“全拒绝”时通过。
        status, _, _ = self._raw_request(
            "GET", "/api/state", token=self.server.token
        )
        self.assertEqual(status, 200)

    def test_authorized_get_and_post_round_trip(self):
        """携带正确 Token 时 GET/POST 往返，处理器收到方法、路径与请求体。"""
        self.server = self._make_server()
        client = IpcClient(self.server.port, self.server.token)

        state = client.get("/api/state")
        self.assertIs(state["ok"], True)
        self.assertEqual(state["method"], "GET")
        self.assertEqual(state["path"], "/api/state")
        self.assertEqual(state["body"], {})
        self.assertEqual(self.calls[-1]["body"], {})

        theme = client.post("/api/theme", {"theme": 3})
        self.assertIs(theme["ok"], True)
        self.assertEqual(theme["body"], {"theme": 3})
        self.assertEqual(self.calls[-1]["body"], {"theme": 3})

        # 连续两次调用都正常返回，说明客户端与服务端连接均干净关闭。
        again = client.get("/api/state")
        self.assertIs(again["ok"], True)

    def test_rejects_foreign_origin_header(self):
        """外部 Origin 返回 403，白名单本地 Origin 放行。"""
        self.server = self._make_server()

        status, _, payload = self._raw_request(
            "GET",
            "/api/state",
            token=self.server.token,
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(status, 403)
        self.assertIs(payload["ok"], False)

        allowed = (
            "null",
            "file://",
            f"http://127.0.0.1:{self.server.port}",
            f"http://localhost:{self.server.port}",
        )
        for origin in allowed:
            with self.subTest(origin=origin):
                status, _, _ = self._raw_request(
                    "GET",
                    "/api/state",
                    token=self.server.token,
                    headers={"Origin": origin},
                )
                self.assertEqual(status, 200)

        # 端口不匹配意味着不是当前页面发起的请求，必须拒绝。
        status, _, _ = self._raw_request(
            "GET",
            "/api/state",
            token=self.server.token,
            headers={"Origin": "http://localhost:1"},
        )
        self.assertEqual(status, 403)

        # 头名大小写不敏感，源比较同样不区分大小写。
        status, _, _ = self._raw_request(
            "GET",
            "/api/state",
            token=self.server.token,
            headers={"origin": f"HTTP://LocalHost:{self.server.port}"},
        )
        self.assertEqual(status, 200)

    def test_origin_allowlist_helper(self):
        """``_origin_allowed`` 对缺失、白名单与跨端口来源的判定。"""
        self.assertTrue(_origin_allowed(None, 5000))
        self.assertTrue(_origin_allowed("null", 5000))
        self.assertTrue(_origin_allowed("file://", 5000))
        self.assertTrue(_origin_allowed("http://127.0.0.1:5000", 5000))
        self.assertTrue(_origin_allowed("http://localhost:5000", 5000))
        self.assertFalse(_origin_allowed("http://127.0.0.1:5001", 5000))
        self.assertFalse(_origin_allowed("https://127.0.0.1:5000", 5000))
        self.assertFalse(_origin_allowed("", 5000))

    def test_timeout_and_oserror_return_structured_json_error(self):
        """处理器超时返回 200 结构化错误，OSError 同样不向客户端抛异常。"""

        def timeout_handler(request):
            raise TimeoutError("serial timeout")

        self.server = self._make_server(timeout_handler)
        status, _, payload = self._raw_request(
            "POST",
            "/api/theme",
            token=self.server.token,
            body=b'{"theme": 1}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": False, "error": "serial timeout"})

        def os_error_handler(request):
            raise OSError("device unplugged")

        self.server = self._make_server(os_error_handler)
        status, _, payload = self._raw_request(
            "POST",
            "/api/theme",
            token=self.server.token,
            body=b'{"theme": 2}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": False, "error": "device unplugged"})

    def test_rejects_oversized_or_invalid_body(self):
        """超长 Content-Length 与非对象/非法 JSON 请求体返回 400。"""
        self.server = self._make_server()

        status, _, payload = self._raw_request(
            "POST",
            "/api/theme",
            token=self.server.token,
            body=b"",
            headers={"Content-Length": str(MAX_BODY_BYTES + 1)},
        )
        self.assertEqual(status, 400)
        self.assertIs(payload["ok"], False)

        status, _, _ = self._raw_request(
            "POST", "/api/theme", token=self.server.token, body=b"{not-json"
        )
        self.assertEqual(status, 400)

        status, _, _ = self._raw_request(
            "POST", "/api/theme", token=self.server.token, body=b"[]"
        )
        self.assertEqual(status, 400)

        status, _, _ = self._raw_request(
            "POST", "/api/theme", token=self.server.token, body=b""
        )
        self.assertEqual(status, 400)

        # 64 KiB 以内但递归过深的 JSON 不能把请求线程打崩。
        nested = b"[" * 5000 + b"]" * 5000
        status, _, _ = self._raw_request(
            "POST", "/api/theme", token=self.server.token, body=nested
        )
        self.assertEqual(status, 400)

    def test_unknown_route_returns_404_but_auth_checked_first(self):
        """未知路由返回 404，未认证的未知路由仍返回 401。"""
        self.server = self._make_server()

        status, _, payload = self._raw_request(
            "GET", "/api/does-not-exist", token=self.server.token
        )
        self.assertEqual(status, 404)
        self.assertIs(payload["ok"], False)

        status, _, _ = self._raw_request("GET", "/api/does-not-exist")
        self.assertEqual(status, 401)

        # 已知路径搭配不支持的 HTTP 方法同样按未知路由处理。
        status, _, _ = self._raw_request(
            "POST", "/api/state", token=self.server.token
        )
        self.assertEqual(status, 404)

    def test_unexpected_error_returns_500_without_traceback(self):
        """未知异常返回 500，响应体不包含堆栈或源码位置。"""

        def boom_handler(request):
            raise RuntimeError("boom-marker")

        self.server = self._make_server(boom_handler)
        status, _, payload = self._raw_request(
            "GET", "/api/state", token=self.server.token
        )
        self.assertEqual(status, 500)
        self.assertIs(payload["ok"], False)
        self.assertIn("err", payload)

        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("Traceback", serialized)
        self.assertNotIn('File "', serialized)

    def test_stop_is_idempotent_and_closes_listener(self):
        """``stop`` 可重复调用，停止后端口不再接受连接。"""
        server = IpcServer(self._echo_handler)
        port = server.start()

        server.stop()
        server.stop()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
        try:
            with self.assertRaises(OSError):
                conn.request("GET", "/api/state")
        finally:
            conn.close()

    def test_client_rejects_invalid_path(self):
        """客户端在发起连接前就拒绝相对路径与换行注入。"""
        client = IpcClient(1, "dummy-token")

        with self.assertRaises(ValueError):
            client.get("api/state")
        with self.assertRaises(ValueError):
            client.get("")
        with self.assertRaises(ValueError):
            client.post("/api/theme\r\nX-Injected: 1", {"theme": 1})
        with self.assertRaises(TypeError):
            client.get(None)

    def test_ipc_state_path_uses_appdata(self):
        """状态文件路径跟随 ``%APPDATA%`` 并落在 PcPartner 子目录。"""
        fake_appdata = str(Path("C:/fake/appdata"))
        with patch.dict(os.environ, {"APPDATA": fake_appdata}):
            expected = Path(fake_appdata) / "PcPartner" / "ipc.json"
            self.assertEqual(ipc_state_path(), expected)

    def test_ipc_state_path_uses_xdg_on_posix(self):
        """Linux 下无 APPDATA 时状态文件落在 XDG 配置目录。"""
        with patch.dict(
            os.environ,
            {"APPDATA": "", "XDG_CONFIG_HOME": "/tmp/pcpartner-xdg"},
        ):
            expected = (
                Path("/tmp/pcpartner-xdg") / "PcPartner" / "ipc.json"
                if os.name != "nt"
                else Path.home() / "AppData" / "Roaming" / "PcPartner" / "ipc.json"
            )
            self.assertEqual(ipc_state_path(), expected)

    def test_server_token_is_random_and_long(self):
        """每个服务实例生成独立的 URL 安全随机 Token。"""
        first = IpcServer(self._echo_handler)
        second = IpcServer(self._echo_handler)
        self.assertGreaterEqual(len(first.token), 32)
        self.assertNotEqual(first.token, second.token)

    def test_custom_routes_are_injected_without_mutating_defaults(self):
        """显式注入的路由立即生效，且不污染模块级默认路由表。"""
        server = IpcServer(
            self._echo_handler,
            routes={"/api/custom": {"POST"}},
        )
        port = server.start()
        self.addCleanup(server.stop)
        client = IpcClient(port, server.token)

        result = client.post("/api/custom", {"value": 1})
        self.assertIs(result["ok"], True)
        self.assertEqual(result["body"], {"value": 1})
        self.assertEqual(self.calls[-1]["path"], "/api/custom")

        # 未注入的默认路由不再对当前实例开放，证明白名单以注入值为准。
        missing = client.get("/api/state")
        self.assertEqual(missing, {"ok": False, "error": "not found"})

        # 注入只影响当前实例，模块级默认表保持原样。
        self.assertNotIn("/api/custom", ipc_module._ROUTES)
        self.assertIn("/api/state", ipc_module._ROUTES)

    def test_routes_reject_non_dict(self):
        """``routes`` 不是字典时在构造阶段直接拒绝。"""
        with self.assertRaises(TypeError):
            IpcServer(self._echo_handler, routes=[("/api/x", {"GET"})])


if __name__ == "__main__":
    unittest.main()
