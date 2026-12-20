"""Quota precedes remote mutation in repair and manual missing-account delivery."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest

from src import team_bridge
from test_sub2_healer import case, run, state, EMAIL
from test_sub2_revoked_healer import revoked
from test_sub2_missing import configure_missing, run as push_missing
from test_plus_service import plus, current, run as run_plus
from teamctl.vendor.oauth_protocol import ProtocolError


def test_heal_measures_new_token_then_persists_and_pushes_measured_type(case):
    case.db.update_fields(case.aid, chatgpt_account_id='space-a', sub2_account_id='101')
    case.db.upsert_seat_credential(EMAIL, 'space-a', plan_type='chatgptteamplan')
    order = []
    def quota(**kw):
        assert kw['access_token'] == 'new-at' and kw['chatgpt_account_id'] == 'space-a'
        assert not case.fake.applied
        order.append('quota')
        return dict(ok=True, plan_type='business', allowed=False, primary={'remaining_percent': 0})
    case.healer.matrix._quota_fn.side_effect = quota
    case.fake.after_apply = lambda: order.append('apply')
    assert run(case)['succeeded'] == 1
    assert order == ['quota', 'apply']
    assert case.fake.applied[0][1].plan_type == 'business'
    seat = case.db.get_seat_credential(case.cid)
    assert seat['plan_type'] == 'business' and seat['quota_ok'] == 1 and seat['quota_5h_pct'] == 0
    assert case.db.get_account(case.aid)['plan_type'] == 'business'
    assert case.fake.tests == ['101']


def test_quota_failure_retains_rotated_token_and_resumes_without_login(case):
    case.healer.matrix._quota_fn.side_effect = ProtocolError('timeout new-at', code='quota_network_error')
    assert run(case)['failed'] == 1
    assert not case.fake.applied and not case.fake.tests
    assert state(case)['state'] == 'pending_apply' and 'new-at' not in state(case)['message']
    assert case.db.get_seat_credential(case.cid, include_secrets=True)['access_token'] == 'new-at'
    case.clock.now += 901
    case.healer.matrix._quota_fn.side_effect = None
    assert run(case)['succeeded'] == 1
    case.healer._token_refresher.assert_called_once()
    case.healer._oauth_fetcher.assert_not_called()
    assert case.healer.matrix._quota_fn.call_count == 2


def test_verification_retry_does_not_measure_quota_again(case):
    case.fake.test_error = TimeoutError('offline')
    assert run(case)['failed'] == 1 and state(case)['state'] == 'pending_verification'
    case.clock.now += 901
    case.fake.test_error = None
    assert run(case)['succeeded'] == 1
    case.healer.matrix._quota_fn.assert_called_once()


@pytest.mark.parametrize('change', ['delete', 'kick', 'token', 'mapping', 'stop', 'config'])
def test_change_during_quota_prevents_any_remote_write(case, monkeypatch, change):
    monkeypatch.setenv('SUB2API_API_BASE', '')
    def quota(**kw):
        if change == 'delete':
            case.db.delete_accounts([case.aid])
        elif change == 'kick':
            case.db.upsert_seat_credential(EMAIL, 'space-a', seat_status='kicked')
        elif change == 'token':
            case.db.upsert_seat_credential(EMAIL, 'space-a', access_token='newer-token')
        elif change == 'mapping':
            case.db.upsert_seat_credential(EMAIL, 'space-a', sub2_account_id='202')
        elif change == 'stop':
            case.healer.stop()
        else:
            case.settings.update_env({'SUB2API_API_BASE': 'https://changed.example.test'})
        return dict(ok=True, plan_type='business')
    case.healer.matrix._quota_fn.side_effect = quota
    assert run(case)['succeeded'] == 0
    assert not case.fake.applied and not case.fake.tests


def test_token_change_after_measurement_is_not_sent_unmeasured(case):
    case.healer.matrix._quota_fn.return_value = dict(ok=True, plan_type='business')
    previous = case.fake.list_accounts
    def remote():
        if case.healer.matrix._quota_fn.called:
            case.db.upsert_seat_credential(EMAIL, 'space-a', access_token='unmeasured-token')
        return previous()
    case.fake.list_accounts = remote
    assert run(case)['failed'] == 1
    assert not case.fake.applied and state(case)['state'] == 'identity_mismatch'


def test_revoked_quota_failure_resumes_without_repeating_full_recovery(revoked):
    c = revoked
    c.healer.matrix._quota_fn.side_effect = ProtocolError('timeout', code='quota_network_error')
    assert run(c)['failed'] == 1 and state(c)['state'] == 'pending_apply'
    assert c.healer._oauth_fetcher.call_count == 2 and not c.fake.applied
    c.clock.now += 901
    c.healer.matrix._quota_fn.side_effect = None
    c.healer.matrix._quota_fn.return_value = dict(ok=True, plan_type='business')
    assert run(c)['succeeded'] == 1
    assert c.healer._oauth_fetcher.call_count == 2
    assert c.fake.applied[0][1].plan_type == 'business'


def test_new_explicit_revocation_from_quota_schedules_targeted_recovery(case):
    case.healer.matrix._quota_fn.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    assert run(case)['failed'] == 1
    saved = state(case)
    assert saved['state'] == 'needs_relogin' and saved['recovery_code'] == 'token_revoked'
    assert not case.fake.applied
    case.clock.now += 901
    case.healer.matrix._quota_fn.side_effect = None
    case.healer._workspace_probe = Mock(return_value=dict(email=EMAIL, workspace_id='space-a'))
    assert run(case)['succeeded'] == 1
    assert case.healer._oauth_fetcher.call_count == 2


def test_missing_account_is_measured_before_creation(case):
    configure_missing(case)
    case.healer.matrix._quota_fn.return_value = dict(ok=True, plan_type='business')
    assert push_missing(case)['succeeded'] == 1
    sent = case.fake.push_missing_oauth_result.call_args.args[0]
    assert sent.plan_type == 'business'
    case.healer.matrix._quota_fn.assert_called_once_with(access_token='old-at', chatgpt_account_id='space-a', proxy='')


def test_missing_account_quota_failure_never_creates_remote(case):
    configure_missing(case)
    case.healer.matrix._quota_fn.side_effect = ProtocolError('timeout', code='quota_network_error')
    assert push_missing(case)['failed'] == 1
    case.fake.push_missing_oauth_result.assert_not_called()


def test_plus_healing_measures_personal_token_without_team_operations(plus):
    plus.healer._workspace_probe = Mock(side_effect=AssertionError('no Team probe'))
    assert run_plus(plus, 'heal')['succeeded'] == 1
    plus.healer.matrix._quota_fn.assert_called_once_with(access_token='new-at', chatgpt_account_id='personal-a', proxy='')
    assert json.loads(current(plus)['quota_json'])['plan_type'] == 'plus'
    plus.healer._workspace_probe.assert_not_called()


def test_plus_quota_type_drift_blocks_heal_apply(plus):
    plus.healer.matrix._quota_fn.return_value = dict(ok=True, plan_type='business')
    assert run_plus(plus, 'heal')['failed'] == 1
    assert not plus.fake.applied
    assert current(plus)['plan_type'] == 'plus'


@pytest.mark.parametrize('body,code', [
    (json.dumps({'error': {'message': 'x' * 250, 'code': 'token_revoked'}}), 'token_revoked'),
    ('{"error":{"code":"invalid_grant"}}', 'quota_http_401'),
    ('{"error":{"code":"TOKEN_REVOKED"}}', 'quota_http_401'),
    ('{"error":{"code":"invalid_grant","code":"token_revoked"}}', 'quota_http_401')])
def test_quota_transport_retains_only_explicit_revocation_before_truncation(monkeypatch, body, code):
    session = MagicMock()
    session.get.return_value = SimpleNamespace(status_code=401, text=body)
    context = MagicMock()
    context.__enter__.return_value = session
    monkeypatch.setattr(team_bridge, '_cffi_session', lambda: context)
    with pytest.raises(ProtocolError) as err:
        team_bridge.query_codex_quota(access_token='test-at', chatgpt_account_id='space-a')
    assert err.value.code == code and err.value.status == 401
