"""内置单进程多端口 HTTP 代理管理器，本机直接连接各端口对应的上游。"""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from .proxy_router import mask_proxy_url

LOGGER = logging.getLogger("proxy_chain")

DEFAULT_BASE_PORT = 31300
MAX_CHAIN_UPSTREAMS = 50
_PIPE_IDLE_TIMEOUT = 300.0


def parse_proxy_lines(raw: Any) -> list[str]:
    if isinstance(raw, list):
        entries = [str(item).strip() for item in raw]
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                entries = [str(item).strip() for item in loaded] if isinstance(loaded, list) else []
            except Exception:
                entries = []
        else:
            entries = [seg.strip() for seg in re.split(r"[\r\n,;]+", text)]

    cleaned: list[str] = []
    for item in entries:
        item = item.strip().strip('"').strip("'")
        if not item or item.startswith("#"):
            continue
        if "://" not in item:
            parts = item.split(":", 3)
            if len(parts) == 4 and not item.startswith("["):
                host, port, username, password = parts
                item = f"http://{quote(username, safe='')}:{quote(password, safe='')}@{host}:{port}"
            else:
                item = f"http://{item}"
        try:
            parsed = urlparse(item)
            port = parsed.port
        except ValueError:
            raise ValueError("无效的 HTTP 代理格式") from None
        if parsed.scheme.lower() == "https":
            raise ValueError("本地转发仅支持 HTTP 上游，请使用 http:// 代理地址；HTTPS 目标网站可通过 CONNECT 访问")
        if parsed.scheme.lower() != "http" or not parsed.hostname or not port:
            raise ValueError("无效的 HTTP 代理格式")
        if item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > MAX_CHAIN_UPSTREAMS:
        raise ValueError(f"单次最多支持 {MAX_CHAIN_UPSTREAMS} 条上游代理")
    return cleaned


def _split_endpoint(url: str) -> tuple[str, int, str]:
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = str(parsed.hostname or "")
    port = int(parsed.port or 80)
    auth_header = ""
    if parsed.username is not None:
        raw_creds = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}".encode("utf-8")
        token = base64.b64encode(raw_creds).decode("ascii")
        auth_header = f"Proxy-Authorization: Basic {token}\r\n"
    return host, port, auth_header


def _is_http_200(status_line: str) -> bool:
    parts = status_line.strip().split()
    return len(parts) >= 2 and parts[0].upper().startswith("HTTP/") and parts[1] == "200"


async def _read_head(reader: asyncio.StreamReader, limit: int = 65536, timeout: float = 30.0) -> bytes:
    data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    if len(data) > limit:
        raise ValueError("HTTP header too large")
    return data


async def _handshake_upstream(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    target: str,
    auth_header: str,
) -> None:
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth_header}\r\n".encode())
    await writer.drain()
    head = await _read_head(reader, timeout=10)
    status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    if not _is_http_200(status):
        raise ConnectionError(f"upstream CONNECT failed: {status}")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=_PIPE_IDLE_TIMEOUT)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream: tuple[str, int, str],
) -> None:
    try:
        head = await _read_head(client_reader)
    except Exception:
        client_writer.close()
        return

    up_reader: asyncio.StreamReader | None = None
    up_writer: asyncio.StreamWriter | None = None
    try:
        first_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        method, _, rest = first_line.partition(" ")
        target = rest.split(" ")[0]
        is_connect = method.upper() == "CONNECT"
        connect_target = ""
        if is_connect:
            host, _, port = target.rpartition(":")
            if not host:
                host, port = target, "443"
            connect_target = f"{host}:{port}"

        max_attempts = 2
        last_exc: Exception | None = None
        for idx in range(max_attempts):
            attempt_writer: asyncio.StreamWriter | None = None
            try:
                attempt_reader, attempt_writer = await asyncio.wait_for(
                    asyncio.open_connection(upstream[0], upstream[1]), timeout=10
                )
                if is_connect:
                    await _handshake_upstream(attempt_reader, attempt_writer, connect_target, upstream[2])
                up_reader, up_writer = attempt_reader, attempt_writer
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt_writer is not None:
                    try:
                        attempt_writer.close()
                    except Exception:
                        pass
                if idx + 1 < max_attempts:
                    await asyncio.sleep(0.3)

        if last_exc is not None or up_reader is None or up_writer is None:
            raise last_exc or ConnectionError("upstream connection failed")

        if is_connect:
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
        else:
            auth = upstream[2].encode()
            forwarded = head.replace(b"\r\n\r\n", b"\r\n" + auth + b"\r\n", 1) if auth else head
            up_writer.write(forwarded)
            await up_writer.drain()

        await asyncio.gather(_pipe(client_reader, up_writer), _pipe(up_reader, client_writer))
    except Exception:
        try:
            client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await client_writer.drain()
        except Exception:
            pass
    finally:
        for w in (client_writer, up_writer):
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass


class ProxyChainManager:
    """单进程后台 asyncio 线程管理 N 个直连上游的本地转发端口。"""

    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._active_proxies: list[str] = []
        self._last_error = ""
        atexit.register(self.stop)

    def load_config(self) -> dict[str, Any]:
        with self._lock:
            cfg: dict[str, Any] = {
                "enabled": False,
                "base_port": DEFAULT_BASE_PORT,
                "upstreams": [],
            }
            if self.config_path.is_file():
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        cfg["enabled"] = bool(raw.get("enabled", False))
                        bp = int(raw.get("base_port") or DEFAULT_BASE_PORT)
                        if 1024 <= bp <= 65000:
                            cfg["base_port"] = bp
                        if isinstance(raw.get("upstreams"), list):
                            cfg["upstreams"] = parse_proxy_lines(raw["upstreams"])
                except Exception:
                    pass
            return cfg

    def status(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.load_config()
            return {
                "enabled": cfg["enabled"],
                "running": bool(self._servers),
                "base_port": cfg["base_port"],
                "upstreams": list(cfg["upstreams"]),
                "masked_upstreams": [mask_proxy_url(u) for u in cfg["upstreams"]],
                "local_proxies": list(self._active_proxies),
                "active_count": len(self._active_proxies),
                "error": self._last_error,
            }

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=runner, name="proxy-chain-loop", daemon=True)
        thread.start()
        ready.wait(timeout=5)
        self._loop = loop
        self._thread = thread
        return loop

    def stop(self) -> dict[str, Any]:
        with self._lock:
            loop = self._loop
            servers = list(self._servers)
            self._servers = []
            self._active_proxies = []
            self._last_error = ""
            if loop is not None and servers and loop.is_running():
                async def _close_all() -> None:
                    for srv in servers:
                        srv.close()
                        try:
                            await srv.wait_closed()
                        except Exception:
                            pass

                try:
                    asyncio.run_coroutine_threadsafe(_close_all(), loop).result(timeout=5)
                except Exception:
                    pass
            return self.status()

    def start_from_config(self) -> dict[str, Any]:
        cfg = self.load_config()
        if not cfg["enabled"] or not cfg["upstreams"]:
            return self.stop()
        return self._start(cfg)

    def _start(self, cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.stop()
            upstreams = cfg["upstreams"]
            if not upstreams:
                return self.status()
            base_port = int(cfg["base_port"])
            loop = self._ensure_loop()

            async def _bind_all() -> tuple[list[asyncio.AbstractServer], list[str]]:
                bound_servers: list[asyncio.AbstractServer] = []
                bound_urls: list[str] = []
                try:
                    for idx, upstream_url in enumerate(upstreams):
                        port = base_port + idx
                        upstream = _split_endpoint(upstream_url)

                        def make_handler(u=upstream):
                            return lambda r, w: _handle_client(r, w, u)

                        srv = await asyncio.start_server(make_handler(), "127.0.0.1", port)
                        bound_servers.append(srv)
                        bound_urls.append(f"http://127.0.0.1:{port}")
                    return bound_servers, bound_urls
                except Exception:
                    for srv in bound_servers:
                        srv.close()
                    raise

            try:
                servers, local_urls = asyncio.run_coroutine_threadsafe(_bind_all(), loop).result(timeout=10)
                self._servers = servers
                self._active_proxies = local_urls
                self._last_error = ""
            except Exception as exc:
                self._last_error = f"启动代理转发失败: {exc}"
                raise ValueError(self._last_error) from exc
            return self.status()

    def configure(
        self,
        *,
        enabled: bool,
        base_port: int = DEFAULT_BASE_PORT,
        upstreams: Any = (),
    ) -> dict[str, Any]:
        try:
            port_num = int(base_port)
        except (TypeError, ValueError) as exc:
            raise ValueError("起始端口必须是整数") from exc
        if port_num < 1024 or port_num > 65000:
            raise ValueError("起始端口必须在 1024 - 65000 之间")
        parsed_upstreams = parse_proxy_lines(upstreams)
        if enabled and not parsed_upstreams:
            raise ValueError("启动代理转发时至少需要填写 1 条上游代理")
        if port_num + max(1, len(parsed_upstreams)) - 1 > 65535:
            raise ValueError("起始端口加上代理数量超过了最大端口号 65535")

        cfg = {
            "enabled": bool(enabled),
            "base_port": port_num,
            "upstreams": parsed_upstreams,
        }
        with self._lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if cfg["enabled"]:
                return self._start(cfg)
            return self.stop()
