"""Exercise catalog pagination and the team browse route using local media fixtures."""
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
import sqlite3

from cueback.access import digest
from cueback import catalog as catalog_module
from cueback.catalog import Catalog
from cueback.server import Application, Server


class BrowseTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.media = self.root / 'media'
        self.data = self.root / 'data'
        self.config = self.root / 'team.json'
        self.catalog = Catalog(self.data)

    def library(self, name, paths):
        root = self.media / name
        root.mkdir(parents=True)
        for relative in paths:
            source = root / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(f'{name}/{relative}'.encode())
        library_id = self.catalog.add_library(str(root))['id']
        with patch('cueback.catalog._duration_ms', return_value=9000):
            self.catalog.scan(library_id)
        return library_id

    def pages(self, ids, limit):
        results, lengths, cursor = [], [], None
        for _ in range(10):
            rows, cursor = self.catalog.browse(ids, limit, cursor)
            results.extend(rows)
            lengths.append(len(rows))
            if cursor is None:
                return results, lengths
        self.fail('浏览游标未结束')

    def test_keyset_crosses_tied_titles_and_skips_stale_sources(self):
        first = self.library('first', [f'{i:03d}.mp4' for i in range(60)]
                             + [f'cut-{i}/相同.mp4' for i in range(6)] + ['000-removed.mp4'])
        second = self.library('second', [f'{i:03d}.mp4' for i in range(60, 126)]
                              + [f'cut-{i}/相同.mp4' for i in range(6)] + ['末尾-过期.mp4'])
        hidden = self.library('hidden', ['000-private.mp4'])
        (self.media / 'first' / '000-removed.mp4').unlink()
        (self.media / 'second' / '末尾-过期.mp4').write_bytes(b'replaced source')
        # Adversarial legacy data can contain two opening windows for one film.
        with closing(sqlite3.connect(self.data / 'catalog.sqlite3')) as db, db:
            asset = db.execute('SELECT id FROM assets WHERE title=?', ('000',)).fetchone()[0]
            db.execute("INSERT INTO clips VALUES ('duplicate-opening', ?, 'window', 0, 9000, '')", (asset,))
        with patch('cueback.catalog._stat', wraps=catalog_module._stat) as inspect:
            rows, cursor = self.catalog.browse([second, first, first], 60)
            following, last = self.catalog.browse([first, second], 60, cursor)
        self.assertEqual([len(rows), len(following)], [60, 60])
        self.assertTrue(last)
        checked = [call.args[0] for call in inspect.call_args_list]
        self.assertFalse(any(path.is_relative_to(self.media / 'hidden') for path in checked))
        self.assertEqual(checked.count(self.media / 'first' / '000.mp4'), 1)
        both, lengths = self.pages([first, second], 60)
        self.assertEqual(lengths, [60, 60, 18])
        self.assertEqual([row['title'] for row in both], [f'{i:03d}' for i in range(126)] + ['相同'] * 12)
        ordering = [(row['title'], row['asset_id']) for row in both]
        self.assertEqual(ordering, sorted(set(ordering)))
        self.assertNotIn(hidden, {row['library_id'] for row in both})
        tied, lengths = self.pages([first, second], 44)
        self.assertEqual(lengths, [44, 44, 44, 6])
        self.assertEqual([tied[131]['title'], tied[132]['title']], ['相同', '相同'])
        self.assertEqual(tied, both)
        full, lengths = self.pages([first, second], 23)
        self.assertEqual(lengths, [23] * 6)  # A full final page still has no next cursor.
        self.assertEqual(full, both)
        self.assertEqual(self.catalog.browse([], 60), ([], None))
        # Changing records before and at the boundary cannot shift the next page.
        (self.media / 'first' / '059.mp4').unlink()
        (self.media / 'first' / '000-new.mp4').write_bytes(b'inserted earlier')
        with patch('cueback.catalog._duration_ms', return_value=9000):
            self.catalog.scan(first)
        reopened = Catalog(self.data)
        self.assertEqual(reopened.browse([first, second], 60, cursor)[0], following)

    def test_catalog_rejects_invalid_limits_and_cursor_scopes(self):
        first = self.library('first', ['电影 A.mp4', '电影 B.mp4'])
        other = self.library('other', ['电影 C.mp4'])
        _, cursor = self.catalog.browse([first], 1)
        for ids, limit, token in [([first], True, None), ([first], 0, None), ([first], 201, None),
                                  ('first', 1, None), ([None], 1, None), ([first], 1, ''),
                                  ([first], 1, []), ([first], 1, '片名'), ([first], 1, cursor + 'a'),
                                  ([first, other], 1, cursor), ([], 1, cursor)]:
            with self.subTest(ids=ids, limit=limit, token=token):
                with self.assertRaises(ValueError):
                    self.catalog.browse(ids, limit, token)

    def settings(self, libraries):
        users = [
            {'name': 'editor', 'libraries': libraries, 'token_sha256': digest('editor')},
            {'name': 'admin', 'libraries': ['*'], 'manage': True, 'token_sha256': digest('admin')},
            {'name': 'no-scope', 'libraries': [], 'token_sha256': digest('no-scope')},
        ]
        self.config.write_text(json.dumps({'roots': [str(self.media)], 'users': users}), encoding='utf-8')

    @contextmanager
    def service(self):
        with closing(Application(self.data, self.config)) as app, Server(('127.0.0.1', 0), app) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(body, user='editor', route='/api/browse', status=200):
                headers = {'Content-Type': 'application/json'}
                if user:
                    headers['Authorization'] = f'Bearer {user}'
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                try:
                    response = urlopen(Request(server.public_url + route, data, headers), timeout=10)
                except HTTPError as error:
                    response = error
                with response:
                    self.assertEqual(response.status, status)
                    return json.load(response)

            try:
                yield app, request
            finally:
                server.shutdown()
                thread.join()

    def test_route_intersects_grants_and_preserves_search_contract(self):
        first = self.library('first', ['Alpha.mp4', 'Zebra.mp4'])
        second = self.library('second', ['Middle.mp4'])
        private = self.library('private', ['04Private.mp4'])
        self.settings([first, second])
        empty = {'results': [], 'next_cursor': None}
        with self.service() as (_, request):
            self.assertEqual(request({'library_ids': [private, 'unknown']}), empty)
            self.assertEqual(request({}, user='no-scope'), empty)
            request({}, user=None, status=401)
            page = request({'limit': 1})
            self.assertEqual(request({'library_ids': [], 'limit': 1}), page)
            self.assertEqual(request({'library_ids': [private, second, first, second], 'limit': 1}), page)
            first_item, = page['results']
            self.assertEqual(first_item['title'], 'Alpha')
            self.assertEqual(first_item['poster_url'], f"/api/clips/{first_item['id']}/poster")
            self.assertEqual(request({'query': '', 'limit': 1}, route='/api/search'), {'results': [first_item]})
            self.assertEqual(request({'id': first_item['id'], 'saved': True}, route='/api/favorites'), {'saved': True})
            tail = request({'library_ids': [second, first], 'cursor': page['next_cursor']})
            self.assertEqual([row['title'] for row in tail['results']], ['Middle', 'Zebra'])
            self.assertIsNone(tail['next_cursor'])
            request({'library_ids': [first], 'cursor': page['next_cursor']}, status=400)
            admin_cursor = request({'limit': 1}, user='admin')['next_cursor']
            request({'cursor': admin_cursor}, status=400)
            request(b'{"limit":1,"limit":2}', status=400)
            request({'offset': 1}, status=400)
            self.settings([second])
            request({'cursor': page['next_cursor']}, status=400)
            self.assertEqual([row['title'] for row in request({})['results']], ['Middle'])

    def test_route_rechecks_grants_after_catalog_returns(self):
        first = self.library('first', ['Alpha.mp4'])
        second = self.library('second', ['Middle.mp4'])
        self.settings([first, second])
        with self.service() as (app, request):
            entered, release, done = Event(), Event(), Event()
            browse = app.catalog.browse
            response = []

            def hold_page(*args):
                page = browse(*args)
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release browse')
                return page

            def run():
                try:
                    response.append(request({}, status=403))
                except Exception as error:
                    response.append(error)
                finally:
                    done.set()

            with patch.object(app.catalog, 'browse', side_effect=hold_page):
                worker = Thread(target=run, daemon=True)
                worker.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.settings([second])
                finally:
                    release.set()
                    worker.join(6)
            self.assertTrue(done.is_set())
            self.assertEqual(response, [{'error': '没有访问权限。'}])
