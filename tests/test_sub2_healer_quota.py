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


@pytest.mark.parametrize('plan', ['business', 'self_serve_business_prolite'])
def test_heal_measures_new_token_then_persists_and_pushes_measured_type(case, plan):
    case.db.update_fields(case.aid, chatgpt_account_id='space-a', sub2_account_id='101')
    case.db.upsert_seat_credential(EMAIL, 'space-a', plan_type='chatgptteamplan')
    order = []
    def quota(**kw):
        assert kw['access_token'] == 'new-at' and kw['chatgpt_account_id'] == 'space-a'
        assert not case.fake.applied
        order.append('quota')
        return dict(ok=True, plan_type=plan, allowed=False, primary={'remaining_percent': 0})
    case.healer.matrix._quota_fn.side_effect = quota
    case.fake.after_apply = lambda: order.append('apply')
    assert run(case)['succeeded'] == 1
    assert order == ['quota', 'apply']
    assert case.fake.applied[0][1].plan_type == plan
    seat = case.db.get_seat_credential(case.cid)
    assert seat['plan_type'] == plan and seat['quota_ok'] == 1 and seat['quota_5h_pct'] == 0
    assert case.db.get_account(case.aid)['plan_type'] == plan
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


@pytest.mark.parametrize('change', ['account_id', 'created_at', 'updated_at', 'recreate'])
def test_full_seat_version_checked_after_remote_reread(case, change):
    previous = case.fake.list_accounts
    changed = False
    def remote():
        nonlocal changed
        if case.healer.matrix._quota_fn.called and not changed:
            changed = True
            with case.db._write_lock, case.db._conn() as conn:
                if change == 'recreate':
                    seat = dict(conn.execute('SELECT * FROM seat_credentials WHERE id=?', (case.cid,)).fetchone())
                    conn.execute('DELETE FROM seat_credentials WHERE id=?', (case.cid,))
                    seat['created_at'] = '2099-01-01T00:00:00Z'
                    conn.execute('INSERT INTO seat_credentials (' + ','.join(seat) + ') VALUES (' +
                                 ','.join('?' for _ in seat) + ')', tuple(seat.values()))
                else:
                    conn.execute(f'UPDATE seat_credentials SET {change}=? WHERE id=?', ('changed', case.cid))
        return previous()
    case.fake.list_accounts = remote
    assert run(case)['failed'] == 1
    assert not case.fake.applied and state(case)['state'] == 'identity_mismatch'


def test_cancel_and_revocation_does_not_schedule_relogin(case):
    def quota(**kw):
        case.healer.stop()
        raise ProtocolError('revoked', code='token_revoked', status=401)
    case.healer.matrix._quota_fn.side_effect = quota
    assert run(case)['skipped'] == 1
    assert state(case)['state'] == 'pending_apply' and state(case)['recovery_code'] == ''
    assert not case.fake.applied


@pytest.mark.parametrize('network', [False, True])
def test_quota_transport_redacts_full_token_before_truncating(monkeypatch, network):
    token = 'SYNTHETIC-SECRET-' * 40
    session, context = MagicMock(), MagicMock()
    context.__enter__.return_value = session
    if network:
        session.get.side_effect = RuntimeError(token)
    else:
        session.get.return_value = SimpleNamespace(status_code=401,
            text=json.dumps({'error': {'message': token, 'code': 'token_revoked'}}))
    monkeypatch.setattr(team_bridge, '_cffi_session', lambda: context)
    with pytest.raises(ProtocolError) as err:
        team_bridge.query_codex_quota(access_token=token, chatgpt_account_id='space-a')
    assert token[:30] not in str(err.value)
    assert err.value.code == ('quota_network_error' if network else 'token_revoked')


@pytest.mark.parametrize('remote_healthy', [False, True])
def test_plus_quota_revocation_relogs_only_plus_and_resumes(plus, remote_healthy):
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    plus.healer._oauth_fetcher.reset_mock()
    plus.healer._workspace_probe = Mock(side_effect=AssertionError('no Team probe'))
    plus.healer.scheduler._sms_client_factory = Mock(side_effect=AssertionError('no Team SMS'))
    plus.healer.matrix._quota_fn.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    assert run_plus(plus, 'heal')['failed'] == 1
    assert state(plus)['state'] == 'needs_relogin' and not plus.fake.applied
    plus.clock.now += 901
    if remote_healthy:
        plus.fake.rows[0].update(status='active', error_message='')
    plus.healer.matrix._quota_fn.side_effect = None
    assert run_plus(plus, 'heal')['succeeded'] == 1
    plus.healer._oauth_fetcher.assert_called_once()
    assert plus.healer._oauth_fetcher.call_args.kwargs['target_workspace_id'] == 'personal-a'
    plus.healer._workspace_probe.assert_not_called()
    plus.healer.scheduler._sms_client_factory.assert_not_called()
    assert state(plus)['recovery_code'] == ''


def test_plus_repeated_quota_revocation_caps_fresh_logins(plus):
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    plus.healer._oauth_fetcher.reset_mock()
    plus.healer.matrix._quota_fn.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    for _ in range(5):
        assert run_plus(plus, 'heal')['succeeded'] == 0
        plus.clock.now += 901
    assert plus.healer._oauth_fetcher.call_count == 2
    assert state(plus)['state'] == 'pending_apply' and state(plus)['recovery_attempts'] == 2
    assert not plus.fake.applied


def test_plus_exhausted_login_attempts_still_verify(plus):
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    plus.healer.matrix._quota_fn.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    assert run_plus(plus, 'heal')['failed'] == 1
    plus.healer._oauth_fetcher.reset_mock()
    plus.healer._oauth_fetcher.side_effect = ProtocolError('offline', code='network_error')
    for _ in range(2):
        plus.clock.now += 901
        assert run_plus(plus, 'heal')['failed'] == 1
    plus.clock.now += 901
    assert run_plus(plus, 'heal')['succeeded'] == 1
    assert plus.fake.tests == ['101']
    assert plus.healer._oauth_fetcher.call_count == 2


@pytest.mark.parametrize('manual_push', [False, True])
def test_plus_manual_new_oauth_ends_old_recovery_atomically(plus, manual_push):
    from test_sub2_healer import oauth
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    plus.healer.matrix._quota_fn.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    assert run_plus(plus, 'heal')['failed'] == 1
    plus.healer._token_refresher.return_value = oauth(email=current(plus)['email'], account_id='personal-a',
        plan_type='plus', access_token='manual-new-at', refresh_token='manual-new-rt')
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    assert state(plus)['state'] == 'pending_apply' and state(plus)['recovery_code'] == ''
    plus.healer.matrix._quota_fn.side_effect = None
    if manual_push:
        assert run_plus(plus, 'push')['succeeded'] == 1
        assert state(plus)['state'] == 'pending_verification'
    plus.healer._oauth_fetcher.reset_mock()
    plus.healer._token_refresher.reset_mock()
    assert run_plus(plus, 'heal')['succeeded'] == 1
    assert len(plus.fake.applied) == 1 and plus.fake.applied[0][1].access_token == 'manual-new-at'
    assert plus.fake.tests == ['101']
    plus.healer._oauth_fetcher.assert_not_called()
    plus.healer._token_refresher.assert_not_called()


def test_plus_oauth_without_sub2_source_still_saves_credentials(plus, monkeypatch):
    monkeypatch.setenv('SUB2API_API_BASE', '')
    plus.settings.update_env({'SUB2API_API_BASE': ''})
    assert run_plus(plus, 'oauth')['succeeded'] == 1
    assert current(plus)['access_token'] == 'new-at'
    assert current(plus)['workspace_id'] == 'personal-a'
    assert not plus.fake.applied
