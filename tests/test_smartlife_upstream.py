import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock
import requests
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from smartlife_session import SmartLifeAuthorization, RENEW_INTERVAL
from auth_errors import AuthError


def response(result, success=True):
    obj = Mock()
    obj.json.return_value = {'success': success, 'result': result}
    return obj


def native_login(uid='owner', sid='new-native'):
    return {'uid': uid, 'sid': sid, 'ecode': 'test-ecode', 'partnerIdentity': 'test-partner',
            'domain': {'mobileMqttsUrl': 'ssl://mqtt.example.invalid:8883'}}


class SmartLifeRenewalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000000
        self.gateways = []
        self.webs = []
        self.native_uid = 'owner'
        self.web_uid = 'owner'
        def gateway(**kwargs):
            obj = Mock()
            obj.device_fingerprint = kwargs.get('device_fingerprint', 'new-independent-device')
            def call(api, version, body):
                if api.endswith('token.create'): return 'owned-native-token'
                if api.endswith('user.get'): return native_login(self.native_uid)
                raise AssertionError('Unexpected native API')
            def saved_call(api, version, body, saved, extra):
                if api.endswith('location.list'): return [{'gid': 9, 'name': 'Home'}]
                if api.endswith('token.info'): return {'applicationName': 'IPC Terminal'}
                if api.endswith('token.login'): return True
                raise AssertionError('Unexpected authorized API')
            obj.call.side_effect = call
            obj.call_with_saved_session.side_effect = saved_call
            self.gateways.append(obj)
            return obj
        def web():
            obj = Mock()
            obj.cookies = requests.cookies.RequestsCookieJar()
            obj.post.side_effect = [response('owned-web-token'),
                response({'uid': self.web_uid, 'sid': 'fresh-web', 'clientId': 'fresh-client'}), response({})]
            self.webs.append(obj)
            return obj
        self.auth = SmartLifeAuthorization(Path(self.temp.name), clock=lambda:self.now,
            gateway_factory=gateway, web_factory=web)
        self.state = {'region':'us','profile':'smart_life','home_id':9,'renewed_at':self.now,
            'web_authorized_at':self.now,'session':{'uid':'owner','sid':'old-native','ecode':'test',
            'partner_identity':'test','mobile_mqtts_url':'ssl://mqtt.example.invalid:8883','device_fingerprint':'bridge-device'}}
        self.auth.write(self.state)
        self.client = Mock()
        self.client.host='protect-us.ismartlife.me'
        self.client.login={'uid':'owner','sid':'old-web'}
        self.client._login_generation=0
        self.client.session_expired=True
        self.client.token=None
        self.client._headers.return_value={}

    def test_renew_web_with_only_our_generated_token_and_same_account(self):
        old=self.client.session
        self.auth.authorize_web(self.client)
        self.assertEqual(self.client.login['sid'],'fresh-web')
        self.assertFalse(self.client.session_expired)
        self.assertEqual(self.client._login_generation,1)
        old.close.assert_called_once()
        auth_calls=self.gateways[0].call_with_saved_session.call_args_list
        approved=[c for c in auth_calls if c.args[0].endswith('token.login')]
        self.assertEqual(approved[0].args[2],{'token':'owned-web-token','homeId':9})
        self.assertEqual(self.webs[0].cookies.get('uid'),'owner')

    def test_native_and_web_renewal_are_both_automatic(self):
        self.auth.authorize_web(self.client,force_native=True)
        state=self.auth.read()
        self.assertEqual(state['session']['sid'],'new-native')
        self.assertEqual(state['session']['device_fingerprint'],'bridge-device')
        self.assertEqual(state['renewed_at'],self.now)
        calls=[c for g in self.gateways for c in g.call_with_saved_session.call_args_list]
        self.assertTrue(any(c.args[0].endswith('token.login') and c.args[2]['token']=='owned-native-token' for c in calls))

    def test_repeated_rollovers_keep_one_stable_device_identity(self):
        self.auth.authorize_web(self.client,force_native=True)
        self.now += RENEW_INTERVAL+1
        self.auth.authorize_web(self.client,force_native=True)
        self.assertEqual(self.client._login_generation,2)
        self.assertEqual(self.auth.read()['session']['device_fingerprint'],'bridge-device')

    def test_reject_native_account_change_before_installing_session(self):
        self.native_uid='someone-else'
        with self.assertRaises(AuthError): self.auth.authorize_web(self.client,force_native=True)
        self.client.save_session.assert_not_called()
        self.assertEqual(self.auth.read()['session']['sid'],'old-native')

    def test_reject_web_account_change_without_replacing_current_session(self):
        self.web_uid='someone-else'
        old=self.client.session
        with self.assertRaises(AuthError): self.auth.authorize_web(self.client)
        self.assertIs(self.client.session,old)
        old.close.assert_not_called()
        self.client.save_session.assert_not_called()
        self.webs[0].close.assert_called_once()

    def test_disallow_different_region(self):
        self.client.host='untrusted.example.invalid'
        with self.assertRaises(AuthError): self.auth.authorize_web(self.client)
        self.assertEqual(len(self.gateways),0)

    def test_failed_disk_write_keeps_working_session(self):
        self.client.save_session.side_effect=OSError('disk unavailable')
        old=self.client.session
        with self.assertRaises(OSError): self.auth.authorize_web(self.client)
        self.assertIs(self.client.session,old)
        self.assertEqual(self.client.login['sid'],'old-web')
        old.close.assert_not_called()

    def test_private_atomic_credentials_and_schedule(self):
        if os.name!='nt':self.assertEqual(self.auth.path.stat().st_mode & 0o777,0o600)
        self.assertFalse(self.auth.due())
        self.now+=RENEW_INTERVAL+1
        self.assertTrue(self.auth.due())
        self.assertEqual(list(self.auth.path.parent.glob('.native-auth-*')),[])

    def test_logout_clears_native_authority(self):
        self.auth.clear()
        self.assertFalse(self.auth.configured())

    def test_initial_setup_binds_account_and_waits_for_home_choice(self):
        token=self.auth.begin_setup('us')
        self.assertEqual(token,'owned-native-token')
        result=self.auth.finish_setup(expected_uid='owner')
        self.assertTrue(result['ok'])
        self.assertIsNone(self.auth.pending)

    def test_saved_australian_alias_migrates_to_europe(self):
        self.auth.write({**self.state, 'region': 'au'})
        self.assertEqual(self.auth.read()['region'], 'eu')
        factory = Mock(wraps=self.auth.gateway_factory)
        self.auth.gateway_factory = factory
        self.auth.gateway(self.auth.read())
        self.assertEqual(factory.call_args.kwargs['region'], 'eu')

    def test_saved_web_session_with_australian_alias_loads_as_europe(self):
        from tuya_client import TuyaClient
        path = Path(self.temp.name) / 'user_old.json'
        path.write_text(json.dumps({'regionId': 'au', 'region': 'eu-central',
            'sessionData': {'serverHost': 'protect-eu.ismartlife.me',
                            'loginResult': {'uid': 'owner'}, 'cookies': []}}))
        client = TuyaClient(Path(self.temp.name))
        self.assertTrue(client.load_latest_session())
        self.assertEqual(client.region_id, 'eu')

    def test_cancelled_or_expired_initial_setup_cannot_finish(self):
        self.auth.begin_setup('us')
        self.now+=301
        with self.assertRaises(AuthError):self.auth.finish_setup()


class IndependentMaintenanceTests(unittest.TestCase):
    def test_native_authority_is_maintained_without_media_watchdog(self):
        import threading
        from smartlife_session import maintain_authorization
        client=Mock()
        client._renew_lock=threading.RLock()
        client.smartlife.configured.return_value=True
        self.assertTrue(maintain_authorization(client))
        client.ensure_session.assert_called_once()
        client.save_session.assert_called_once()

    def test_maintenance_network_error_is_safe_and_does_not_drop_media(self):
        import threading
        from smartlife_session import maintain_authorization
        client=Mock()
        client._renew_lock=threading.RLock()
        client.smartlife.configured.return_value=True
        client.ensure_session.side_effect=requests.Timeout('sensitive-payload')
        self.assertFalse(maintain_authorization(client))
        self.assertNotIn('sensitive',client.last_error)
        client.session.close.assert_not_called()


class LogoutSerializationTests(unittest.TestCase):
    def test_logout_cannot_be_undone_by_an_inflight_renewal(self):
        import threading
        from unittest.mock import patch
        from tuya_client import TuyaClient
        with tempfile.TemporaryDirectory() as td:
            client=TuyaClient(Path(td))
            client.login={'uid':'owner','sid':'old','email':'test@example.invalid'}
            client.smartlife.path.write_text('{}')
            entered,release,logged_out=threading.Event(),threading.Event(),threading.Event()
            def renew(_client):
                entered.set()
                if not release.wait(2):raise RuntimeError('test renewal timed out')
                _client.login={'uid':'owner','sid':'renewed','email':'test@example.invalid'}
                _client.save_session()
            def logout():
                client.logout()
                logged_out.set()
            with patch.object(client.smartlife,'authorize_web',side_effect=renew):
                renewing=threading.Thread(target=client._try_session_relogin)
                renewing.start()
                self.assertTrue(entered.wait(1))
                logging_out=threading.Thread(target=logout)
                logging_out.start()
                self.assertFalse(logged_out.wait(0.05))
                release.set()
                renewing.join(2);logging_out.join(2)
            self.assertTrue(logged_out.is_set())
            self.assertIsNone(client.login)
            self.assertFalse(client.smartlife.configured())
            self.assertEqual(list(Path(td).glob('user_*.json')),[])
