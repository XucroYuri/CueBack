from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cueback.access import digest
from cueback.accounts import hash_password, verify_password
from cueback.server import Application, Server


class TeamAccountTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.config = self.base / 'team.json'
        self.data = self.base / 'data'
        self.media = self.base / 'media'
        one, two = self.media / 'one', self.media / 'two'
        one.mkdir(parents=True)
        two.mkdir()
        self.token = secrets.token_urlsafe(32)
        self.admin = {'name': 'admin', 'token_sha256': digest(self.token), 'libraries': ['*'], 'manage': True}
        self.configure(self.admin)
        self.app, self.port, _ = self.start()
        self.library = self.app.catalog.add_library(str(one))['id']
        self.other = self.app.catalog.add_library(str(two))['id']

    def configure(self, *users):
        pending = self.config.with_suffix('.next')
        pending.write_text(json.dumps({'roots': [str(self.media)], 'users': list(users)}), encoding='utf-8')
        pending.replace(self.config)

    def start(self):
        app = Application(self.data, self.config)
        server = Server(('127.0.0.1', 0), app)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        stopped = False

        def stop():
            nonlocal stopped
            if not stopped:
                stopped = True
                server.shutdown()
                server.server_close()
                thread.join()
                app.close()

        self.addCleanup(stop)
        return app, server.server_port, stop

    def request(self, route, body=None, *, bearer=None, cookie=None, port=None, method=None, headers=None):
        fields = {} if headers is None else headers.copy()
        if bearer is not None:
            fields['Authorization'] = 'Bearer ' + bearer
        if cookie is not None:
            fields['Cookie'] = cookie
        raw = None
        if body is not None:
            raw = json.dumps(body).encode()
            fields['Content-Type'] = 'application/json'
        with closing(HTTPConnection('127.0.0.1', self.port if port is None else port, timeout=10)) as conn:
            conn.request(method or ('GET' if body is None else 'POST'), route, raw, fields)
            response = conn.getresponse()
            return response.status, response.headers, response.read()

    def api(self, route, body=None, *, status=200, session=False, **kwargs):
        actual, headers, raw = self.request(route, body, **kwargs)
        self.assertEqual(actual, status)
        self.assertEqual(headers['Cache-Control'], 'private, no-store')
        payload = json.loads(raw)
        if session:
            value = headers.get('Set-Cookie')
            self.assertTrue(bool(value))
            self.assertTrue(all(flag in value for flag in ('HttpOnly', 'SameSite=Strict', 'Max-Age=86400')))
            return payload, value.split(';', 1)[0]
        return payload

    def create(self, name='member', **kwargs):
        return self.api('/api/team/accounts', {'name': name}, bearer=self.token, status=201, **kwargs)

    def login(self, name, password, **kwargs):
        return self.api('/api/session', {'name': name, 'password': password}, session=True, **kwargs)[1]

    def key(self, cookie):
        return self.api('/api/account/keys', {'name': 'CLI'}, cookie=cookie, status=201)

    def visible(self, **kwargs):
        return {row['id'] for row in self.api('/api/libraries', **kwargs)['libraries']}

    def grant(self, names):
        route = f'/api/libraries/{self.library}/members'
        page = self.api(route, bearer=self.token)
        return self.api(route, {'revision': page['revision'], 'granted': names}, bearer=self.token)

    def test_hash_and_read_only_config_token_upgrade(self):
        password = secrets.token_urlsafe(24)
        encoded = hash_password(password)
        self.assertTrue(verify_password(password, encoded))
        self.assertFalse(verify_password(secrets.token_urlsafe(24), encoded))
        self.assertFalse(verify_password(password, 'malformed'))
        self.assertTrue(encoded != hash_password(password))
        self.configure(self.admin, {'name': 'bootstrap', 'password_hash': encoded, 'libraries': ['*'], 'manage': True})
        self.config.chmod(0o400)
        self.addCleanup(self.config.chmod, 0o600)
        before = self.config.read_bytes(), self.config.stat().st_mtime_ns
        boot = self.login('bootstrap', password)
        self.assertTrue(self.api('/api/capabilities', cookie=boot)['can_manage'])
        self.assertEqual(len(self.api('/api/team/accounts', cookie=boot)['accounts']), 2)
        self.api('/api/libraries', bearer=password, status=401)
        _, token_session = self.api('/api/session', {'token': self.token}, session=True)
        self.assertFalse(self.api('/api/account', cookie=token_session)['account']['has_password'])
        password = secrets.token_urlsafe(24)
        self.api('/api/account/password', {'password': password}, bearer=self.token, status=403)
        result, upgraded = self.api('/api/account/password', {'password': password}, cookie=token_session, session=True)
        self.assertTrue(result['account']['has_password'])
        self.assertEqual(result['account']['name'], 'admin')
        self.api('/api/account', cookie=token_session, status=401)
        self.api('/api/account', cookie=upgraded)
        _, port, _ = self.start()
        self.login('admin', password, port=port)
        self.assertTrue(self.api('/api/capabilities', bearer=self.token)['can_manage'])
        self.assertTrue((self.config.read_bytes(), self.config.stat().st_mtime_ns) == before)

    def test_grants_favorites_and_keys_survive_self_rotation_and_restart(self):
        issued = self.create()
        identity = issued['account']['id']
        first = issued['temporary_password']
        self.assertTrue(issued['account']['password_change_recommended'])
        with closing(self.app.access.accounts._connect()) as db:
            encoded, = db.execute('SELECT password_hash FROM team_accounts WHERE id=?', (identity,)).fetchone()
        self.assertTrue(encoded != first and verify_password(first, encoded))
        cookie = self.login('member', first)
        self.assertEqual(self.visible(cookie=cookie), set())
        self.grant(['member'])
        self.assertEqual(self.visible(cookie=cookie), {self.library})
        with patch.object(self.app.catalog, 'resolve', return_value={'id': 'saved', 'library_id': self.library}):
            self.api('/api/favorites', {'id': 'saved', 'saved': True}, cookie=cookie)
        issued_key = self.key(cookie)
        key_id, key = issued_key['key']['id'], issued_key['secret']
        with closing(self.app.access.accounts._connect()) as db:
            hashed, = db.execute('SELECT digest FROM account_keys WHERE id=?', (key_id,)).fetchone()
        self.assertTrue(hashed == digest(key) and hashed != key)
        self.assertEqual(self.api('/api/account/keys', cookie=cookie), {'keys': [issued_key['key']]})
        self.assertEqual(self.api('/api/favorites', bearer=key), {'ids': ['saved']})
        self.grant([])
        self.api('/api/favorites', {'id': 'saved', 'saved': False}, cookie=cookie, status=404)
        self.assertEqual(self.api('/api/favorites', bearer=key), {'ids': []})
        self.grant(['member'])
        chosen = secrets.token_urlsafe(24)
        result, fresh = self.api('/api/account/password', {'current_password': first, 'password': chosen},
                                 cookie=cookie, session=True)
        self.assertEqual(result['account']['id'], identity)
        self.assertFalse(result['account']['password_change_recommended'])
        self.api('/api/account', cookie=cookie, status=401)
        self.api('/api/session', {'name': 'member', 'password': first}, status=401)
        self.assertEqual(self.api('/api/favorites', cookie=fresh), {'ids': ['saved']})
        self.assertEqual(self.visible(bearer=key), {self.library})
        _, port, _ = self.start()
        restarted = self.login('member', chosen, port=port)
        self.assertEqual(self.api('/api/account', cookie=restarted, port=port)['account']['id'], identity)
        self.assertEqual(self.api('/api/favorites', bearer=key, port=port), {'ids': ['saved']})
        self.api(f'/api/account/keys/{key_id}/revoke', {}, cookie=restarted, port=port)
        self.api('/api/libraries', bearer=key, status=401)
        self.assertEqual(self.api('/api/account/keys', cookie=fresh), {'keys': []})

    def test_reset_and_disable_kill_all_sessions_and_keys(self):
        issued = self.create()
        route = '/api/team/accounts/' + issued['account']['id']
        cookie = self.login('member', issued['temporary_password'])
        _, port, _ = self.start()
        second = self.login('member', issued['temporary_password'], port=port)
        key = self.key(cookie)['secret']
        self.grant(['member'])
        reset = self.api(route + '/reset', {}, bearer=self.token)
        for old, local_port in [(cookie, self.port), (second, port)]:
            self.api('/api/account', cookie=old, port=local_port, status=401)
        self.api('/api/session', {'name': 'member', 'password': issued['temporary_password']}, status=401)
        self.api('/api/libraries', bearer=key, port=port, status=401)
        password = reset['temporary_password']
        self.assertTrue(password != issued['temporary_password'])
        cookie = self.login('member', password)
        self.assertEqual(self.visible(cookie=cookie), {self.library})
        key = self.key(cookie)['secret']
        self.assertFalse(self.api(route + '/disable', {}, bearer=self.token, port=port)['account']['enabled'])
        self.api('/api/session', {'name': 'member', 'password': password}, status=401)
        self.api('/api/account', cookie=cookie, status=401)
        self.api('/api/libraries', bearer=key, status=401)
        self.assertTrue(self.api(route + '/enable', {}, bearer=self.token)['account']['enabled'])
        self.api('/api/account', cookie=cookie, status=401)
        self.api('/api/libraries', bearer=key, port=port, status=401)
        fresh = self.login('member', password, port=port)
        self.assertEqual(self.visible(cookie=fresh, port=port), {self.library})
        self.assertEqual(self.api('/api/account/keys', cookie=fresh, port=port), {'keys': []})

    def test_agent_key_is_read_only_and_self_service_is_owner_scoped(self):
        member = self.create()
        member_cookie = self.login('member', member['temporary_password'])
        _, admin_cookie = self.api('/api/session', {'token': self.token}, session=True)
        admin_key = self.key(admin_cookie)
        key = self.key(member_cookie)['secret']
        self.grant(['member'])
        self.assertEqual(self.visible(bearer=key), {self.library})
        with patch.object(self.app, 'search', return_value=[]) as search:
            self.api('/api/search', {'library_ids': [self.library, self.other]}, bearer=key)
            search.assert_called_once_with('', [self.library], 60)
        self.assertEqual(self.api('/api/browse', {'library_ids': [self.other]}, bearer=key)['results'], [])
        self.api('/api/session', {'token': key}, status=401)
        self.api('/api/session', {'name': 'member', 'password': key}, status=401)
        cap = self.api('/api/capabilities', bearer=admin_key['secret'])
        self.assertFalse(cap['can_manage'] or cap['can_scan'])
        for route, body in (
            ('/api/team/accounts', None), ('/api/team/accounts', {'name': 'forbidden'}),
            ('/api/account', None), ('/api/account/keys', {'name': 'forbidden'}),
            ('/api/favorites', {'id': 'test-clip', 'saved': False}),
            (f'/api/libraries/{self.library}/scan', {}),
            (f'/api/libraries/{self.library}/members', None),
            ('/api/clips/test-clip/trim', {}), ('/api/libraries', {}),
        ):
            self.api(route, body, bearer=admin_key['secret'], status=403)
        with (patch.object(self.app.catalog, 'resolve', return_value={'library_id': self.library}),
              patch.object(self.app.previews, 'prepare', return_value={'state': 'preparing'}) as prepare):
            self.api('/api/clips/test-clip/prepare', {}, bearer=key)
            prepare.assert_called_once()
        with patch.object(self.app.catalog, 'resolve', return_value={'library_id': self.other}):
            self.api('/api/clips/test-clip/prepare', {}, bearer=key, status=404)
        self.api('/api/team/accounts', cookie=member_cookie, status=403)
        self.api('/api/account/password', {'password': secrets.token_urlsafe(24), 'id': 'another-user'},
                 cookie=member_cookie, status=400)
        self.api(f"/api/account/keys/{admin_key['key']['id']}/revoke", {}, cookie=member_cookie, status=404)
        self.api('/api/libraries', bearer=admin_key['secret'])
        roster = self.api('/api/team/accounts', bearer=self.token)['accounts']
        self.assertTrue(all(set(x) == {'id', 'name', 'source', 'enabled', 'can_manage', 'has_password',
                                       'password_change_recommended'} for x in roster))
        admin_id = next(x['id'] for x in roster if x['name'] == 'admin')
        self.api(f'/api/team/accounts/{admin_id}/reset', {}, bearer=self.token, status=403)

    def test_same_origin_and_role_recheck_before_account_commit(self):
        self.api('/api/team/accounts', {'name': 'denied'}, bearer=self.token, status=403,
                 headers={'Origin': 'https://unrelated.invalid'})
        scoped = secrets.token_urlsafe(32)
        second = {'name': 'scoped', 'token_sha256': digest(scoped), 'libraries': [self.library], 'manage': True}
        self.configure(self.admin, second)
        self.api('/api/team/accounts', bearer=scoped, status=403)
        store = self.app.access.accounts
        create = store.create

        def create_then_remove_role(*args):
            row = create(*args)
            self.configure({**self.admin, 'manage': False}, second)
            return row

        with patch.object(store, 'create', side_effect=create_then_remove_role):
            self.api('/api/team/accounts', {'name': 'member'}, bearer=self.token, status=403)
        self.configure(self.admin, second)
        self.assertEqual({row['name'] for row in self.api('/api/team/accounts', bearer=self.token)['accounts']},
                         {'admin', 'scoped'})
        self.create()

    def test_concurrent_create_and_password_rotation(self):
        _, port, _ = self.start()
        gate = Barrier(2)
        passwords = [secrets.token_urlsafe(24) for _ in range(2)]

        def create(index):
            gate.wait(timeout=10)
            status, _, _ = self.request('/api/team/accounts', {'name': 'same', 'password': passwords[index]},
                                       bearer=self.token, port=(self.port, port)[index])
            return status

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(create, range(2)))
        self.assertEqual(sorted(outcomes), [201, 409])
        winning = passwords[outcomes.index(201)]
        cookie = self.login('same', winning)
        other_cookie = self.login('same', winning, port=port)
        gate = Barrier(2)

        def synchronized_hash(value):
            gate.wait(timeout=10)
            return hash_password(value)

        def rotate(index):
            status, _, _ = self.request('/api/account/password',
                                       {'current_password': winning, 'password': passwords[index]},
                                       cookie=(cookie, other_cookie)[index], port=(self.port, port)[index])
            return status

        with patch('cueback.account_routes.hash_password', side_effect=synchronized_hash), ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(rotate, range(2)))
        self.assertEqual(sorted(outcomes), [200, 401])
        self.api('/api/account', cookie=cookie, status=401)
        self.api('/api/account', cookie=other_cookie, port=port, status=401)
        self.login('same', passwords[outcomes.index(200)], port=port)

    def test_login_failures_are_bounded_and_release_after_window(self):
        clock = SimpleNamespace(now=100, monotonic=lambda: clock.now)
        with (patch('cueback.access.time', clock), patch('cueback.account_routes.time', SimpleNamespace(sleep=lambda _: None)),
              patch('cueback.access.verify_password', return_value=False)):
            for _ in range(10):
                self.api('/api/session', {'name': 'unknown', 'password': secrets.token_urlsafe(24)}, status=401)
            self.api('/api/session', {'token': self.token}, session=True)
            self.api('/api/session', {'name': 'unknown', 'password': 'wrong-password'}, status=429)
            self.api('/api/session', {'name': 'another', 'password': 'wrong-password'}, status=401)
            clock.now += 61
            self.api('/api/session', {'name': 'unknown', 'password': 'wrong-password'}, status=401)
