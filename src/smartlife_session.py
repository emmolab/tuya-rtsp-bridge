"""Automatic bridge authorization from an explicitly authorized mobile app session.

Only tokens created by this instance are approved. No API accepts arbitrary
external QR tokens. Native credentials remain server-side and are renewed
before the short-lived web session expires.
"""
from __future__ import annotations
import json
import os
import tempfile
import threading
import time
from pathlib import Path
import requests
from auth_errors import AuthError
from smartlife_native.native_gateway import NativeAppGatewayClient

RENEW_INTERVAL = 12 * 60 * 60

class SmartLifeAuthorization:
    def __init__(self, data_dir: Path, *, clock=time.time, gateway_factory=NativeAppGatewayClient, web_factory=requests.Session):
        self.path = data_dir / 'smartlife_session.json'
        self.clock, self.gateway_factory, self.web_factory = clock, gateway_factory, web_factory
        self.lock = threading.RLock()
        self.pending = None

    def configured(self):
        return self.path.is_file()

    def read(self):
        state = json.loads(self.path.read_text())
        # Older installations stored Australia as an alias for Europe.
        if state.get('region') == 'au':
            state['region'] = 'eu'
        session = state.get('session') or {}
        required = ('sid', 'ecode', 'uid', 'partner_identity', 'mobile_mqtts_url', 'device_fingerprint')
        if not all(isinstance(session.get(k), str) and session[k] for k in required) or type(state.get('home_id')) is not int:
            raise AuthError('session_expired')
        if state.get('profile') not in ('smart_life', 'tuya_smart'):
            raise AuthError('rejected')
        return state

    def write(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.native-auth-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(state, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name): os.unlink(name)

    def due(self):
        if not self.configured(): return False
        state = self.read()
        return self.clock() - float(state.get('web_authorized_at', 0)) >= RENEW_INTERVAL

    def gateway(self, state, *, fresh=False):
        return self.gateway_factory(region=state['region'], app_profile_id=state['profile'],
            device_fingerprint=state['session']['device_fingerprint'])

    @staticmethod
    def session_from_login(login, fingerprint, expected_uid=None):
        if not isinstance(login, dict) or not all(isinstance(login.get(k), str) and login[k] for k in ('sid', 'ecode', 'uid', 'partnerIdentity')):
            raise AuthError('rejected')
        if expected_uid and login['uid'] != expected_uid:
            raise AuthError('rejected')
        mqtt = (login.get('domain') or {}).get('mobileMqttsUrl')
        if not isinstance(mqtt, str) or not mqtt:
            raise AuthError('rejected')
        return {'sid': login['sid'], 'ecode': login['ecode'], 'uid': login['uid'],
            'partner_identity': login['partnerIdentity'], 'mobile_mqtts_url': mqtt,
            'device_fingerprint': fingerprint}

    def renew_native(self, state):
        old = self.gateway(state)
        new = self.gateway(state, fresh=True)
        try:
            token = new.call('thing.m.user.qr.token.create', '1.0', {})
            if not isinstance(token, str) or not token: raise AuthError('rejected')
            old.call_with_saved_session('thing.m.user.qr.token.info', '1.0', {'token': token}, state['session'], {})
            ok = old.call_with_saved_session('thing.m.user.qr.token.login', '2.0',
                {'token': token, 'homeId': state['home_id']}, state['session'], {})
            if ok is not True: raise AuthError('rejected')
            login = new.call('thing.m.user.qr.token.user.get', '1.0', {'token': token})
            session = self.session_from_login(login, new.device_fingerprint, state['session']['uid'])
            homes = new.call_with_saved_session('tuya.m.location.list', '2.1', {}, session, {})
            if not any(isinstance(h, dict) and h.get('gid') == state['home_id'] for h in homes or []):
                raise AuthError('rejected')
            state = {**state, 'session': session, 'renewed_at': self.clock()}
            self.write(state)
            return state
        finally:
            old.session.close()
            new.session.close()

    def authorize_web(self, client, *, force_native=False):
        # Called under the client's renewal lock; this lock protects the native
        # credential file and coalesces manual/background renewal requests.
        from tuya_client import REGIONS
        with self.lock:
            state = self.read()
            if state['region'] not in REGIONS or client.host != REGIONS[state['region']]['host']:
                raise AuthError('rejected')
            expected = (client.login or {}).get('uid')
            if expected and expected != state['session']['uid']:
                raise AuthError('rejected')
            if force_native or self.clock() - float(state.get('renewed_at', 0)) >= RENEW_INTERVAL:
                state = self.renew_native(state)
            app = self.gateway(state)
            web = self.web_factory()
            installed = False
            try:
                origin = 'https://' + client.host
                headers = client._headers('/login')
                web.get(origin + '/login', timeout=20).raise_for_status()
                response = web.post(origin + '/api/login/security/QCtoken', headers=headers, timeout=20)
                response.raise_for_status()
                body = response.json()
                token = body.get('result')
                if not body.get('success') or not isinstance(token, str) or not token:
                    raise AuthError('rejected')
                # This token was just issued into this web session on an allowed
                # regional host. Never authorize a caller-supplied token.
                app.call_with_saved_session('thing.m.user.qr.token.info', '1.0', {'token': token}, state['session'], {})
                ok = app.call_with_saved_session('thing.m.user.qr.token.login', '2.0',
                    {'token': token, 'homeId': state['home_id']}, state['session'], {})
                if ok is not True: raise AuthError('rejected')
                response = web.post(origin + '/api/login/poll', json={'token': token}, headers=headers, timeout=20)
                response.raise_for_status()
                body = response.json()
                login = body.get('result')
                if not body.get('success') or not isinstance(login, dict) or login.get('uid') != state['session']['uid'] or not login.get('sid'):
                    raise AuthError('rejected')
                for key in ('uid', 'clientId'):
                    if login.get(key): web.cookies.set(key, str(login[key]), domain=client.host, path='/')
                valid = web.post(origin + '/api/customized/web/app/info', headers=client._headers('/playback'), timeout=20)
                valid.raise_for_status()
                if not valid.json().get('success'): raise AuthError('session_expired')
                previous_session, previous_login, previous_time = client.session, client.login, client.authenticated_at
                client.session, client.login = web, login
                client.authenticated_at = self.clock()
                try:
                    client.save_session()
                except Exception:
                    client.session, client.login, client.authenticated_at = previous_session, previous_login, previous_time
                    raise
                installed = True
                previous_session.close()
                client.session_expired = False
                client.last_error = None
                client.token = None
                client._login_generation += 1
                state['web_authorized_at'] = self.clock()
                self.write(state)
                return login
            finally:
                app.session.close()
                if not installed: web.close()

    def begin_setup(self, region, profile='smart_life'):
        with self.lock:
            if profile not in ('smart_life', 'tuya_smart'): raise AuthError('rejected')
            if self.pending:
                self.pending['gateway'].session.close()
                self.pending = None
            app = self.gateway_factory(region=region, app_profile_id=profile)
            try:
                token = app.call('thing.m.user.qr.token.create', '1.0', {})
                if not isinstance(token, str) or not token: raise AuthError('rejected')
                self.pending = {'gateway': app, 'token': token, 'region': region,
                    'profile': profile, 'expires': self.clock() + 300}
                return token
            except Exception:
                app.session.close()
                raise

    def finish_setup(self, expected_uid=None, home_id=None):
        with self.lock:
            pending = self.pending
            if not pending or pending['expires'] < self.clock(): raise AuthError('verification_expired')
            app = pending['gateway']
            if 'session' not in pending:
                login = app.call('thing.m.user.qr.token.user.get', '1.0', {'token': pending['token']})
                session = self.session_from_login(login, app.device_fingerprint, expected_uid)
                homes = app.call_with_saved_session('tuya.m.location.list', '2.1', {}, session, {})
                pending['session'], pending['homes'] = session, homes
            homes = pending['homes']
            if len(homes) > 1 and home_id is None:
                return {'homes': [{'id': h['gid'], 'name': h.get('name') or str(h['gid'])} for h in homes]}
            chosen = next((h for h in homes if home_id is None or h.get('gid') == home_id), None)
            if not chosen or type(chosen.get('gid')) is not int: raise AuthError('rejected')
            state = {'session': pending['session'], 'home_id': chosen['gid'],
                'profile': pending['profile'], 'region': pending['region'], 'renewed_at': self.clock(), 'web_authorized_at': 0}
            self.write(state)
            app.session.close()
            self.pending = None
            return {'ok': True}

    def clear(self):
        with self.lock:
            if self.pending: self.pending['gateway'].session.close()
            self.pending = None
            self.path.unlink(missing_ok=True)


def maintain_authorization(client):
    """Maintain native authority independently of optional media probing."""
    if not client.smartlife.configured():
        return False
    with client._renew_lock:
        try:
            client.ensure_session()
            client.save_session()
            return True
        except Exception as exc:
            from auth_errors import safe_error
            client.last_error = safe_error(exc)
            return False
