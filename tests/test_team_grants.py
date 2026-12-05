from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError, asdict, replace
from itertools import product
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

from cueback import catalog, server as server_module
from cueback.access import Access, Principal, digest
from cueback.server import Application, Server, full_manager


def account(name, **policy):
    return {'name': name, 'token_sha256': digest('local-test-' + name), 'libraries': [], **policy}


class PrincipalMembershipTests(unittest.TestCase):
    def test_fixed_and_workspace_membership_match_the_original_rule(self):
        choices = ('*', 'a', 'b', 'é')
        scopes = [scope for size in range(4) for scope in product(choices, repeat=size)]
        for fixed, mask, manage in product(scopes, range(8), (False, True)):
            workspace = {name: 'root-' + name for i, name in enumerate(('a', 'b', 'é')) if mask & (1 << i)}
            user = Principal('fixture', fixed, manage, workspace)
            for target in ('a', 'b', 'é', 'other', '*'):
                with self.subTest(fixed=fixed, mask=mask, manage=manage, target=target):
                    expected = '*' in fixed or target in fixed
                    self.assertEqual(user.fixed(target), expected)
                    self.assertEqual(user.allows(target), expected or target in workspace)
                    self.assertEqual(full_manager(user), manage and '*' in fixed)
            self.assertEqual(user.libraries, fixed)  # Order and duplicate grants remain observable.

    def test_fixed_retains_tuple_semantics_for_nonstring_inputs(self):
        class WeirdString(str):
            __hash__ = None

        for fixed, target in product(((), ('a',), ('*',), ('a', '*')), (None, [], {}, WeirdString('a'))):
            with self.subTest(fixed=fixed, target=target):
                user = Principal('fixture', fixed, False)
                self.assertEqual(user.fixed(target), '*' in fixed or target in fixed)

    def test_mutable_and_unhashable_fixed_grants_keep_the_old_behavior(self):
        grants = ['a', ['nested']]
        user = Principal('fixture', grants, False)
        self.assertFalse(user.fixed('b'))
        self.assertTrue(user.fixed(['nested']))
        grants.append('b')
        self.assertTrue(user.fixed('b'))

    def test_cached_membership_tracks_the_identity_and_replace_rebuilds_it(self):
        user = Principal('fixture', ('a', 'a', 'b'), False, {'dynamic': 'root-key'})
        equal = Principal('fixture', ('a', 'a', 'b'), False, {'dynamic': 'other-root'})
        before = repr(user), asdict(user), hash(user)
        self.assertTrue(user.fixed('a'))
        cache = user._fixed_libraries
        self.assertIs(cache, user._fixed_libraries)
        self.assertEqual((repr(user), asdict(user), hash(user)), before)
        self.assertNotEqual(user, equal)  # Workspace contents remain part of equality.
        changed = replace(user, libraries=('c',))
        self.assertFalse(changed.fixed('a'))
        self.assertTrue(changed.fixed('c'))
        self.assertEqual(user.libraries, ('a', 'a', 'b'))
        with self.assertRaises(FrozenInstanceError):
            user.libraries = ('*',)
        user.workspace['dynamic-2'] = 'root-key-2'
        self.assertTrue(user.allows('dynamic-2'))


class TeamGrantsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / 'media'
        self.first = self.media / 'first'
        self.first.mkdir(parents=True)
        self.second = self.media / 'second'
        self.second.mkdir()
        self.config = self.root / 'team.json'
        self.users = {row['name']: row for row in [
            account('admin', libraries=['*'], manage=True), account('viewer', workspace_grants=True),
            account('maintainer', workspace_grants=True, manage=True), account('fixed', workspace_grants=True),
            account('legacy'), account('opt-out', workspace_grants=False), account('wildcard', libraries=['*']),
        ]}
        self.configure()
        self.start(self.config)
        self.addCleanup(self.stop)
        self.library = self.app.catalog.add_library(str(self.first))['id']
        self.other = self.app.catalog.add_library(str(self.second))['id']
        self.users['fixed']['libraries'] = [self.library]
        self.users['maintainer']['libraries'] = [self.other]
        self.configure()
        self.route = f'/api/libraries/{self.library}/members'

    def configure(self, roots=None):
        roots = [self.media] if roots is None else roots
        self.config.write_text(json.dumps({'roots': list(map(str, roots)), 'users': list(self.users.values())}), encoding='utf-8')

    def start(self, config, data=None):
        self.app = Application(data or self.root / 'data', config)
        self.server = Server(('127.0.0.1', 0), self.app)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.app.close()

    def request(self, route, body=None, *, actor='admin', cookie=None, method=None, raw=None, headers=None, port=None):
        fields = dict(headers or {})
        if cookie is not None:
            fields['Cookie'] = cookie
        elif actor is not None:
            fields['Authorization'] = 'Bearer local-test-' + actor
        if raw is None and body is not None:
            raw = json.dumps(body).encode()
        if raw is not None:
            fields['Content-Type'] = 'application/json'
        with closing(HTTPConnection('127.0.0.1', port or self.server.server_port, timeout=10)) as conn:
            conn.request(method or ('POST' if raw is not None else 'GET'), route, raw, fields)
            response = conn.getresponse()
            return response.status, response.headers, response.read()

    def api(self, route, body=None, *, status=200, **kwargs):
        actual, _, payload = self.request(route, body, **kwargs)
        self.assertEqual(actual, status, payload)
        return json.loads(payload)

    def save(self, selected, page=None, route=None, **kwargs):
        route = route or self.route
        page = self.api(route) if page is None else page
        return self.api(route, {'revision': page['revision'], 'granted': selected}, **kwargs)

    def login(self, name):
        status, headers, _ = self.request('/api/session', {'token': 'local-test-' + name}, actor=None)
        self.assertEqual(status, 200)
        return headers['Set-Cookie'].split(';')[0]

    def visible(self, **kwargs):
        return {row['id'] for row in self.api('/api/libraries', **kwargs)['libraries']}

    @staticmethod
    def states(page):
        return {row['name']: (row['access'], row['editable']) for row in page['members']}

    def test_roster_final_selection_and_read_only_team_config(self):
        before = self.config.read_bytes(), self.config.stat().st_mtime_ns
        self.config.chmod(0o400)
        self.addCleanup(self.config.chmod, 0o600)
        cookie = self.login('admin')
        status, headers, raw = self.request(self.route, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'private, no-store')
        page = json.loads(raw)
        self.assertEqual(set(page), {'revision', 'members'})
        self.assertIsInstance(page['revision'], str)
        self.assertTrue(all(set(row) == {'name', 'access', 'editable'} for row in page['members']))
        self.assertEqual(self.states(page), {
            'admin': ('fixed', False), 'viewer': ('none', True), 'maintainer': ('none', True),
            'fixed': ('fixed', False), 'legacy': ('none', False), 'opt-out': ('none', False), 'wildcard': ('fixed', False),
        })
        for row in self.users.values():
            self.assertNotIn(row['token_sha256'].encode(), raw)
        self.assertNotIn(b'local-test-', raw)
        self.assertNotIn(os.fsencode(self.media), raw)
        first = self.save(['viewer', 'maintainer'], page, cookie=cookie)
        self.assertNotEqual(first['revision'], page['revision'])
        self.assertEqual(self.states(first)['maintainer'], ('granted', True))
        other = f'/api/libraries/{self.other}/members'
        self.save(['viewer'], route=other)
        self.assertEqual(self.visible(actor='viewer'), {self.library, self.other})
        self.save(['maintainer'], first)
        self.assertEqual(self.visible(actor='viewer'), {self.other})
        self.assertEqual(self.visible(actor='maintainer'), {self.library, self.other})
        self.assertEqual(self.visible(actor='fixed'), {self.library})
        self.assertEqual((self.config.read_bytes(), self.config.stat().st_mtime_ns), before)

    def test_library_listing_counts_and_inspects_only_granted_ids(self):
        for library, folder, duration in ((self.library, self.first, 1_000), (self.other, self.second, 24_000)):
            (folder / 'movie.mp4').write_bytes(b'indexed media')
            with patch.object(catalog, '_duration_ms', return_value=duration):
                self.app.catalog.scan(library)
        self.save(['viewer', 'maintainer'])
        first = {'id': self.library, 'name': 'first', 'status': 'ready', 'asset_count': 1, 'clip_count': 1}
        second = {'id': self.other, 'name': 'second', 'status': 'ready', 'asset_count': 1, 'clip_count': 2}
        paths = {self.library: self.first, self.other: self.second}

        for actor, expected in (('fixed', [first]), ('viewer', [first]), ('maintainer', [first, second]),
                                ('legacy', []), ('wildcard', [first, second])):
            with self.subTest(actor=actor), patch.object(catalog, '_root_info', wraps=catalog._root_info) as inspected:
                self.assertEqual(self.api('/api/libraries', actor=actor), {'libraries': expected})
                self.assertEqual([call.args[0] for call in inspected.call_args_list],
                                 [paths[row['id']] for row in expected])

        connect = self.app.catalog._connect

        def viewer_progress_ticks():
            steps = 0

            def progress():
                nonlocal steps
                steps += 1
                return 0

            def counted_connection():
                db = connect()
                db.set_progress_handler(progress, 32)
                return db

            with patch.object(self.app.catalog, '_connect', side_effect=counted_connection):
                self.assertEqual(self.api('/api/libraries', actor='viewer'), {'libraries': [first]})
            return steps

        before = viewer_progress_ticks()
        self.assertGreater(before, 0)
        (self.second / 'more.mp4').write_bytes(b'additional private media')
        with patch.object(catalog, '_duration_ms', return_value=2_400_000):
            self.app.catalog.scan(self.other)
        # Allow one sampling interval for B-tree and planner bookkeeping.
        self.assertLessEqual(viewer_progress_ticks(), before + 1)

    def test_malformed_updates_reject_whole_batch(self):
        page = self.save(['viewer'])
        valid = {'revision': page['revision'], 'granted': ['maintainer']}
        for body in ([valid], {}, {'granted': []}, {'revision': 'x'}, {**valid, 'other': True},
                     {**valid, 'revision': None}, {**valid, 'revision': ''}, {**valid, 'granted': 'viewer'},
                     *({**valid, 'granted': names} for names in (['viewer', 'viewer'], [False], [None], [{}], [''],
                                                                  ['maintainer', 'unknown'], ['fixed'], ['legacy'],
                                                                  ['wildcard'], ['opt-out'], ['admin']))):
            with self.subTest(body=body):
                self.api(self.route, body, status=400)
        duplicate = ('{"revision":"%s","granted":[],"granted":["maintainer"]}' % page['revision']).encode()
        self.api(self.route, raw=duplicate, status=400)
        self.api(self.route, {**valid, 'revision': 'stale'}, status=409)
        self.api(f'/api/libraries/{self.other}/members', valid, status=409)
        self.assertEqual(self.api(self.route), page)

    def test_only_full_team_admin_and_registered_accessible_target(self):
        req = {'revision': 'unused', 'granted': []}
        for body in (None, req):
            self.api(self.route, body, actor=None, status=401)
            for actor in ('viewer', 'fixed', 'maintainer', 'wildcard', 'legacy'):
                self.api(self.route, body, actor=actor, status=403)
            self.api('/api/libraries/missing/members', body, status=404)
        self.api(self.route, req, headers={'Origin': 'https://unrelated.invalid'}, status=403)
        self.assertEqual(self.request(self.route, method='HEAD')[0], 405)
        outside_dir = self.root / 'outside'
        outside_dir.mkdir()
        outside = self.app.catalog.add_library(str(outside_dir))['id']
        for body in (None, req):
            self.api(f'/api/libraries/{outside}/members', body, status=404)
        page = self.api(self.route)
        self.first.rename(self.media / 'original')
        self.api(self.route, status=404)
        self.first.mkdir()
        self.save(['viewer'], page, status=404)
        self.stop()
        data = self.root / 'personal'
        self.start(None, data)
        _, headers, _ = self.request('/launch?ticket=' + self.app.access.ticket, actor=None)
        personal = headers['Set-Cookie'].split(';')[0]
        self.assertEqual(self.api('/api/capabilities', cookie=personal)['mode'], 'personal')
        for body in (None, req):
            self.api(self.route, body, cookie=personal, status=403)
        self.assertFalse((data / 'grants.sqlite3').exists())

    def test_existing_cookie_and_bearer_apply_to_search_media_favorites_scan(self):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=32x32:r=5:d=3',
                        '-c:v', 'libx264', '-threads', '1', str(self.first / 'scene.mp4')], check=True)
        (self.first / 'scene.srt').write_text('1\n00:00:00,500 --> 00:00:02,000\n窗边\n', encoding='utf-8')
        self.app.catalog.scan(self.library)
        viewer, maintainer = self.login('viewer'), self.login('maintainer')
        query = {'query': '窗边', 'library_ids': [self.library]}
        scan = f'/api/libraries/{self.library}/scan'
        self.assertFalse(self.visible(cookie=viewer))
        self.assertEqual(self.api('/api/search', query, actor='viewer')['results'], [])
        self.save(['viewer', 'maintainer'])
        for auth in ({'cookie': viewer}, {'actor': 'viewer'}):
            self.assertEqual(self.visible(**auth), {self.library})
            hit = self.api('/api/search', query, **auth)['results'][0]
            status, _, data = self.request(hit['source_url'], headers={'Range': 'bytes=0-7'}, **auth)
            self.assertEqual((status, len(data)), (206, 8))
        self.api('/api/favorites', {'id': hit['id'], 'saved': True}, cookie=viewer)
        self.assertEqual(self.api('/api/favorites', actor='viewer')['ids'], [hit['id']])
        self.assertEqual(self.api('/api/favorites/clips', cookie=viewer)['results'][0]['id'], hit['id'])
        with patch.object(self.app, 'scan') as enqueue:
            self.api(scan, {}, actor='viewer', status=403)
            self.api(scan, {}, cookie=maintainer, status=202)
            self.api(self.route, cookie=maintainer, status=403)
            self.save([])
            self.api(scan, {}, cookie=maintainer, status=403)
            enqueue.assert_called_once_with(self.library)
        for auth in ({'cookie': viewer}, {'actor': 'viewer'}):
            self.assertFalse(self.visible(**auth))
            self.assertEqual(self.api('/api/search', query, **auth)['results'], [])
            self.assertEqual(self.api('/api/favorites', **auth)['ids'], [])
            self.assertEqual(self.api('/api/favorites/clips', **auth), {'results': [], 'unavailable': 0})
            self.api('/api/favorites', {'id': hit['id'], 'saved': True}, status=404, **auth)
            self.api('/api/favorites', {'id': hit['id'], 'saved': False}, status=404, **auth)
            for suffix in ('', '/source', '/preview', '/poster', '/prepare', '/continue', '/trim'):
                body = {} if suffix in ('/prepare', '/trim') else None
                self.api('/api/clips/' + hit['id'] + suffix, body, status=404, **auth)

    def test_single_library_routes_use_only_the_target_authorization(self):
        self.save(['viewer', 'maintainer'])
        self.save(['viewer'], route=f'/api/libraries/{self.other}/members')
        with patch.object(catalog, '_duration_ms', return_value=2000):
            (self.first / 'first.mp4').write_bytes(b'first fixture')
            self.app.catalog.scan(self.library)
            (self.second / 'second.mp4').write_bytes(b'second fixture')
            self.app.catalog.scan(self.other)
        first, = self.app.catalog.search('', [self.library], 1)
        second, = self.app.catalog.search('', [self.other], 1)
        observed = []
        libraries = self.app.catalog.libraries

        def traced(*args, **kwargs):
            selected = libraries(*args, **kwargs)
            observed.append((kwargs.get('library_id'), [row['id'] for row in selected]))
            return selected

        def call(route, body=None, *, actor='viewer', status=200, target=None, **kwargs):
            observed.clear()
            with patch.object(self.app.catalog, 'libraries', side_effect=traced):
                response = self.api(route, body, actor=actor, status=status, **kwargs)
            self.assertEqual(len(observed), 1, (route, observed))
            self.assertEqual(observed[0][0], target, route)
            self.assertTrue(target is None or all(item == target for item in observed[0][1]))
            return response

        for actor in ('admin', 'wildcard', 'viewer', 'fixed'):
            with self.subTest(actor=actor):
                result = call('/api/clips/' + first['id'], actor=actor, target=self.library)
                self.assertEqual(result['id'], first['id'])
                search = call('/api/search', {'query': '', 'library_ids': [self.library]}, actor=actor, target=self.library)
                self.assertEqual([row['id'] for row in search['results']], [first['id']])
        for query_ids in ([], [self.library, self.other], [self.library, self.library]):
            result = call('/api/search', {'query': '', 'library_ids': query_ids}, target=None)
            expected = {first['id'], second['id']} if len(set(query_ids)) != 1 else {first['id']}
            self.assertEqual({row['id'] for row in result['results']}, expected)
        unknown = call('/api/search', {'query': '', 'library_ids': ['unknown']}, target='unknown')
        self.assertEqual(unknown['results'], [])
        call('/api/favorites', {'id': first['id'], 'saved': True}, target=self.library)
        call('/api/favorites', {'id': first['id'], 'saved': False}, target=self.library)
        self.api('/api/favorites', {'id': first['id'], 'saved': True}, actor='viewer')
        with patch.object(self.app, 'scan', return_value='queued') as scan:
            call(f'/api/libraries/{self.library}/scan', {}, actor='maintainer', status=202, target=self.library)
            scan.assert_called_once_with(self.library)
        observed.clear()
        with patch.object(self.app.catalog, 'libraries', side_effect=traced), \
             patch.object(self.app.catalog, 'scan') as scan:
            self.app.scan(self.library)
            self.app.executor.submit(lambda: None).result(timeout=5)
            scan.assert_called_once()
        self.assertEqual(observed, [(self.library, [self.library])])
        with closing(self.app.favorite_db()) as db, db:
            db.execute('INSERT INTO favorite VALUES (?,?,NULL)', ('viewer', 'missing-owner-library'))
        self.api('/api/favorites', {'id': 'missing-owner-library', 'saved': False}, actor='viewer', status=404)
        with closing(self.app.favorite_db()) as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM favorite WHERE clip=?', ('missing-owner-library',)).fetchone())
        with patch.object(server_module, 'open_directory', wraps=server_module.open_directory) as opened:
            result = self.api('/api/search', {'query': '', 'library_ids': [self.library, self.library]})
            self.assertEqual([item['id'] for item in result['results']], [first['id']])
            self.assertEqual(len(opened.call_args_list), 1)
        self.save([])
        for route, body in (('/api/clips/' + first['id'], None),
                            ('/api/favorites', {'id': first['id'], 'saved': False})):
            call(route, body, status=404, target=self.library)
        call('/api/search', {'query': '', 'library_ids': [self.library]}, target=self.library)
        parked = self.media / 'parked-original'
        self.first.rename(parked)
        self.first.mkdir()
        with self.assertRaises(FileNotFoundError):
            self.app.catalog.resolve(first['id'])
        for actor in ('fixed', 'admin', 'viewer'):
            self.api('/api/clips/' + first['id'], actor=actor, status=404)

    def test_favorites_snapshot_checks_only_referenced_dynamic_libraries(self):
        self.save(['viewer'])
        self.save(['viewer'], route=f'/api/libraries/{self.other}/members')
        with patch.object(catalog, '_duration_ms', return_value=2000):
            (self.first / 'first.mp4').write_bytes(b'first fixture')
            (self.second / 'second.mp4').write_bytes(b'second fixture')
            self.app.catalog.scan(self.library)
            self.app.catalog.scan(self.other)
        first, = self.app.catalog.search('', [self.library], 1)
        second, = self.app.catalog.search('', [self.other], 1)
        self.api('/api/favorites', {'id': first['id'], 'saved': True}, actor='viewer')
        first_url = '/api/favorites'

        def checked(route):
            with patch.object(server_module, 'open_directory', wraps=server_module.open_directory) as opened:
                response = self.api(route, actor='viewer')
            return response, [call.args[0] for call in opened.call_args_list]

        ids, opened = checked(first_url)
        self.assertEqual(ids['ids'], [first['id']])
        self.assertEqual(opened, [self.first])
        clips, opened = checked(first_url + '/clips')
        self.assertEqual([clip['id'] for clip in clips['results']], [first['id']])
        self.assertEqual(clips['unavailable'], 0)
        self.assertEqual(opened, [self.first])

        # The snapshot predates authorization; a later addition appears on the next request.
        original = self.app.catalog.libraries
        added = []
        def add_during_check(*args, **kwargs):
            result = original(*args, **kwargs)
            if not added:
                with closing(self.app.favorite_db()) as db, db:
                    db.execute('INSERT INTO favorite VALUES (?,?,?)', ('viewer', second['id'], self.other))
                added.append(True)
            return result
        with patch.object(self.app.catalog, 'libraries', side_effect=add_during_check):
            self.assertEqual(self.api(first_url, actor='viewer')['ids'], [first['id']])
        self.assertEqual(self.api(first_url, actor='viewer')['ids'], [second['id'], first['id']])
        self.save([])
        self.assertEqual(self.api(first_url, actor='viewer')['ids'], [second['id']])
        self.save([], route=f'/api/libraries/{self.other}/members')
        self.assertEqual(self.api(first_url + '/clips', actor='viewer'), {'results': [], 'unavailable': 0})

    def test_existing_credentials_reread_a_changed_fixed_grant_scope(self):
        with patch.object(catalog, '_duration_ms', return_value=2000):
            (self.first / 'first.mp4').write_bytes(b'first fixture')
            (self.second / 'second.mp4').write_bytes(b'second fixture')
            self.app.catalog.scan(self.library)
            self.app.catalog.scan(self.other)
        first, = self.app.catalog.search('', [self.library], 1)
        second, = self.app.catalog.search('', [self.other], 1)
        cookie = self.login('fixed')
        auths = ({'cookie': cookie}, {'actor': 'fixed'})

        def check(expected_ids, visible, hidden):
            for auth in auths:
                self.assertEqual(self.visible(**auth), expected_ids)
                self.assertEqual(self.api('/api/clips/' + visible['id'], **auth)['id'], visible['id'])
                self.api('/api/clips/' + hidden['id'], status=404, **auth)
                rows = self.api('/api/search', {'query': '', 'library_ids': [self.library, self.other]}, **auth)['results']
                self.assertEqual([row['id'] for row in rows], [visible['id']])

        check({self.library}, first, second)
        self.users['fixed']['libraries'] = [self.other, self.other]
        self.configure()
        check({self.other}, second, first)
        self.users['fixed']['libraries'] = [self.library]
        self.configure()
        check({self.library}, first, second)

    @unittest.skipIf(os.name == 'nt', 'Windows holds directory handles that prevent replacement')
    def test_scoped_search_checks_its_root_after_unrelated_library_changes(self):
        self.users['fixed']['libraries'] = [self.library, self.other]
        self.configure()
        matching_root = self.app.directories.matching_root
        scanned = []
        parked = self.root / 'parked-media-root'

        def replace_before_target(path, roots):
            scanned.append(path)
            if path == self.second:
                self.assertEqual(self.media.resolve(strict=True), self.root / 'media')
                self.assertFalse(parked.exists())
                self.media.rename(parked)
                self.media.mkdir()
            return matching_root(path, roots)

        with patch.object(self.app.directories, 'matching_root', side_effect=replace_before_target), \
             patch.object(self.app.catalog, 'search') as search:
            result = self.api('/api/search', {'query': '', 'library_ids': [self.other, self.other]}, actor='fixed')
        self.assertEqual(result['results'], [])
        search.assert_not_called()
        self.assertEqual(scanned, [self.second])

    def test_restart_opt_out_rotation_deletion_and_identity_reuse(self):
        self.save(['viewer', 'maintainer'])
        self.stop()
        self.start(self.config)
        self.assertEqual(self.visible(actor='viewer'), {self.library})
        self.users['viewer']['workspace_grants'] = False
        self.configure()
        self.stop()
        self.start(self.config)  # Observe the opt-out at startup, before this member makes any request.
        self.users['viewer']['workspace_grants'] = True
        self.configure()
        self.assertFalse(self.visible(actor='viewer'))
        self.assertEqual(self.visible(actor='maintainer'), {self.library, self.other})
        page = self.save(['viewer', 'maintainer'])
        viewer = self.login('viewer')
        self.users['viewer']['token_sha256'] = digest('local-test-rotated')
        self.configure()
        self.api('/api/libraries', cookie=viewer, status=401)
        self.api('/api/libraries', actor='viewer', status=401)
        self.assertFalse(self.visible(actor='rotated'))
        self.save(['viewer'], page, status=409)
        self.users['viewer']['token_sha256'] = digest('local-test-viewer').upper()
        self.configure()
        self.assertFalse(self.visible(actor='viewer'))
        self.save(['viewer', 'maintainer'])
        original = self.users.pop('viewer')
        self.configure()
        self.api('/api/capabilities', actor='maintainer')
        self.users['viewer'] = original
        self.configure()
        self.assertFalse(self.visible(actor='viewer'))
        self.save(['viewer', 'maintainer'])
        original['name'] = 'new-account'
        self.configure()
        self.api('/api/libraries', cookie=viewer, status=401)
        self.assertFalse(self.visible(actor='viewer'))  # The same bearer now authenticates the renamed account.

    def test_fixed_promotion_roles_and_strict_opt_in(self):
        self.save(['viewer'])
        self.users['viewer']['libraries'] = [self.library]
        self.configure()
        page = self.api(self.route)
        self.assertEqual(self.states(page)['viewer'], ('fixed', False))
        self.save(['viewer'], page, status=400)
        self.users['viewer']['libraries'] = []
        self.configure()
        self.assertFalse(self.visible(actor='viewer'))
        for bad in ('true', 1, 0, None, []):
            with self.subTest(bad=bad):
                self.users['viewer']['workspace_grants'] = bad
                self.configure()
                with self.assertRaises(RuntimeError):
                    Access(self.config)
        self.users['viewer']['workspace_grants'] = True
        self.users['legacy']['token_sha256'] = self.users['viewer']['token_sha256'].upper()
        self.configure()
        with self.assertRaises(RuntimeError):
            Access(self.config)

    def test_stale_competing_writers_across_server_instances(self):
        page = self.api(self.route)
        app = Application(self.root / 'data', self.config)
        server = Server(('127.0.0.1', 0), app)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        gate = Barrier(2)

        def submit(name, port):
            gate.wait(timeout=5)
            req = {'revision': page['revision'], 'granted': [name]}
            status, _, _ = self.request(self.route, req, port=port)
            return name, status

        try:
            with ThreadPoolExecutor(2) as pool:
                a = pool.submit(submit, 'viewer', self.server.server_port)
                b = pool.submit(submit, 'maintainer', server.server_port)
                outcomes = dict([a.result(), b.result()])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            app.close()
        self.assertEqual(sorted(outcomes.values()), [200, 409])
        saved = self.api(self.route)
        for name, status in outcomes.items():
            self.assertEqual(self.states(saved)[name][0], 'granted' if status == 200 else 'none')
        self.save([], saved)
        self.save(['viewer'], page, status=409)  # A change and its reversal still supersede the original page.

    def test_role_and_roster_rechecked_before_commit_roll_back(self):
        cookie = self.login('admin')
        page = self.save(['viewer'])
        original = self.app.access.grants.members

        def revoke_admin(*args):
            result = original(*args)
            self.users['admin']['manage'] = False
            self.configure()
            return result

        with patch.object(self.app.access.grants, 'members', side_effect=revoke_admin):
            self.save(['maintainer'], page, cookie=cookie, status=403)
        self.users['admin']['manage'] = True
        self.configure()
        self.assertEqual(self.api(self.route), page)

        def rotate_recipient(*args):
            result = original(*args)
            self.users['maintainer']['token_sha256'] = digest('local-test-new')
            self.configure()
            return result

        with patch.object(self.app.access.grants, 'members', side_effect=rotate_recipient):
            self.save(['maintainer'], page, status=409)
        self.assertEqual(self.visible(actor='viewer'), {self.library})
        self.assertEqual(self.visible(actor='new'), {self.other})

    @unittest.skipIf(os.name == 'nt', 'Windows holds directory handles that prevent replacement during the update')
    def test_directory_swap_during_write_and_revoked_root(self):
        page = self.save(['viewer'])
        original = self.app.access.grants.members

        def replace_directory(*args):
            result = original(*args)
            self.first.rename(self.media / 'original')
            self.first.mkdir()
            return result

        with patch.object(self.app.access.grants, 'members', side_effect=replace_directory):
            self.save(['maintainer'], page, status=404)
        self.assertFalse(self.visible(actor='viewer'))
        self.api(self.route, status=404)
        self.first.rename(self.media / 'replacement')
        (self.media / 'original').rename(self.first)
        self.assertEqual(self.api(self.route), page)
        self.configure(roots=[self.second])
        self.assertFalse(self.visible(actor='viewer'))
        self.save(['viewer'], page, status=404)
        self.configure()
        self.api(self.route)  # Bind the restored root before replacing it on disk.
        self.media.rename(self.root / 'old-root')
        self.first.mkdir(parents=True)
        self.assertFalse(self.visible(actor='viewer'))
        self.api(self.route, status=404)

    def test_sql_error_preserves_grants_and_revision(self):
        page = self.save(['viewer'])
        with closing(sqlite3.connect(self.app.access.grants.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_revision BEFORE UPDATE ON revisions BEGIN
                              SELECT RAISE(ABORT, 'injected write failure'); END""")
        self.save(['maintainer'], page, status=500)
        self.assertEqual(self.api(self.route), page)
