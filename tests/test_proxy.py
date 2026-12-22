"""离线测试：代理池解析、健康路由冷却、本地直连上游转发与 Client 自动换代理。"""
from __future__ import annotations

import base64
import io
import json
import socket
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import requests

from teamctl.client import Client
from teamctl.proxy_chain import ProxyChainManager, _split_endpoint, parse_proxy_lines
from teamctl.proxy_router import ProxyHealthRouter, mask_proxy_url, parse_proxy_pool, probe_proxies


def _free_port(count: int = 1) -> int:
    for _ in range(50):
        with ExitStack() as sockets:
            s = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            if port > 65000:
                continue
            try:
                for offset in range(1, count):
                    extra = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                    extra.bind(("127.0.0.1", port + offset))
            except OSError:
                continue
            return port
    raise OSError("无法分配连续的本地测试端口")


class _FakeUpstreamProxy(BaseHTTPRequestHandler):
    """最简 HTTP 代理（直接返回 JSON，校验 Proxy-Authorization 头）。"""

    expected_auth = ""
    fail_mode = False

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.fail_mode:
            body = b'{"error":"cf challenge"}'
            self.send_response(403)
            self.send_header("cf-mitigated", "challenge")
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        auth = self.headers.get("Proxy-Authorization", "")
        if self.expected_auth and auth != self.expected_auth:
            self.send_response(407)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        body = json.dumps({"ok": True, "path": self.path, "auth_ok": bool(auth)}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProxyTests(unittest.TestCase):
    def test_parse_and_mask(self):
        pool = parse_proxy_pool("127.0.0.1:7897\nhttp://u:secret@1.2.3.4:8080,http://127.0.0.1:7897\n# comment")
        self.assertEqual(pool, ["http://127.0.0.1:7897", "http://u:secret@1.2.3.4:8080"])
        self.assertEqual(mask_proxy_url(pool[1]), "http://u:****@1.2.3.4:8080")
        with self.assertRaises(ValueError):
            parse_proxy_pool("ftp://1.2.3.4:21")

    def test_router_lru_and_cooldown(self):
        now = [100.0]
        rt = ProxyHealthRouter(clock=lambda: now[0])
        pool = ["http://127.0.0.1:1001", "http://127.0.0.1:1002"]

        p1 = rt.pick(pool)
        now[0] += 1.0
        p2 = rt.pick(pool)
        self.assertNotEqual(p1, p2)

        # p1 触发 403 CF 冷却（120s），接下来应该一直选 p2
        rt.record_failure(p1, reason="HTTP 403 (challenge)")
        now[0] += 1.0
        self.assertEqual(rt.pick(pool), p2)
        snap = {x["proxy"]: x for x in rt.snapshot(pool)}
        self.assertFalse(snap[p1]["healthy"])
        self.assertGreater(snap[p1]["cooldown_remaining"], 100)
        self.assertTrue(snap[p2]["healthy"])

        # 冷却结束后恢复
        now[0] += 130.0
        self.assertEqual(rt.pick(pool), p2)  # p2 连续失败=0 < p1 连续失败=1
        rt.record_success(p1, latency_ms=55)
        self.assertEqual(rt.snapshot([p1])[0]["latency_ms"], 55)
        self.assertEqual(rt.snapshot([p1])[0]["consecutive_failures"], 0)

    def test_chain_proxy_forwarding_and_client_failover(self):
        # 1) 启动一个带鉴权的模拟上游代理 + 一个返回 403 CF 的坏代理
        good_port = _free_port()
        bad_port = _free_port()

        class GoodProxy(_FakeUpstreamProxy):
            expected_auth = "Basic dXNlcjpwYXNz"  # user:pass
            fail_mode = False

        class BadProxy(_FakeUpstreamProxy):
            expected_auth = ""
            fail_mode = True

        good_srv = HTTPServer(("127.0.0.1", good_port), GoodProxy)
        bad_srv = HTTPServer(("127.0.0.1", bad_port), BadProxy)
        threading.Thread(target=good_srv.serve_forever, daemon=True).start()
        threading.Thread(target=bad_srv.serve_forever, daemon=True).start()

        base_port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            mgr = ProxyChainManager(Path(td) / "proxy_chain.json")
            try:
                st = mgr.configure(
                    enabled=True,
                    base_port=base_port,
                    upstreams=[f"http://user:pass@127.0.0.1:{good_port}"],
                )
                self.assertTrue(st["running"])
                self.assertEqual(st["local_proxies"], [f"http://127.0.0.1:{base_port}"])

                # 通过本地链式出口访问目标（无认证头），链式代理应自动补上上游 Basic 认证
                resp = requests.get(
                    "http://example.invalid/backend-api/test",
                    proxies={"http": st["local_proxies"][0], "https": st["local_proxies"][0]},
                    timeout=5,
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertTrue(data["ok"])
                self.assertTrue(data["auth_ok"])

                # 2) Client 故障转移：坏代理（403 CF）排前面，应自动冷却并切换到链式好代理
                rt = ProxyHealthRouter()
                bad_url = f"http://127.0.0.1:{bad_port}"
                good_url = st["local_proxies"][0]
                cli = Client(
                    profile={
                        "base_url": "http://example.invalid",
                        "account_id": "test-acc",
                        "proxy_pool": [bad_url, good_url],
                        "transport": "requests",
                        "retries": 2,
                        "qps_delay": 0,
                        "auto_heal": False,
                    },
                    router=rt,
                )
                out = cli.get("/backend-api/test")
                self.assertTrue(out["ok"])
                snap = {x["proxy"]: x for x in rt.snapshot([bad_url, good_url])}
                self.assertFalse(snap[bad_url]["healthy"])
                self.assertTrue(snap[good_url]["healthy"])

                # 3) 并发探活
                pr = probe_proxies([bad_url, good_url], target_url="http://example.invalid/ping", timeout=5, router=rt)
                self.assertEqual(pr["total"], 2)
                self.assertEqual(pr["healthy"], 1)
            finally:
                mgr.stop()
                good_srv.shutdown()
                bad_srv.shutdown()
                good_srv.server_close()
                bad_srv.server_close()

    def test_cli_ensure_chain_skips_if_port_bound(self):
        from teamctl import cli, config as cfg_mod

        port = _free_port()
        with tempfile.TemporaryDirectory() as td:
            chain_file = Path(td) / "proxy_chain.json"
            chain_file.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "first_hop": "",
                        "base_port": port,
                        "upstreams": ["http://user:pass@127.0.0.1:65432"],
                    }
                ),
                encoding="utf-8",
            )
            orig = cfg_mod.PROXY_CHAIN_FILE
            cfg_mod.PROXY_CHAIN_FILE = chain_file
            try:
                mgr = cli._ensure_cli_chain()
                self.assertIsNotNone(mgr)
                assert mgr is not None
                self.assertTrue(mgr.status()["running"])
                # 若端口已被占用（例如 web.py 已运行），不应重复绑定冲突
                self.assertIsNone(cli._ensure_cli_chain())
                mgr.stop()
            finally:
                cfg_mod.PROXY_CHAIN_FILE = orig


class ProxyChainDirectTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.chain_file = Path(td.name) / "proxy_chain.json"
        self.manager = ProxyChainManager(self.chain_file)
        self.addCleanup(self.manager.stop)
        # 只绑定、不监听，确保旧首跳地址不可达，且端口不会被其他测试占用。
        self.first_hop = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.first_hop.bind(("127.0.0.1", 0))
        self.addCleanup(self.first_hop.close)
        self.base_port = _free_port()

    def _start_upstream(self, username="user", password="pass", connect_failures=0):
        auth = "Basic " + base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")

        class AuthProxy(_FakeUpstreamProxy):
            expected_auth = auth

            def do_CONNECT(self):
                self.connection.settimeout(5)
                received_auth = self.headers.get("Proxy-Authorization", "")
                self.server.connect_requests.append((self.path, received_auth))
                if received_auth != self.expected_auth:
                    self.send_response(407)
                    self.end_headers()
                    return
                if len(self.server.connect_requests) <= connect_failures:
                    self.send_response(502)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.flush()
                payload = self.rfile.readline(65536)
                self.wfile.write(payload)
                self.wfile.flush()

        server = HTTPServer(("127.0.0.1", 0), AuthProxy)
        server.connect_requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def _write_legacy_config(self, upstreams):
        self.chain_file.write_text(json.dumps({
            "enabled": True,
            "first_hop": f"http://127.0.0.1:{self.first_hop.getsockname()[1]}",
            "base_port": self.base_port,
            "upstreams": upstreams,
        }), encoding="utf-8")

    def _assert_http(self, port):
        proxy = f"http://127.0.0.1:{port}"
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(
                "http://example.invalid/backend-api/test",
                proxies={"http": proxy, "https": proxy},
                timeout=5,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {
                "ok": True,
                "path": "http://example.invalid/backend-api/test",
                "auth_ok": True,
            })

    def _assert_connect(self, port, expected_status=200):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            with client.makefile("rb") as response:
                client.sendall(b"CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n")
                status = response.readline()
                self.assertEqual(int(status.split()[1]), expected_status)
                while True:
                    line = response.readline()
                    self.assertTrue(line)
                    if line == b"\r\n":
                        break
                if expected_status == 200:
                    payload = b"\x00\x01bidirectional tunnel\xff\n"
                    client.sendall(payload)
                    self.assertEqual(response.read(len(payload)), payload)

    def test_legacy_first_hop_ignored_for_http_and_connect(self):
        upstream = self._start_upstream()
        upstream_url = f"http://user:pass@127.0.0.1:{upstream.server_port}"
        self._write_legacy_config([upstream_url])
        status = self.manager.start_from_config()
        self._assert_http(self.base_port)
        self._assert_connect(self.base_port)
        self.assertEqual(upstream.connect_requests, [("example.invalid:443", "Basic dXNlcjpwYXNz")])
        self.assertEqual(status, {
            "enabled": True,
            "running": True,
            "base_port": self.base_port,
            "upstreams": [upstream_url],
            "masked_upstreams": [f"http://user:****@127.0.0.1:{upstream.server_port}"],
            "local_proxies": [f"http://127.0.0.1:{self.base_port}"],
            "active_count": 1,
            "error": "",
        })
        self.assertNotIn("first_hop", self.manager.load_config())

    def test_restart_reads_legacy_config_without_using_first_hop(self):
        upstream = self._start_upstream()
        self._write_legacy_config([f"127.0.0.1:{upstream.server_port}:user:pass"])
        self.manager.start_from_config()
        self._assert_http(self.base_port)
        self._assert_connect(self.base_port)
        self.manager.stop()
        # 保留磁盘上的旧配置，重新实例化 manager 模拟进程重启。
        self.assertIn("first_hop", json.loads(self.chain_file.read_text(encoding="utf-8")))
        restarted = ProxyChainManager(self.chain_file)
        self.addCleanup(restarted.stop)
        restarted.start_from_config()
        self._assert_http(self.base_port)
        self._assert_connect(self.base_port)
        self.assertEqual(len(upstream.connect_requests), 2)
        self.assertNotIn("first_hop", restarted.status())

    def test_configure_removes_legacy_first_hop_from_saved_config(self):
        self._write_legacy_config(["http://user:pass@127.0.0.1:8080"])
        status = self.manager.configure(
            enabled=False,
            base_port=self.base_port,
            upstreams=["127.0.0.1:8080:user:pass"],
        )
        self.assertEqual(json.loads(self.chain_file.read_text(encoding="utf-8")), {
            "enabled": False,
            "base_port": self.base_port,
            "upstreams": ["http://user:pass@127.0.0.1:8080"],
        })
        self.assertNotIn("first_hop", status)

    def test_multiple_ports_keep_separate_authenticated_upstreams(self):
        first = self._start_upstream()
        second = self._start_upstream(username="other", password="secret")
        self.base_port = _free_port(2)
        status = self.manager.configure(enabled=True, base_port=self.base_port, upstreams=[
            f"127.0.0.1:{first.server_port}:user:pass",
            f"http://other:secret@127.0.0.1:{second.server_port}",
        ])
        self.assertEqual(status["local_proxies"], [
            f"http://127.0.0.1:{self.base_port}",
            f"http://127.0.0.1:{self.base_port + 1}",
        ])
        self.assertEqual(status["active_count"], 2)
        for offset in range(2):
            self._assert_http(self.base_port + offset)
            self._assert_connect(self.base_port + offset)
        self.assertEqual(first.connect_requests, [("example.invalid:443", "Basic dXNlcjpwYXNz")])
        self.assertEqual(second.connect_requests, [("example.invalid:443", "Basic b3RoZXI6c2VjcmV0")])

    def test_connect_retries_once_after_upstream_failure(self):
        upstream = self._start_upstream(connect_failures=1)
        self.manager.configure(enabled=True, base_port=self.base_port, upstreams=[
            f"http://user:pass@127.0.0.1:{upstream.server_port}",
        ])
        self._assert_connect(self.base_port)
        self.assertEqual(upstream.connect_requests, [("example.invalid:443", "Basic dXNlcjpwYXNz")] * 2)

    def test_connect_returns_502_after_two_failed_attempts(self):
        upstream = self._start_upstream(connect_failures=2)
        self.manager.configure(enabled=True, base_port=self.base_port, upstreams=[
            f"http://user:pass@127.0.0.1:{upstream.server_port}",
        ])
        self._assert_connect(self.base_port, expected_status=502)
        self.assertEqual(len(upstream.connect_requests), 2)

    def test_ui_proxy_format_encodes_credentials_and_deduplicates(self):
        raw = "proxy.example:8080:user@name:p@ss:/?#%25+word"
        expected = "http://user%40name:p%40ss%3A%2F%3F%23%2525%2Bword@proxy.example:8080"
        for value in (raw, [raw, expected], json.dumps([raw, expected])):
            with self.subTest(value=value):
                self.assertEqual(parse_proxy_lines(value), [expected])
        host, port, header = _split_endpoint(expected)
        self.assertEqual((host, port), ("proxy.example", 8080))
        token = header.removeprefix("Proxy-Authorization: Basic ").strip()
        self.assertEqual(base64.b64decode(token).decode("utf-8"), "user@name:p@ss:/?#%25+word")

    def test_encoded_credentials_authenticate_http_and_connect(self):
        upstream = self._start_upstream(username="user@name", password="p@ss:/?#%25+word")
        status = self.manager.configure(enabled=True, base_port=self.base_port, upstreams=[
            f"127.0.0.1:{upstream.server_port}:user@name:p@ss:/?#%25+word",
        ])
        self._assert_http(self.base_port)
        self._assert_connect(self.base_port)
        self.assertEqual(status["masked_upstreams"], [f"http://user%40name:****@127.0.0.1:{upstream.server_port}"])

    def test_invalid_upstreams_do_not_expose_password_in_errors(self):
        for value in (
            "proxy.example:invalid:user:private-password",
            "proxy.example:70000:user:private-password",
            "http://user:private-password@proxy.example:invalid",
            "http://user:private-password@[broken:8080",
            "ftp://user:private-password@proxy.example:8080",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as raised:
                    parse_proxy_lines([value])
                self.assertEqual(str(raised.exception), "无效的 HTTP 代理格式")
                self.assertNotIn("private-password", str(raised.exception))

    def test_https_upstream_is_rejected_instead_of_sending_plaintext(self):
        with patch("teamctl.proxy_chain.asyncio.open_connection") as connect:
            with self.assertRaisesRegex(ValueError, "仅支持 HTTP 上游"):
                self.manager.configure(enabled=True, base_port=self.base_port,
                                       upstreams=["https://user:private-password@proxy.example:8443"])
        connect.assert_not_called()
        self.assertFalse(self.chain_file.exists())
        self.assertFalse(self.manager.status()["running"])

    def test_cli_status_omits_first_hop(self):
        from teamctl import cli

        self._write_legacy_config(["http://user:pass@127.0.0.1:8080"])
        args = cli.build_parser().parse_args(["proxy", "status"])
        output = io.StringIO()
        with patch.object(cli.config, "PROXY_CHAIN_FILE", self.chain_file), \
                patch.object(cli.config, "load_profile", return_value={"name": "test"}), \
                patch.object(cli.config, "get_proxy_pool", return_value=[]), redirect_stdout(output):
            self.assertEqual(cli.cmd_proxy(args), 0)
        self.assertNotIn("first_hop", output.getvalue())
        self.assertIn(f"enabled=True base_port={self.base_port} upstreams=1", output.getvalue())


if __name__ == "__main__":
    unittest.main()
