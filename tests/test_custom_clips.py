from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookiejar import CookieJar
from itertools import permutations
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

import cueback.catalog as catalog
from cueback.access import digest
from cueback.catalog import Catalog
from cueback.media import executable
from cueback.server import Application, Server


def movie(path: Path, seconds: float, *, color: str = 'red') -> Path:
    subprocess.run([
        executable('ffmpeg'), '-nostdin', '-v', 'error', '-y', '-f', 'lavfi',
        '-i', f'color=c={color}:s=160x90:r=12:d={seconds}',
        '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', str(path),
    ], check=True, timeout=60)
    return path


class ManualCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'library'
        self.root.mkdir()
        self.source = self.root / 'movie.mp4'
        self.source.write_bytes(b'video-v1')
        self.catalog = Catalog(self.base / 'data')
        self.lid = self.catalog.add_library(str(self.root))['id']
        self.scan()
        self.source_clip, = self.catalog.search('', [self.lid], 10)

    def scan(self, duration=130_000):
        with patch('cueback.catalog._duration_ms', return_value=duration):
            return self.catalog.scan(self.lid)

    def connect(self):
        db = sqlite3.connect(self.catalog._database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def manual_count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM clips WHERE kind='manual'").fetchone()[0]

    def test_manual_range_is_validated_deduplicated_and_playable(self):
        manual = self.catalog.create_manual_clip(self.source_clip['id'], 10_000, 130_000)
        self.assertEqual(manual['kind'], 'manual')
        self.assertEqual(manual['evidence'], '手动选择')
        self.assertEqual((manual['start_ms'], manual['end_ms'], manual['play_start_ms']),
                         (10_000, 130_000, 10_000))
        self.assertEqual(manual['asset_id'], self.source_clip['asset_id'])
        self.assertEqual(manual['revision'], self.source_clip['revision'])
        self.assertEqual(
            manual['id'],
            catalog._id(self.source_clip['asset_id'], self.source_clip['revision'],
                        'manual', 10_000, 130_000),
        )
        self.assertEqual(self.catalog.create_manual_clip(self.source_clip['id'], 10_000, 130_000),
                         manual)
        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent = list(pool.map(
                lambda _: self.catalog.create_manual_clip(self.source_clip['id'], 10_000, 130_000),
                range(2),
            ))
        self.assertEqual(concurrent, [manual, manual])
        self.assertEqual(self.manual_count(), 1)
        resolved = self.catalog.resolve(self.source_clip['id'])
        self.assertTrue(resolved.pop('file_sig'))
        self.assertEqual(resolved, {
            **self.source_clip,
            'path': str(self.source),
        })

        invalid = (
            (1000.0, 2000), (True, 2000), (0, False), ('1000', 2000),
            (-1, 2000), (0, -1), (2000, 2000), (3000, 2000),
            (0, 130_001), (130_000, 130_001), (0, 120_001),
        )
        for start_ms, end_ms in invalid:
            with self.subTest(start_ms=start_ms, end_ms=end_ms):
                with self.assertRaises(ValueError):
                    self.catalog.create_manual_clip(self.source_clip['id'], start_ms, end_ms)
        self.assertEqual(self.manual_count(), 1)

        shortest = self.catalog.create_manual_clip(self.source_clip['id'], 0, 1)
        self.assertEqual((shortest['start_ms'], shortest['end_ms'], shortest['play_start_ms']),
                         (0, 1, 0))
        self.assertEqual(self.manual_count(), 2)

    def test_rescan_preserves_manual_until_source_version_changes(self):
        manual = self.catalog.create_manual_clip(self.source_clip['id'], 5_000, 25_000)
        self.scan()
        self.assertEqual(self.catalog.resolve(manual['id'])['id'], manual['id'])

        subtitle = self.root / 'movie.srt'
        subtitle.write_text('1\n00:00:01,000 --> 00:00:02,000\n人工段保留\n', encoding='utf-8')
        self.scan()
        self.assertEqual(self.catalog.resolve(manual['id'])['id'], manual['id'])
        self.assertEqual(self.catalog.search('人工段保留', [self.lid], 10)[0]['kind'], 'subtitle')

        manual_search = self.catalog.search('movie', [self.lid], 10)
        self.assertNotIn(manual['id'], [hit['id'] for hit in manual_search])
        self.assertTrue(all(hit['kind'] in ('title', 'window') for hit in manual_search))

        self.source.write_bytes(b'video-v2')
        self.scan()
        with self.assertRaises(KeyError):
            self.catalog.resolve(manual['id'])
        with self.assertRaises(KeyError):
            self.catalog.resolve(self.source_clip['id'])
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM clips WHERE id=?", (manual['id'],),
            ).fetchone())

    def test_manual_fails_closed_for_root_or_file_change_and_rolls_back(self):
        parked = self.base / 'parked'
        self.root.rename(parked)
        self.root.mkdir()
        self.source.write_bytes(b'video-v1')
        with self.assertRaises(FileNotFoundError):
            self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
        self.assertEqual(self.manual_count(), 0)
        self.source.unlink()
        self.root.rmdir()
        parked.rename(self.root)

        before = self.catalog.generation(self.lid, 'test-v1')
        calls = 0
        original = catalog._require_library_root

        def fail_after_insert(path, library):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise FileNotFoundError('library root changed')
            return original(path, library)

        with patch.object(catalog, '_require_library_root', side_effect=fail_after_insert):
            with self.assertRaises(FileNotFoundError):
                self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
        self.assertEqual(self.catalog.generation(self.lid, 'test-v1'), before)
        self.assertEqual(self.manual_count(), 0)

        self.source.write_bytes(b'video-v2')
        with self.assertRaises(FileNotFoundError):
            self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
        self.assertEqual(self.manual_count(), 0)

    def test_manual_rechecks_source_after_building_new_or_existing_result(self):
        convert = catalog._result

        def change_source(row):
            result = convert(row)
            self.assertEqual(result['kind'], 'manual')
            self.source.write_bytes(b'changed during result construction')
            return result

        for registered in (False, True):
            with self.subTest(registered=registered):
                self.source.write_bytes(b'video-v1')
                self.scan()
                if registered:
                    self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
                before = self.catalog.generation(self.lid, 'test-v1')
                with patch.object(catalog, '_result', side_effect=change_source), self.assertRaises(FileNotFoundError):
                    self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
                self.assertEqual(self.source.read_bytes(), b'changed during result construction')
                self.assertEqual(self.manual_count(), int(registered))
                self.assertEqual(self.catalog.generation(self.lid, 'test-v1'), before)

    def test_manual_insert_rechecks_library_and_asset_from_the_final_row(self):
        replacement = self.base / 'replacement'
        replacement.mkdir()
        replacement_key = catalog._root_key(catalog._root_info(replacement))
        source_id = self.source_clip['id']
        original = self.catalog.resolve(source_id)
        generation = self.catalog.generation(self.lid, 'test-v1')
        connect = self.catalog._connect
        library = 'WHERE id=(SELECT library_id FROM assets WHERE id=NEW.asset_id)'
        asset = 'WHERE id=NEW.asset_id'
        for change, expected in (
                (f"UPDATE libraries SET status='offline' {library}", FileNotFoundError),
                (f"UPDATE libraries SET root_key=NULL {library}", FileNotFoundError),
                (f"UPDATE libraries SET path=other_path(),root_key=other_key() {library}", FileNotFoundError),
                (f"UPDATE assets SET revision='changed' {asset}", FileNotFoundError),
                (f"UPDATE assets SET relpath='other.mp4' {asset}", FileNotFoundError),
                (f"UPDATE assets SET file_sig='changed' {asset}", FileNotFoundError),
                (f"UPDATE assets SET duration_ms=1 {asset}", FileNotFoundError),
                ('DELETE FROM clips WHERE id=NEW.id', ValueError)):
            def changing_connection():
                db = connect()
                db.create_function('other_path', 0, lambda: str(replacement))
                db.create_function('other_key', 0, lambda: replacement_key)
                db.execute(f"""CREATE TEMP TRIGGER change_on_manual AFTER INSERT ON clips
                               WHEN NEW.kind='manual' BEGIN {change}; END""")
                return db

            with self.subTest(change=change):
                with patch.object(self.catalog, '_connect', side_effect=changing_connection):
                    with self.assertRaises(expected):
                        self.catalog.create_manual_clip(source_id, 0, 1000)
                self.assertEqual(self.manual_count(), 0)
                self.assertEqual(self.catalog.resolve(source_id), original)
                self.assertEqual(self.catalog.generation(self.lid, 'test-v1'), generation)
        created = self.catalog.create_manual_clip(source_id, 0, 1000)
        self.assertEqual(self.catalog.resolve(created['id'])['kind'], 'manual')

    def test_favorite_order_and_unavailable_count_include_each_occurrence(self):
        manual = self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
        records = [(self.source_clip['id'], self.lid), (manual['id'], self.lid),
                   ('missing', self.lid), (self.source_clip['id'], 'different-library')]
        visible = {records[0]: self.source_clip, records[1]: manual}
        for state in ('ready', 'offline', 'changed file'):
            if state == 'changed file':
                self.source.write_bytes(b'edited after scanning')
            with closing(self.connect()) as db, db:
                db.execute('UPDATE libraries SET status=? WHERE id=?',
                           ('offline' if state == 'offline' else 'ready', self.lid))
            for order in permutations(records):
                saved = [*order, order[0]]
                with self.subTest(state=state, saved=saved):
                    results, unavailable = self.catalog.resolve_favorites(saved)
                    expected = [visible[pair] for pair in saved if state == 'ready' and pair in visible]
                    self.assertEqual(results, expected)
                    self.assertEqual(unavailable, len(saved) - saved.count(records[3]) - len(expected))

    def test_manual_id_collision_never_replaces_a_foreign_clip(self):
        other_root = self.base / 'other'
        other_root.mkdir()
        (other_root / 'foreign.mp4').write_bytes(b'foreign')
        other_id = self.catalog.add_library(str(other_root))['id']
        with patch('cueback.catalog._duration_ms', return_value=16_000):
            self.catalog.scan(other_id)
        other_clip, = self.catalog.search('', [other_id], 10)
        collision = catalog._id(self.source_clip['asset_id'], self.source_clip['revision'],
                                'manual', 0, 1000)
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO clips VALUES(?,?,?,?,?,?)',
                       (collision, other_clip['asset_id'], 'window', 0, 16_000, '外部片段'))

        with self.assertRaises(ValueError):
            self.catalog.create_manual_clip(self.source_clip['id'], 0, 1000)
        with closing(self.connect()) as db:
            row = db.execute('SELECT asset_id,kind,start_ms,end_ms,evidence FROM clips WHERE id=?',
                             (collision,)).fetchone()
        self.assertEqual(tuple(row), (other_clip['asset_id'], 'window', 0, 16_000, '外部片段'))


class ManualServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.media = self.base / 'library'
        self.media.mkdir()
        movie(self.media / 'scene.mp4', 4)
        (self.media / 'scene.srt').write_text(
            '1\n00:00:01,000 --> 00:00:02,000\n窗边的两人慢慢靠近\n',
            encoding='utf-8',
        )
        self.app = Application(self.base / 'data')
        self.server = Server(('127.0.0.1', 0), self.app)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = self.server.public_url
        self.client = build_opener(HTTPCookieProcessor(CookieJar()))
        self.client.open(self.url + '/launch?' + urlencode({'ticket': self.app.access.ticket})).read()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.app.close()
        self.tmp.cleanup()

    def req(self, route, method='GET', body=None, headers=None, client=None):
        data = json.dumps(body).encode() if body is not None else None
        hdr = {'Content-Type': 'application/json'} if data else {}
        hdr.update(headers or {})
        return (client or self.client).open(
            Request(self.url + route, data=data, method=method, headers=hdr),
            timeout=30,
        )

    def expect_error(self, route, method, body, status, client=None):
        with self.assertRaises(HTTPError) as raised:
            self.req(route, method, body, client=client)
        self.assertEqual(raised.exception.code, status)
        raised.exception.read()
        raised.exception.close()

    def add_library(self, path=None):
        library = json.load(self.req(
            '/api/libraries', 'POST', {'path': str(path or self.media)},
        ))['library']
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            info, = json.load(self.req('/api/libraries'))['libraries']
            if info['status'] != 'scanning':
                break
            time.sleep(0.05)
        self.assertEqual(info['status'], 'ready', info)
        return library

    def test_trim_validation_identity_prepare_range_and_continuation(self):
        library = self.add_library()
        source, = json.load(self.req(
            '/api/search', 'POST',
            {'query': '慢慢靠近', 'library_ids': [library['id']]},
        ))['results']
        endpoint = f'/api/clips/{source["id"]}/trim'
        invalid = (
            {'start_ms': 3000.0, 'end_ms': 3500},
            {'start_ms': True, 'end_ms': 3500},
            {'start_ms': 3000, 'end_ms': False},
            {'start_ms': -1, 'end_ms': 3500},
            {'start_ms': 3000, 'end_ms': 3000},
            {'start_ms': 0, 'end_ms': source['duration_ms'] + 1},
            {},
        )
        for body in invalid:
            with self.subTest(body=body):
                self.expect_error(endpoint, 'POST', body, 400)

        response = self.req(endpoint, 'POST', {'start_ms': 3000, 'end_ms': 3500})
        self.assertEqual(response.status, 201)
        payload = json.load(response)
        self.assertEqual(set(payload), {'clip'})
        clip = payload['clip']
        self.assertEqual((clip['kind'], clip['evidence']), ('manual', '手动选择'))
        self.assertEqual((clip['start_ms'], clip['end_ms'], clip['play_start_ms']),
                         (3000, 3500, 3000))
        self.assertEqual(clip['source_url'], f'/api/clips/{clip["id"]}/source')
        self.assertIsNotNone(clip['continue_url'])

        duplicate = json.load(self.req(endpoint, 'POST', {'start_ms': 3000, 'end_ms': 3500}))['clip']
        self.assertEqual(duplicate['id'], clip['id'])
        self.assertEqual(json.load(self.req(f'/api/clips/{clip["id"]}'))['play_start_ms'], 3000)

        prepared = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            prepared = json.load(self.req(f'/api/clips/{clip["id"]}/prepare', 'POST', {}))
            if prepared['state'] != 'preparing':
                break
            time.sleep(0.05)
        self.assertEqual(prepared['state'], 'ready', prepared)
        ranged = self.req(clip['preview_url'], headers={'Range': 'bytes=0-15'})
        self.assertEqual(ranged.status, 206)
        self.assertEqual(len(ranged.read()), 16)
        movie_bytes = self.req(clip['preview_url']).read()
        preview = self.base / 'preview.mp4'
        preview.write_bytes(movie_bytes)
        probe = json.loads(subprocess.check_output([
            executable('ffprobe'), '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'json', str(preview),
        ]))
        self.assertAlmostEqual(float(probe['format']['duration']), 0.5, delta=.2)
        continuation = self.req(clip['continue_url'])
        self.assertEqual(continuation.headers['Content-Type'], 'video/mp4')
        self.assertGreater(len(continuation.read(256)), 100)
        continuation.close()

    def test_replacing_source_removes_manual_from_resolution(self):
        library = self.add_library()
        source, = json.load(self.req(
            '/api/search', 'POST',
            {'query': '慢慢靠近', 'library_ids': [library['id']]},
        ))['results']
        clip = json.load(self.req(
            f'/api/clips/{source["id"]}/trim', 'POST',
            {'start_ms': 1000, 'end_ms': 2000},
        ))['clip']
        movie(self.media / 'scene.mp4', 2, color='blue')
        self.app.catalog.scan(library['id'])
        self.expect_error(f'/api/clips/{clip["id"]}', 'GET', None, 404)

    def test_team_acl_is_checked_before_trim_registration(self):
        library = self.add_library()
        source, = json.load(self.req(
            '/api/search', 'POST',
            {'query': '慢慢靠近', 'library_ids': [library['id']]},
        ))['results']

        second = self.base / 'second'
        second.mkdir()
        shutil.copy2(self.media / 'scene.mp4', second / 'scene.mp4')
        shutil.copy2(self.media / 'scene.srt', second / 'scene.srt')
        second_id = self.app.catalog.add_library(str(second))['id']
        self.app.catalog.scan(second_id)
        granted_source, = self.app.catalog.search('慢慢靠近', [second_id], 10)

        token = 'limited-team-token-123'
        config = self.base / 'team.json'
        config.write_text(json.dumps({
            'roots': [str(self.base)],
            'users': [{
                'name': 'limited',
                'token_sha256': digest(token),
                'libraries': [second_id],
            }],
        }), encoding='utf-8')
        self.app.access.config = config
        team = build_opener(HTTPCookieProcessor(CookieJar()))
        self.req('/api/session', 'POST', {'token': token}, client=team).read()

        self.expect_error(
            f'/api/clips/{source["id"]}/trim', 'POST', {}, 404, client=team,
        )
        permitted = json.load(self.req(
            f'/api/clips/{granted_source["id"]}/trim', 'POST',
            {'start_ms': 0, 'end_ms': 500},
            client=team,
        ))
        self.assertEqual(permitted['clip']['library_id'], second_id)


if __name__ == '__main__':
    unittest.main()
