"""Enable remote scheduling only after healing succeeds, with durable safe retries."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from src.config import load_settings
from test_sub2_healer import case, run, state, remote, EMAIL
from test_plus_service import plus, run as run_plus
from teamctl.vendor.oauth_protocol import ProtocolError


CONFIG = dict(enabled=False, interval_seconds=300, concurrency=1)
KEY = "SUB2_HEAL_ENABLE_SCHEDULING"


def enable(case):
    case.healer.configure(**CONFIG, enable_scheduling=True)


def transport(case):
    calls = []

    def set_schedulable(sid, value=True, *, before_request=None):
        assert case.fake.tests == [sid] or case.fake.tests == [sid, sid]
        if before_request is not None and not before_request():
            raise ProtocolError("stopped", code="sub2_push_cancelled")
        calls.append((sid, value))
        row = next(row for row in case.fake.rows if str(row["id"]) == sid)
        row["schedulable"] = value
        return {"code": 0, "data": deepcopy(row)}

    case.fake.set_schedulable = Mock(side_effect=set_schedulable)
    return calls


def test_config_defaults_off_persists_and_old_clients_do_not_reset(case):
    assert case.healer.status()["enable_scheduling"] is False
    transport(case)
    for value in (True, False, True):
        response = case.client.post("/api/sub2/healer/config", json={**CONFIG, "enable_scheduling": value})
        assert response.status_code == 200
        assert response.get_json()["healer"]["enable_scheduling"] is value
        assert load_settings(case.settings.project_root).get_bool(KEY) is value
        assert case.client.get("/api/sub2/healer").get_json()["healer"]["enable_scheduling"] is value
    assert case.client.post("/api/sub2/healer/config", json=CONFIG).status_code == 200
    assert case.healer.status()["enable_scheduling"] is True
    case.fake.set_schedulable.assert_not_called()


@pytest.mark.parametrize("value", [None, "true", "false", 0, 1, [], {}])
def test_invalid_config_is_atomic(case, value):
    enable(case)
    before = case.settings.env_path.read_bytes()
    response = case.client.post("/api/sub2/healer/config", json={**CONFIG, "enable_scheduling": value})
    assert response.status_code == 400
    assert case.settings.env_path.read_bytes() == before


def test_default_preserves_remote_disabled(case):
    calls = transport(case)
    assert run(case)["succeeded"] == 1
    assert not calls and not case.fake.rows[0]["schedulable"]
    assert "保持停用" in state(case)["message"]


@pytest.mark.parametrize("mode", ["heal", "patrol"])
def test_verified_team_original_id_is_enabled_and_reflected_immediately(case, mode):
    enable(case)
    calls = transport(case)
    result = run(case) if mode == "heal" else case.healer.start("patrol", background=False)
    assert result["succeeded"] == 1
    assert calls == [("101", True)]
    assert state(case)["state"] == "healthy" and state(case)["schedulable"] is True
    assert "调度已启用" in state(case)["message"]
    assert case.fake.rows[0]["group_ids"] == [7] and case.fake.rows[0]["priority"] == 17
    assert case.fake.applied[0][0] == "101"


def test_plus_healing_also_enables_original_account_without_team_actions(plus):
    enable(plus)
    calls = transport(plus)
    plus.healer._workspace_probe = Mock(side_effect=AssertionError("no team probe"))
    plus.healer._membership_reader = Mock(side_effect=AssertionError("no membership mutation"))
    assert run_plus(plus, "heal")["succeeded"] == 1
    assert calls == [("101", True)]
    assert state(plus)["schedulable"] is True
    plus.healer._workspace_probe.assert_not_called()
    plus.healer._membership_reader.assert_not_called()


def test_already_schedulable_is_not_written_again(case):
    enable(case)
    calls = transport(case)
    case.fake.rows[0]["schedulable"] = True
    assert run(case)["succeeded"] == 1
    assert not calls and state(case)["schedulable"] is True


@pytest.mark.parametrize("mode", ["sync", "heal", "patrol"])
def test_healthy_disabled_accounts_not_bulk_enabled(case, mode):
    enable(case)
    calls = transport(case)
    case.fake.rows[0].update(status="active", error_message="")
    result = run(case) if mode == "heal" else case.healer.start(mode, background=False)
    assert result["succeeded"] == 0
    assert not calls and not case.fake.applied and not case.fake.tests


@pytest.mark.parametrize("stage", ["quota", "apply", "test", "unknown_test", "failed_test"])
def test_failed_healing_never_enables(case, stage):
    enable(case)
    calls = transport(case)
    error = ProtocolError("temporary", code="network_error")
    if stage == "quota":
        case.healer.matrix._quota_fn.side_effect = error
    elif stage == "apply":
        case.fake.apply_error = error
    elif stage == "test":
        case.fake.test_error = error
    else:
        case.fake.test_result = dict(ok=None if stage == "unknown_test" else False, health="error", message="failed")
    assert run(case)["succeeded"] == 0
    assert not calls and not case.fake.rows[0]["schedulable"]


def test_enable_failure_retries_only_verification_and_scheduling_after_restart(case):
    enable(case)
    calls = transport(case)
    implementation = case.fake.set_schedulable.side_effect
    case.fake.set_schedulable.side_effect = ProtocolError("timeout secret-api-key new-at", code="timeout")
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_verification"
    assert "启用调度未完成" in state(case)["message"]
    assert "secret-api-key" not in str(case.healer.snapshot()) and "new-at" not in str(case.healer.snapshot())
    assert state(case)["last_healed_at"] == ""
    case.healer.settings = load_settings(case.settings.project_root)
    case.fake.set_schedulable.side_effect = implementation
    case.clock.now += 901
    assert run(case)["succeeded"] == 1
    assert calls == [("101", True)]
    assert case.fake.tests == ["101", "101"] and len(case.fake.applied) == 1
    case.healer._token_refresher.assert_called_once()
    case.healer._oauth_fetcher.assert_not_called()


def test_unconfirmed_remote_readback_stays_pending(case):
    enable(case)
    transport(case)
    case.fake.set_schedulable.side_effect = lambda *args, **kwargs: {"code": 0, "data": {"id": 101, "schedulable": True}}
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_verification" and state(case)["schedulable"] is False


@pytest.mark.parametrize("change", ["remote_email", "remote_space", "remote_deleted", "local_deleted", "kicked",
                                     "mapping", "credential", "multi", "rate_limit", "deactivated", "missing_flag"])
def test_identity_or_health_change_during_test_blocks_enable(case, change):
    enable(case)
    calls = transport(case)
    original = case.fake.test_account

    def after_test(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "remote_email":
            case.fake.rows[0]["credentials"]["email"] = "other@example.test"
        elif change == "remote_space":
            case.fake.rows[0]["credentials"]["chatgpt_account_id"] = "different-space"
        elif change == "remote_deleted":
            case.fake.rows.clear()
        elif change == "local_deleted":
            case.db.delete_accounts([case.aid])
        elif change == "kicked":
            case.db.upsert_seat_credential(EMAIL, "space-a", seat_status="kicked")
        elif change == "mapping":
            case.db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="102")
        elif change == "credential":
            case.db.upsert_seat_credential(EMAIL, "space-a", access_token="replacement")
        elif change == "multi":
            case.fake.rows.append(remote("102", "space-b"))
        elif change == "missing_flag":
            del case.fake.rows[0]["schedulable"]
        else:
            case.fake.rows[0]["error_message"] = "429" if change == "rate_limit" else "account_deactivated"
        return result

    case.fake.test_account = after_test
    assert run(case)["succeeded"] == 0
    assert not calls


@pytest.mark.parametrize("change", ["stop", "disable", "config"])
def test_transport_guard_rechecks_after_rate_wait(case, change, monkeypatch):
    enable(case)
    calls = transport(case)
    implementation = case.fake.set_schedulable.side_effect

    def delayed(*args, **kwargs):
        if change == "stop":
            case.healer.stop()
        elif change == "disable":
            case.healer.configure(**CONFIG, enable_scheduling=False)
        else:
            monkeypatch.setenv("SUB2API_API_BASE", "")
            case.settings.update_env({"SUB2API_API_BASE": "https://different.example.test"})
        return implementation(*args, **kwargs)

    case.fake.set_schedulable.side_effect = delayed
    assert run(case)["succeeded"] == 0
    assert not calls and case.fake.rows[0]["schedulable"] is False


def test_switch_off_before_success_preserves_disabled(case):
    enable(case)
    calls = transport(case)
    original = case.fake.test_account

    def after_test(*args, **kwargs):
        result = original(*args, **kwargs)
        case.healer.configure(**CONFIG, enable_scheduling=False)
        return result

    case.fake.test_account = after_test
    assert run(case)["succeeded"] == 1
    assert not calls and case.fake.rows[0]["schedulable"] is False


def test_admin_auth_failure_during_enable_stops_job(case):
    enable(case)
    transport(case)
    case.fake.set_schedulable.side_effect = ProtocolError("denied", code="sub2_http_403", status=403)
    result = run(case)
    assert result["phase"] == "stopped" and result["succeeded"] == 0
    assert "管理接口鉴权失败" in result["last_error"]
    assert state(case)["state"] == "pending_verification"
