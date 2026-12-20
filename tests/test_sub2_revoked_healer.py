"""Only explicit Team revocation invokes the bounded full recovery path."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_sub2_healer import case, run, state, oauth, remote, EMAIL
from test_sub2_heal_client import client_for, sse, account
from src.sub2_bridge import explicit_token_revoked, classify_sub2_account
from teamctl.vendor.oauth_protocol import ProtocolError

REVOKED = 'API returned 401: ' + json.dumps({'error': {
    'message': 'Encountered invalidated oauth token for user, failing request', 'code': 'token_revoked'}, 'status': 401})


@pytest.fixture
def revoked(case, monkeypatch):
    for key in ('SMS_MODE', 'SUB2API_API_BASE'):
        monkeypatch.setenv(key, '')
    case.fake.rows[0]['error_message'] = REVOKED
    case.healer._workspace_probe = Mock(return_value=dict(email=EMAIL, workspace_id='space-a', seats_used=5, seats_entitled=5))
    case.healer.scheduler._sms_client_factory = Mock()
    return case


@pytest.mark.parametrize('value', [REVOKED, 'token_revoked', {'code': 'token_revoked'},
    {'error': {'code': 'token_revoked'}}, json.dumps({'error': {'code': 'token_revoked'}})])
def test_explicit_revocation_code_is_recognized(value):
    assert explicit_token_revoked(value)


@pytest.mark.parametrize('value', ['HTTP 401', 'invalid_grant', 'token_expired', 'token revoked',
    'TOKEN_REVOKED', 'prefix_token_revoked', 'retry token_revoked later', 'network error', '429',
    {'error': {'Code': 'token_revoked'}}, {'error': {'code': 'TOKEN_REVOKED'}},
    '{"error":{"code":"invalid_grant","code":"token_revoked"}}', None])
def test_ambiguous_or_other_errors_do_not_trigger_full_recovery(value):
    assert not explicit_token_revoked(value)


def test_transport_carries_exact_revocation_code_without_accepting_success():
    client, _ = client_for((200, sse({'type': 'error', 'error': REVOKED},
                                   {'type': 'test_complete', 'success': True})))
    result = client.test_account('648')
    assert result['ok'] is False and result['auth_error_code'] == 'token_revoked'
    assert classify_sub2_account(account(error_message=REVOKED))['auth_error_code'] == 'token_revoked'


@pytest.mark.parametrize('field,value', [('temp_unschedulable_reason', '429'),
                                      ('temp_unschedulable_reason', 'account_deactivated')])
def test_revocation_does_not_override_limits_or_deactivation(field, value):
    row = classify_sub2_account(account(error_message=REVOKED, **{field: value}))
    assert 'auth_error_code' not in row


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('error,health', [('429', 'rate_limited'), ('account_deactivated', 'deactivated')])
def test_all_verification_errors_are_checked_before_revocation(reverse, error, health):
    events = [{'type': 'error', 'error': REVOKED}, {'type': 'error', 'error': error}]
    client, _ = client_for((200, sse(*(events[::-1] if reverse else events))))
    result = client.test_account('648')
    assert result['ok'] is False and result['health'] == health
    assert 'auth_error_code' not in result


def test_team_revocation_orders_login_readonly_probe_harvest_apply_test(revoked):
    c = revoked
    order = []
    def login(**kwargs):
        assert kwargs['target_workspace_id'] == 'space-a'
        order.append('login')
        return oauth(access_token='login-' + str(len(order)))
    c.healer._oauth_fetcher.side_effect = login
    c.healer._workspace_probe.side_effect = lambda **kwargs: order.append('probe') or dict(email=EMAIL, workspace_id=kwargs['workspace_id'])
    c.healer.matrix._quota_fn.side_effect = lambda **kwargs: order.append('quota') or dict(ok=True, plan_type='business')
    c.fake.after_apply = lambda: order.append('apply')
    old_test = c.fake.test_account
    c.fake.test_account = lambda *args, **kwargs: order.append('test') or old_test(*args, **kwargs)
    assert run(c)['succeeded'] == 1
    assert order == ['login', 'probe', 'login', 'quota', 'apply', 'test']
    assert c.fake.applied[0][1].access_token == 'login-3'
    assert c.fake.applied[0][1].plan_type == 'business'
    c.healer._token_refresher.assert_not_called()
    c.healer.scheduler._sms_client_factory.assert_not_called()
    assert c.fake.rows[0]['schedulable'] is False and c.fake.rows[0]['group_ids'] == [7]
    assert state(c)['recovery_code'] == '' and state(c)['recovery_attempts'] == 0


def test_phone_required_uses_receiver_once_before_probe_and_exact_harvest(revoked):
    c = revoked
    c.healer._oauth_fetcher.side_effect = [ProtocolError('phone', code='phone_required'), oauth()]
    sms = Mock()
    sms.verify_account_and_fetch_oauth.return_value = SimpleNamespace(oauth=oauth(account_id='personal', plan_type='free'))
    c.healer.scheduler._sms_client_factory.return_value = sms
    assert run(c)['succeeded'] == 1
    sms.verify_account_and_fetch_oauth.assert_called_once()
    assert sms.verify_account_and_fetch_oauth.call_args.kwargs['force'] is True
    sms.close.assert_called_once()
    c.healer._workspace_probe.assert_called_once()
    assert c.fake.applied[0][1].account_id == 'space-a'


def test_protocol_only_preference_never_uses_sms(revoked):
    c = revoked
    c.settings.env_path.write_text(c.settings.env_path.read_text() + '\nSMS_MODE=protocol_only\n')
    c.healer._oauth_fetcher.side_effect = ProtocolError('phone', code='phone_required')
    assert run(c)['failed'] == 1
    c.healer.scheduler._sms_client_factory.assert_not_called()
    assert not c.fake.applied


def test_revocation_during_refresh_also_uses_team_recovery(revoked):
    c = revoked
    c.fake.rows[0]['error_message'] = '401 invalid_grant'
    c.healer._token_refresher.side_effect = ProtocolError('revoked', code='token_revoked', status=401)
    assert run(c)['succeeded'] == 1
    assert c.healer._oauth_fetcher.call_count == 2
    c.healer._workspace_probe.assert_called_once()


def test_verification_revocation_relogs_even_when_remote_detail_is_healthy(revoked):
    c = revoked
    c.fake.rows[0]['error_message'] = '401 invalid_grant'
    answers = iter([dict(ok=False, health='needs_relogin', auth_error_code='token_revoked', message=REVOKED),
                    dict(ok=True, health='healthy', message='verified')])
    c.fake.test_account = lambda *args, **kwargs: next(answers)
    assert run(c)['succeeded'] == 1
    assert c.healer._token_refresher.call_count == 1
    assert c.healer._oauth_fetcher.call_count == 2 and len(c.fake.applied) == 2
    assert state(c)['state'] == 'healthy'


def test_second_revocation_is_bounded_and_durable_across_scan(revoked):
    c = revoked
    c.fake.test_result = dict(ok=False, health='needs_relogin', auth_error_code='token_revoked', message=REVOKED)
    assert run(c)['failed'] == 1
    assert state(c)['recovery_attempts'] == 1
    c.clock.now += 901
    assert run(c)['failed'] == 1
    assert state(c)['recovery_attempts'] == 2
    for _ in range(2):
        c.clock.now += 901
        assert run(c)['failed'] == 1
    assert c.healer._oauth_fetcher.call_count == 4
    assert len(c.fake.applied) == 2 and state(c)['state'] == 'pending_verification'
    c.fake.test_result = dict(ok=True, health='healthy', message='manual repair verified')
    c.clock.now += 901
    assert run(c)['succeeded'] == 1
    assert state(c)['recovery_attempts'] == 0


def test_failed_login_is_bounded_without_any_push(revoked):
    c = revoked
    c.healer._oauth_fetcher.side_effect = ProtocolError('network', code='network_error')
    c.fake.test_result = dict(ok=False, health='needs_relogin', auth_error_code='token_revoked', message=REVOKED)
    for _ in range(4):
        assert run(c)['failed'] == 1
        c.clock.now += 901
    assert c.healer._oauth_fetcher.call_count == 2
    assert not c.fake.applied and state(c)['recovery_attempts'] == 2


@pytest.mark.parametrize('code', ['multi_workspace', 'identity_mismatch', 'membership_unverified'])
def test_probe_failure_never_harvests_or_pushes(revoked, code):
    c = revoked
    c.healer._workspace_probe.side_effect = ProtocolError('unverified', code=code)
    assert run(c)['failed'] == 1
    assert c.healer._oauth_fetcher.call_count == 1
    assert not c.fake.applied
    assert c.db.get_seat_credential(c.cid, include_secrets=True)['access_token'] == 'old-at'


@pytest.mark.parametrize('changes', [dict(email='other@example.test'), dict(account_id='space-b'), dict(plan_type='free')])
def test_wrong_new_identity_is_not_saved_or_pushed(revoked, changes):
    c = revoked
    c.healer._oauth_fetcher.side_effect = [oauth(), oauth(**changes)]
    assert run(c)['failed'] == 1
    assert not c.fake.applied and state(c)['state'] == 'identity_mismatch'


def test_stop_after_probe_does_not_harvest_or_push(revoked):
    c = revoked
    def probe(**kwargs):
        c.healer.stop()
        return dict(email=EMAIL, workspace_id='space-a')
    c.healer._workspace_probe.side_effect = probe
    assert run(c)['phase'] == 'stopped'
    assert c.healer._oauth_fetcher.call_count == 1 and not c.fake.applied


def test_deleted_during_probe_is_not_resurrected(revoked):
    c = revoked
    def probe(**kwargs):
        c.db.delete_accounts([c.aid])
        return dict(email=EMAIL, workspace_id='space-a')
    c.healer._workspace_probe.side_effect = probe
    assert run(c)['failed'] == 1
    assert c.healer._oauth_fetcher.call_count == 1 and not c.fake.applied


def test_apply_timeout_resumes_without_second_login_or_probe(revoked):
    c = revoked
    c.fake.apply_error = TimeoutError('apply timeout')
    assert run(c)['failed'] == 1 and state(c)['state'] == 'pending_apply'
    c.fake.apply_error = None
    c.clock.now += 901
    assert run(c)['succeeded'] == 1
    assert c.healer._oauth_fetcher.call_count == 2
    c.healer._workspace_probe.assert_called_once()


def test_test_timeout_resumes_verification_only(revoked):
    c = revoked
    c.fake.test_error = TimeoutError('test timeout')
    assert run(c)['failed'] == 1
    c.fake.test_error = None
    c.clock.now += 901
    assert run(c)['succeeded'] == 1
    assert c.healer._oauth_fetcher.call_count == 2 and len(c.fake.applied) == 1


def test_conflicting_remote_account_ids_never_login(revoked):
    c = revoked
    c.fake.rows[0]['credentials']['account_id'] = 'different-space'
    assert run(c)['failed'] == 1
    assert not c.fake.applied
    c.healer._oauth_fetcher.assert_not_called()


def test_conflicting_remote_ids_after_final_login_never_push(revoked):
    c = revoked
    calls = []
    def login(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            c.fake.rows[0]['credentials']['account_id'] = 'different-space'
        return oauth()
    c.healer._oauth_fetcher.side_effect = login
    assert run(c)['failed'] == 1
    assert not c.fake.applied and state(c)['state'] == 'identity_mismatch'


def test_pending_apply_rechecks_both_remote_id_fields(revoked):
    c = revoked
    c.fake.apply_error = TimeoutError('apply timeout')
    assert run(c)['failed'] == 1 and state(c)['state'] == 'pending_apply'
    c.fake.apply_error = None
    c.fake.rows[0]['credentials']['account_id'] = 'different-space'
    c.clock.now += 901
    applied = len(c.fake.applied)
    assert run(c)['failed'] == 1
    assert len(c.fake.applied) == applied and state(c)['state'] == 'identity_mismatch'


def test_multi_space_account_never_enters_revoked_flow(revoked):
    c = revoked
    c.fake.rows.append(remote(sid='102', wid='space-b'))
    assert run(c)['skipped'] == 1
    c.healer._oauth_fetcher.assert_not_called()
    c.healer._workspace_probe.assert_not_called()


def test_fresh_login_tokens_are_redacted_from_probe_error(revoked):
    c = revoked
    c.healer._oauth_fetcher.return_value = oauth(access_token='fresh-private-access')
    c.healer._workspace_probe.side_effect = RuntimeError('probe fresh-private-access failed')
    assert run(c)['failed'] == 1
    assert 'fresh-private-access' not in str(c.healer.snapshot())


def test_changed_remote_before_sms_prevents_receiver_call(revoked):
    c = revoked
    def login(**kwargs):
        c.fake.rows[0]['credentials']['chatgpt_account_id'] = 'space-b'
        raise ProtocolError('phone', code='phone_required')
    c.healer._oauth_fetcher.side_effect = login
    assert run(c)['failed'] == 1
    c.healer.scheduler._sms_client_factory.assert_not_called()


def test_wrong_sms_email_is_not_used(revoked):
    c = revoked
    c.healer._oauth_fetcher.side_effect = ProtocolError('phone', code='phone_required')
    sms = Mock()
    sms.verify_account_and_fetch_oauth.return_value = SimpleNamespace(oauth=oauth(email='other@example.test'))
    c.healer.scheduler._sms_client_factory.return_value = sms
    assert run(c)['failed'] == 1
    sms.close.assert_called_once()
    c.healer._workspace_probe.assert_not_called()
    assert not c.fake.applied


@pytest.mark.parametrize('error', ['401', 'invalid_grant', 'token_expired', '429', 'network timeout'])
def test_existing_errors_do_not_enter_team_recovery(revoked, error):
    c = revoked
    c.fake.rows[0]['error_message'] = error
    run(c)
    c.healer._workspace_probe.assert_not_called()
    c.healer.scheduler._sms_client_factory.assert_not_called()
    assert state(c)['recovery_code'] == ''


@pytest.mark.parametrize('replace_id', [False, True])
def test_recovery_does_not_rebind_to_replaced_credentials_across_scan(revoked, replace_id):
    c = revoked
    c.fake.apply_error = TimeoutError('apply timeout')
    assert run(c)['failed'] == 1
    original = c.db.list_sub2_heal_records(c.healer._source())[0]
    with c.db._conn() as conn:
        conn.execute('UPDATE seat_credentials SET id=?,access_token=?,refresh_token=? WHERE id=?',
                     ('replacement-id' if replace_id else c.cid, 'replacement-at', 'replacement-rt', c.cid))
    c.fake.apply_error = None
    c.clock.now += 901
    assert run(c)['skipped'] == 1
    assert not c.fake.applied and state(c)['state'] == 'identity_mismatch'
    saved = c.db.list_sub2_heal_records(c.healer._source())[0]
    assert saved['cred_id'] == c.cid and saved['recovery_credential_hash'] == original['recovery_credential_hash']
    assert 'recovery_credential_hash' not in state(c)
    assert c.healer._oauth_fetcher.call_count == 2


def test_changed_credential_during_final_login_is_not_overwritten(revoked):
    c = revoked
    def login(**kwargs):
        if c.healer._oauth_fetcher.call_count == 2:
            c.db.upsert_seat_credential(EMAIL, 'space-a', access_token='externally-rotated')
        return oauth()
    c.healer._oauth_fetcher.side_effect = login
    assert run(c)['failed'] == 1
    assert not c.fake.applied
    assert c.db.get_seat_credential(c.cid, include_secrets=True)['access_token'] == 'externally-rotated'


@pytest.mark.parametrize('change', ['stop', 'target', 'mode', 'uppercase_mode'])
def test_sms_is_not_submitted_after_preflight_changes(revoked, change):
    c = revoked
    original_list = c.fake.list_accounts
    def changed_list():
        result = original_list()
        if change == 'stop':
            c.healer.stop()
        elif change == 'target':
            c.settings.update_env({'SUB2API_API_BASE': 'https://other.example.test'})
        else:
            c.settings.update_env({'SMS_MODE': 'PROTOCOL_ONLY' if change == 'uppercase_mode' else 'protocol_only'})
        return result
    def login(**kwargs):
        c.fake.list_accounts = changed_list
        raise ProtocolError('phone required', code='phone_required')
    c.healer._oauth_fetcher.side_effect = login
    run(c)
    c.healer.scheduler._sms_client_factory.assert_not_called()
    assert not c.fake.applied


def test_stop_during_sms_client_creation_prevents_submission(revoked):
    c = revoked
    c.healer._oauth_fetcher.side_effect = ProtocolError('phone required', code='phone_required')
    sms = Mock()
    def factory(cfg):
        c.healer.stop()
        return sms
    c.healer.scheduler._sms_client_factory.side_effect = factory
    assert run(c)['phase'] == 'stopped'
    sms.verify_account_and_fetch_oauth.assert_not_called()
    sms.close.assert_called_once()


def test_new_revocation_overrides_old_pending_verification(revoked):
    c = revoked
    c.db.save_sub2_heal_record(c.healer._source(), '101', email=EMAIL, workspace_id='space-a',
                              cred_id=c.cid, state='pending_verification')
    c.fake.test_result = dict(ok=False, health='needs_relogin', message='401 invalid_grant')
    assert run(c)['failed'] == 1
    assert c.healer._oauth_fetcher.call_count == 2
    c.healer._workspace_probe.assert_called_once()
    assert state(c)['recovery_attempts'] == 1


def test_reread_account_material_is_redacted_from_later_login_error(revoked):
    c = revoked
    secret = 'rotated-private-password'
    def login(**kwargs):
        if c.healer._oauth_fetcher.call_count == 1:
            c.db.update_fields(c.aid, password=secret)
            return oauth()
        assert kwargs['password'] == secret
        raise ProtocolError('login failed ' + secret, code='network_error')
    c.healer._oauth_fetcher.side_effect = login
    assert run(c)['failed'] == 1
    assert secret not in str(c.healer.snapshot())
    assert secret not in str(c.db.list_sub2_heal_records(c.healer._source()))


def test_real_refresh_revocation_enters_bounded_flow(revoked, monkeypatch):
    from teamctl.vendor import oauth_protocol
    c = revoked
    c.fake.rows[0]['error_message'] = '401 invalid_grant'
    transport = Mock()
    transport._common_headers.return_value = {}
    transport.post.return_value = SimpleNamespace(status_code=401, text=json.dumps({'error': {'code': 'token_revoked'}}))
    monkeypatch.setattr(oauth_protocol, 'ProtocolSession', Mock(return_value=transport))
    c.healer._token_refresher = oauth_protocol.refresh_oauth_token
    c.healer._oauth_fetcher.side_effect = ProtocolError('phone required', code='phone_required')
    c.settings.update_env({'SMS_MODE': 'protocol_only'})
    c.fake.test_result = dict(ok=False, health='needs_relogin', auth_error_code='token_revoked', message=REVOKED)
    for _ in range(4):
        assert run(c)['failed'] == 1
        c.clock.now += 901
    assert c.healer._oauth_fetcher.call_count == 2
    assert state(c)['recovery_code'] == 'token_revoked' and state(c)['recovery_attempts'] == 2
    c.healer.scheduler._sms_client_factory.assert_not_called()
    assert not c.fake.applied
