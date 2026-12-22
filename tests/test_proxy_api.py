"""Proxy settings API regression tests with isolated configuration and sockets."""
import json
import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.config import load_settings
from src.db import AccountDB
from src.webapp import create_app
from teamctl import config as team_config
from teamctl.proxy_chain import ProxyChainManager


@pytest.fixture
def proxy_api(tmp_path, monkeypatch):
    for key, value in {"WEBUI_PASSWORD": "proxy-test-password", "API_TOKEN": "",
                       "AUTO_MANAGE_ENABLED": "0", "SUB2_AUTO_PATROL": "0", "PROXY_POOL": "[]"}.items():
        monkeypatch.setenv(key, value)
    settings = load_settings(tmp_path)
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    team_config.save_all({"active": "", "accounts": {}})
    db = AccountDB(settings.db_path)
    chain = ProxyChainManager(settings.proxy_chain_path)
    app = create_app(settings, db=db, proxy_chain=chain,
                     start_proxy_chain=False, start_auto_manager=False)
    client = app.test_client()
    assert client.post("/login", json={"password": "proxy-test-password"}).status_code == 200
    for _ in range(50):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if 1024 <= port <= 65000:
            break
    else:
        raise OSError("无法分配本地测试端口")
    yield SimpleNamespace(client=client, app=app, chain=chain, settings=settings, port=port)
    chain.stop()
    app.extensions["sub2_healer"].close()
    db.close()


@pytest.mark.parametrize("legacy_hop", [None, "", "http://127.0.0.1:7897"])
def test_save_starts_direct_upstream_and_updates_pool(proxy_api, legacy_hop):
    case = proxy_api
    body = dict(action="save_and_start", base_port=case.port,
                upstreams_text="# local fixture\nhttp://user:pass@127.0.0.1:65432")
    if legacy_hop is not None:
        body["first_hop"] = legacy_hop
    with patch.object(case.chain, "configure", wraps=case.chain.configure) as configure:
        response = case.client.post("/api/proxy-chain/action", json=body)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["status"]["running"] is True
    assert "first_hop" not in configure.call_args.kwargs
    assert configure.call_args.kwargs["upstreams"] == ["http://user:pass@127.0.0.1:65432"]
    assert case.settings.proxy_pool() == [f"http://127.0.0.1:{case.port}"]
    saved = json.loads(case.settings.proxy_chain_path.read_text(encoding="utf-8"))
    assert not saved.get("first_hop")
    config = case.client.get("/api/settings").get_json()
    assert config["proxy_chain"]["status"]["running"] is True
    assert not config["proxy_chain"]["config"].get("first_hop")


def test_accepts_upstream_list_without_restoring_saved_values(proxy_api):
    case = proxy_api
    response = case.client.post("/api/proxy-chain/action", json=dict(
        action="save_and_start", base_port=case.port, upstreams=["http://127.0.0.1:65432"]))
    assert response.status_code == 200
    assert case.chain.load_config()["upstreams"] == ["http://127.0.0.1:65432"]


@pytest.mark.parametrize("upstreams", ["", [], None, {}, [123]])
def test_empty_or_invalid_input_does_not_restart_saved_proxy(proxy_api, upstreams):
    case = proxy_api
    case.chain.configure(enabled=False, base_port=case.port, upstreams=["http://127.0.0.1:65432"])
    before = case.settings.proxy_chain_path.read_bytes()
    response = case.client.post("/api/proxy-chain/action", json=dict(
        action="save_and_start", base_port=case.port, upstreams_text=upstreams))
    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    assert case.settings.proxy_chain_path.read_bytes() == before
    assert case.chain.status()["running"] is False
    assert case.settings.proxy_pool() == []


def test_proxy_settings_require_login(proxy_api):
    response = proxy_api.app.test_client().post("/api/proxy-chain/action", json=dict(
        action="save_and_start", base_port=proxy_api.port, upstreams_text="http://127.0.0.1:65432"))
    assert response.status_code == 401
    assert proxy_api.chain.status()["running"] is False


def test_https_upstream_returns_safe_actionable_error(proxy_api):
    response = proxy_api.client.post("/api/proxy-chain/action", json=dict(
        action="save_and_start", base_port=proxy_api.port,
        upstreams_text="https://user:private-password@proxy.example:8443"))
    assert response.status_code == 400
    assert "仅支持 HTTP 上游" in response.get_json()["error"]
    assert "private-password" not in response.get_data(as_text=True)
    assert not proxy_api.settings.proxy_chain_path.exists()
