"""Ubuntu 浏览器界面的端到端测试：静态页面注入与 API 代理。"""

from __future__ import annotations

import http.client
import json
import unittest
from pathlib import Path
from typing import Any

from companion.browser_ui import WebUiServer
from companion.city_db import resource_path
from companion.ipc import IpcServer


class BrowserUiTests(unittest.TestCase):
    """浏览器界面应无需 pywebview 即可提供完整前端与 IPC 调用能力。"""

    def test_serves_index_with_bridge_and_proxies_api(self) -> None:
        """首页注入兼容 pywebview 的桥，API 由服务端带 Token 转发。"""

        def handler(request: dict[str, Any]) -> dict[str, Any]:
            if request["path"] == "/api/state":
                return {"ok": True, "theme": 0}
            return {"ok": True, "received": request["body"]}

        ipc = IpcServer(
            handler,
            routes={
                "/api/state": frozenset(("GET",)),
                "/api/theme": frozenset(("POST",)),
            },
        )
        ipc.start()
        self.addCleanup(ipc.stop)

        web_ui = WebUiServer(
            resource_path("companion/webui"), ipc.port, ipc.token
        )
        port = web_ui.start()
        self.addCleanup(web_ui.stop)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        self.addCleanup(conn.close)

        conn.request("GET", "/")
        response = conn.getresponse()
        html = response.read().decode("utf-8")
        self.assertEqual(response.status, 200)
        self.assertIn("window.pywebview", html)
        self.assertIn("softap_set_wifi", html)
        for token in (
            "usb_firmware_info",
            "flash_firmware",
            "get_firmware_status",
            "pick_firmware_file",
            "/api/firmware/usb_info",
            "/api/firmware/flash",
            "/api/firmware/status",
            "unsupported: true",
        ):
            with self.subTest(token=token):
                self.assertIn(token, html)
        self.assertNotIn(ipc.token, html)

        conn.request("GET", "/api/state")
        response = conn.getresponse()
        self.assertEqual(json.loads(response.read()), {"ok": True, "theme": 0})

        conn.request(
            "POST",
            "/api/theme",
            body=json.dumps({"theme": 2}),
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        self.assertEqual(
            json.loads(response.read()), {"ok": True, "received": {"theme": 2}}
        )

    def test_firmware_routes_are_proxied_with_correct_methods(self) -> None:
        """固件状态走 GET，检测与刷机走 POST，均由服务端带 Token 转发。"""

        def handler(request: dict[str, Any]) -> dict[str, Any]:
            if request["path"] == "/api/firmware/status":
                return {"ok": True, "running": False, "phase": "idle"}
            return {
                "ok": True,
                "path": request["path"],
                "body": request["body"],
            }

        ipc = IpcServer(
            handler,
            routes={
                "/api/firmware/status": frozenset(("GET",)),
                "/api/firmware/usb_info": frozenset(("POST",)),
                "/api/firmware/flash": frozenset(("POST",)),
            },
        )
        ipc.start()
        self.addCleanup(ipc.stop)

        web_ui = WebUiServer(
            resource_path("companion/webui"), ipc.port, ipc.token
        )
        port = web_ui.start()
        self.addCleanup(web_ui.stop)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        self.addCleanup(conn.close)

        conn.request("GET", "/api/firmware/status")
        response = conn.getresponse()
        self.assertEqual(
            json.loads(response.read()),
            {"ok": True, "running": False, "phase": "idle"},
        )

        conn.request(
            "POST",
            "/api/firmware/flash",
            body=json.dumps({"uf2_path": "/tmp/fw.uf2", "port": "COM7"}),
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        self.assertEqual(
            json.loads(response.read()),
            {
                "ok": True,
                "path": "/api/firmware/flash",
                "body": {"uf2_path": "/tmp/fw.uf2", "port": "COM7"},
            },
        )

    def test_rejects_unexpected_host_header(self) -> None:
        """非本机 Host 直接拒绝，避免 DNS 重绑定访问配置接口。"""
        web_ui = WebUiServer(Path("companion/webui"), 1, "token")
        port = web_ui.start()
        self.addCleanup(web_ui.stop)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        self.addCleanup(conn.close)
        conn.request("GET", "/", headers={"Host": "example.com"})
        response = conn.getresponse()
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    unittest.main()
