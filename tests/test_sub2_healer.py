"""Offline healing integration tests: identity, deletion, durable retries and API scope."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from src import webapp
from src.config import load_settings
from src.db import AccountDB, account_id_for_email
from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError

EMAIL = "heal@example.test"


def remote(sid="101", wid="space-a", email=EMAIL, **changes):
    return dict(id=int(sid), platform="openai", type="oauth", status="error", schedulable=False,
                error_message="401 invalid_grant", group_ids=[7], priority=17,
                credentials={"email": email, "chatgpt_account_id": wid}, **changes)


def oauth(**changes):
    return CodexOAuthResult(**(dict(email=EMAIL, account_id="space-a", access_token="new-at",
        refresh_token="new-rt", id_token="new-id", plan_type="team", expires_at="2099-01-01T00:00:00Z",
        last_refresh="now") | changes))


class FakeRemote:
    def __init__(self):
        self.rows = [remote()]
        self.applied = []
        self.tests = []
        self.apply_error = None
        self.test_error = None
        self.test_result = dict(ok=True, health="healthy", message="verified")
        self.after_apply = lambda: None

    def list_accounts(self):
        return deepcopy(self.rows)

    def get_account(self, sid):
        for row in self.rows:
            if str(row["id"]) == sid:
                return deepcopy(row)
        raise ProtocolError("account not found", code="sub2_account_not_found", status=404)

    def apply_oauth_credentials(self, sid, result, *, sync_groups):
        assert sync_groups is False
        if self.apply_error:
            raise self.apply_error
        self.applied.append((sid, result))
        row = next(row for row in self.rows if str(row["id"]) == sid)
        row.update(status="active", error_message="")
        self.after_apply()

    def test_account(self, sid):
        self.tests.append(sid)
        if self.test_error:
            raise self.test_error
        return self.test_result


@pytest.fixture
def case(tmp_path, monkeypatch):
    settings = load_settings(tmp_path)
    settings.env_path.write_text("SUB2API_API_BASE=https://sub2.example.test\nSUB2API_API_KEY=secret-api-key\n"
                                "SUB2_GROUP_IDS=90\nSUB2_HEAL_CONCURRENCY=1\nAUTO_MANAGE_ENABLED=0\n", encoding="utf-8")
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    team_config.save_all({"active": "", "accounts": {}})
    db = AccountDB(settings.db_path)
    db.import_lines(f"{EMAIL}----private-password----JBSWY3DPEHPK3PXP")
    aid = account_id_for_email(EMAIL)
    db.update_fields(aid, team_account_id="space-a", status="success")
    cid = db.upsert_seat_credential(EMAIL, "space-a", seat_status="active", plan_type="team",
                                  refresh_token="old-rt", access_token="old-at", sub2_account_id="101")
    app = webapp.create_app(settings, db=db, start_auto_manager=False, start_proxy_chain=False)
    healer = app.extensions["sub2_healer"]
    fake = FakeRemote()
    healer._client_factory = lambda cfg: fake
    healer._token_refresher = Mock(return_value=oauth())
    healer._oauth_fetcher = Mock(return_value=oauth())
    clock = SimpleNamespace(now=10000.0)
    healer._clock = lambda: clock.now
    yield SimpleNamespace(settings=settings, db=db, aid=aid, cid=cid, app=app, client=app.test_client(),
                          healer=healer, fake=fake, clock=clock)
    healer.close()
    if healer._thread:
        healer._thread.join(5)
    db.close()


def run(case):
    return case.healer.start("heal", ["101"], background=False)


def state(case):
    return case.healer.snapshot()["records"][0]


def test_refresh_updates_original_id_and_preserves_disabled_settings(case):
    result = run(case)
    assert result["succeeded"] == 1
    case.healer._oauth_fetcher.assert_not_called()
    assert len(case.fake.applied) == 1 and case.fake.applied[0][0] == "101"
    assert case.fake.rows[0]["schedulable"] is False
    assert case.fake.rows[0]["group_ids"] == [7] and case.fake.rows[0]["priority"] == 17
    assert state(case)["state"] == "healthy"
    assert case.db.get_seat_credential(case.cid, include_secrets=True)["refresh_token"] == "new-rt"
    assert case.db.get_account(case.aid)["sub2_account_id"] == "101"


def test_confirmed_expired_refresh_uses_targeted_login(case):
    case.healer._token_refresher.side_effect = ProtocolError("expired", code="invalid_grant")
    assert run(case)["succeeded"] == 1
    assert case.healer._oauth_fetcher.call_args.kwargs["target_workspace_id"] == "space-a"
    assert case.db.get_account(case.aid, include_secrets=True)["password"] == "private-password"


@pytest.mark.parametrize("code,status", [("http_429", 429), ("network_error", None)])
def test_transient_refresh_failure_never_relogs(case, code, status):
    case.healer._token_refresher.side_effect = ProtocolError("temporary", code=code, status=status)
    assert run(case)["failed"] == 1
    case.healer._oauth_fetcher.assert_not_called()
    assert not case.fake.applied
    assert state(case)["next_attempt_at"] == 10900


@pytest.mark.parametrize("where", ["remote", "local"])
def test_entire_multi_workspace_email_is_skipped(case, where):
    if where == "remote":
        case.fake.rows.append(remote("102", "space-b"))
    else:
        case.db.upsert_seat_credential(EMAIL, "space-b", seat_status="active")
    assert run(case)["skipped"] == 1
    case.healer._token_refresher.assert_not_called()
    case.healer._oauth_fetcher.assert_not_called()
    assert not case.fake.applied and state(case)["state"] == "multi_workspace"


@pytest.mark.parametrize("deletion", ["account", "seat", "kick", "remote"])
def test_deleted_or_kicked_target_is_never_restored(case, deletion):
    case.healer.start("sync", background=False)
    if deletion == "account":
        case.db.delete_accounts([case.aid])
    elif deletion == "seat":
        case.db.delete_seat_credentials([case.cid])
    elif deletion == "kick":
        case.db.upsert_seat_credential(EMAIL, "space-a", seat_status="kicked")
    else:
        case.fake.rows.clear()
    assert run(case)["skipped"] == 1
    assert not case.fake.applied
    case.healer._token_refresher.assert_not_called()


@pytest.mark.parametrize("change", [{"email": "wrong@example.test"}, {"account_id": "space-other"}])
def test_wrong_oauth_identity_cannot_overwrite_any_credential(case, change):
    case.healer._token_refresher.return_value = oauth(**change)
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "identity_mismatch"
    assert not case.fake.applied
    assert case.db.get_seat_credential(case.cid, include_secrets=True)["refresh_token"] == "old-rt"


def test_verification_timeout_retries_only_test_after_cooldown(case):
    case.fake.test_error = TimeoutError("timeout secret-api-key new-at private-password")
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_verification"
    assert "secret-api-key" not in state(case)["message"] and "new-at" not in state(case)["message"]
    assert run(case)["skipped"] == 1
    case.clock.now += 901
    case.fake.test_error = None
    assert run(case)["succeeded"] == 1
    assert case.healer._token_refresher.call_count == 1 and len(case.fake.applied) == 1
    assert len(case.fake.tests) == 2


def test_apply_timeout_uses_saved_rotated_token_without_second_refresh(case):
    case.fake.apply_error = ProtocolError("timeout", code="sub2_network_error")
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_apply"
    case.db.close()
    case.clock.now += 901
    case.fake.apply_error = None
    assert run(case)["succeeded"] == 1
    assert case.healer._token_refresher.call_count == 1


def test_incomplete_verification_is_never_success(case):
    case.fake.test_result = dict(ok=None, health="pending_verification", message="等待明确完成事件")
    assert run(case)["succeeded"] == 0
    assert state(case)["state"] == "pending_verification"


def test_stop_after_apply_keeps_verification_phase_and_next_run_resumes(case):
    case.fake.after_apply = case.healer.stop
    assert run(case)["phase"] == "stopped"
    assert state(case)["state"] == "pending_verification" and not case.fake.tests
    case.fake.after_apply = lambda: None
    assert run(case)["succeeded"] == 1
    assert len(case.fake.applied) == 1


@pytest.mark.parametrize("body", [{"mode": "heal", "remote_ids": []}, {"mode": "heal"},
                                   {"mode": "heal", "remote_ids": ["../101"]}, {"mode": "patrol"}, []])
def test_api_rejects_empty_or_malformed_selection(case, body):
    assert case.client.post("/api/sub2/healer/run", json=body).status_code == 400
    assert not case.fake.applied


def test_configuration_persists_and_invalid_values_do_not_change_it(case):
    body = dict(enabled=True, interval_seconds=180, concurrency=2)
    assert case.client.post("/api/sub2/healer/config", json=body).status_code == 200
    assert load_settings(case.settings.project_root).get_bool("SUB2_AUTO_PATROL")
    assert case.client.post("/api/sub2/healer/config", json={**body, "enabled": "false"}).status_code == 400
    assert case.healer.status()["enabled"] is True


def test_authentication_and_active_job_mutation_guard(case):
    case.settings.update_env({"WEBUI_PASSWORD": "test-pass"})
    assert case.client.get("/api/sub2/healer").status_code == 401
    assert case.client.post("/login", json={"password": "test-pass"}).status_code == 200
    entered, release = threading.Event(), threading.Event()
    def paused():
        entered.set()
        assert release.wait(5)
        return deepcopy(case.fake.rows)
    case.fake.list_accounts = paused
    try:
        assert case.client.post("/api/sub2/healer/run", json={"mode": "sync"}).status_code == 200
        assert entered.wait(3)
        assert case.client.post("/api/sub2/healer/run", json={"mode": "sync"}).status_code == 409
        assert case.client.post("/api/accounts/import", json={"text": ""}).status_code == 409
        assert case.client.get("/api/sub2/healer").status_code == 200
        with pytest.raises(ValueError, match="自愈"):
            case.healer.scheduler.start_items([case.aid])
    finally:
        release.set()
        case.healer._thread.join(5)
    assert not case.healer.status()["active"]
