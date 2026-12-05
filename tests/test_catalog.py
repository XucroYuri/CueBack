"""Run with python -m unittest discover -s tests -p test_catalog.py."""
import ctypes
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import product
from pathlib import Path
from unittest.mock import patch

import cueback.catalog as catalog
from cueback.catalog import Catalog, CatalogError, ModelError
from cueback.media import executable


RESULT_KEYS = {"id", "library_id", "asset_id", "revision", "title", "start_ms", "end_ms",
               "play_start_ms", "duration_ms", "evidence", "kind"}
LEGACY_SCHEMA = """
CREATE TABLE libraries (
    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new', scan_token TEXT, root_key TEXT
);
CREATE TABLE assets (
    id TEXT PRIMARY KEY, library_id TEXT NOT NULL REFERENCES libraries ON DELETE CASCADE,
    relpath TEXT NOT NULL, title TEXT NOT NULL, revision TEXT NOT NULL,
    file_sig TEXT NOT NULL, subtitle_sig TEXT NOT NULL, duration_ms INTEGER NOT NULL,
    UNIQUE(library_id, relpath)
);
CREATE TABLE clips (
    id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets ON DELETE CASCADE,
    kind TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, evidence TEXT NOT NULL
);
CREATE TABLE models (fingerprint TEXT PRIMARY KEY, dimensions INTEGER NOT NULL);
CREATE TABLE vectors (
    clip_id TEXT NOT NULL REFERENCES clips ON DELETE CASCADE,
    fingerprint TEXT NOT NULL REFERENCES models, embedding BLOB NOT NULL,
    PRIMARY KEY(clip_id, fingerprint)
) WITHOUT ROWID;
"""


def windows_short_path(path):
    if os.name != "nt":
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if not length or length >= len(buffer):
        return None
    short = Path(buffer.value)
    return short if os.path.normcase(str(short)) != os.path.normcase(str(path)) else None


def movie(path, seconds, *, color="red", offset=0, rate=4, filters=()):
    subprocess.run([
        executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi",
        "-i", f"color=c={color}:s=32x32:r={rate}:d={seconds}", *filters,
        "-c:v", "mpeg4", "-threads", "1", "-output_ts_offset", str(offset), str(path),
    ], check=True, timeout=20)
    return path


class TestEncoder:
    """Deterministic injected vectors. No model downloads or inference dependencies."""
    __test__ = False
    fingerprint = "test-v1"

    def __init__(self, clip_vector=None):
        self.clip_vector = clip_vector or (lambda path, start: [3, 4])
        self.clips = []
        self.queries = []

    def encode_clip(self, path, start_ms, end_ms):
        if not isinstance(path, Path):
            raise TypeError("encode_clip expects a Path")
        self.clips.append((path.stem, start_ms, end_ms))
        return self.clip_vector(path, start_ms)

    def encode_query(self, text):
        self.queries.append(text)
        return [1, 0]


class CatalogProtocolEncoder(TestEncoder):
    """Three-argument test encoder plus the optional catalog-bound protocol."""
    _catalog_clip_protocol = 1

    def __init__(self, clip_vector=None):
        super().__init__(clip_vector)
        self.expected = []

    def _encode_clip_for_catalog(self, path, start_ms, end_ms, *, expected_file_sig):
        self.expected.append((path, start_ms, end_ms, expected_file_sig))
        return self.encode_clip(path, start_ms, end_ms)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "第一片库"
        self.root.mkdir()
        self.data = self.base / "data"
        self.catalog = Catalog(self.data)
        self.library = self.catalog.add_library(str(self.root))
        self.lid = self.library["id"]

    def hits(self, query="", encoder=None, limit=20):
        return self.catalog.search(query, [self.lid], limit, encoder)

    @unittest.skipUnless(os.name == "nt", "requires native Windows path handling")
    def test_windows_short_and_case_aliases_share_the_canonical_library(self):
        long = self.base / "Long Windows Library Name 123"
        long.mkdir()
        short = windows_short_path(long)
        if short is None:
            self.skipTest("8.3 aliases are disabled on this volume")
        movie(long / "clip.mp4", "2")
        for candidate in (short, Path(str(long).upper())):
            with self.subTest(candidate=candidate):
                library = self.catalog.add_library(str(candidate))
                self.assertEqual(Path(library["path"]), long)
                self.assertEqual(library["id"], catalog._id("library", os.path.normcase(str(long))))
                state = self.catalog.scan(library["id"])
                self.assertEqual((state["status"], state["asset_count"]), ("ready", 1))

    @unittest.skipUnless(os.name == "nt", "requires native Windows path handling")
    def test_windows_rejects_a_junction_in_any_path_component(self):
        target = self.base / "junction-target"
        nested = target / "nested"
        nested.mkdir(parents=True)
        link = self.base / "junction-link"
        created = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                 capture_output=True, text=True)
        if created.returncode:
            self.skipTest(f"junctions unavailable: {created.stderr or created.stdout}")

        def remove_junction():
            try:
                os.rmdir(link)
            except OSError:
                pass

        self.addCleanup(remove_junction)
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(link))
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(link / "nested"))

    def test_root_swap_between_staging_and_publication(self):
        movie(self.root / 'original.mp4', '2')
        self.catalog.scan(self.lid)
        old = self.hits()[0]['id']
        original_root_info = catalog._root_info
        calls = 0
        def replace_during_scan(root):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.root.rename(self.base / 'removed')
                self.root.mkdir()
                movie(self.root / 'new.mp4', '2')
            return original_root_info(root)
        with patch.object(catalog, '_root_info', side_effect=replace_during_scan):
            state = self.catalog.scan(self.lid)
        self.assertEqual(state['status'], 'offline')
        self.assertEqual(state['asset_count'], 1)
        with self.assertRaises(FileNotFoundError): self.catalog.resolve(old)

    def test_replaced_nonempty_root_cannot_inherit_library(self):
        movie(self.root / 'original.mp4', '2')
        self.catalog.scan(self.lid)
        old = self.hits()[0]['id']
        self.root.rename(self.base / 'offline-root')
        self.root.mkdir()
        movie(self.root / 'different.mp4', '2')
        updated = self.catalog.scan(self.lid)
        self.assertEqual(updated['status'], 'offline')
        self.assertEqual(updated['asset_count'], 1)
        self.assertEqual(self.hits(), [])
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(old)

    def test_real_duration_windows_srt_vtt_and_browse(self):
        long = movie(self.root / "站台微光.mkv", "25.5", offset=5)
        short = movie(self.root / "Rain Window.mp4", "5.25", offset=3)
        (self.root / "站台微光.zh-Hans.SRT").write_bytes((
            "1\r\n00:00:12,345 --> 00:00:13,750\r\n<i>月光</i>\r\n照进窗前。\r\n\r\n"
            "2\r\n00:00:26,000 --> 00:00:27,000\r\n越界对白\r\n").encode("utf-16"))
        (self.root / "站台微光.vtt").write_text(
            "WEBVTT\n\nNOTE 导演备注\n00:04.000 --> 00:05.000\n秘密备注\n\n"
            "片尾编号\n00:24.750 --> 00:30.250 align:start\n<v 主演>片尾 &amp; 落幕</v>", encoding="utf-8-sig")
        encoder = TestEncoder()
        lib = self.catalog.scan(self.lid, encoder)
        self.assertEqual(set(lib), {"id", "name", "path", "status", "asset_count", "clip_count"})
        self.assertEqual((lib["status"], lib["asset_count"], lib["clip_count"]), ("ready", 2, 6))
        self.assertEqual([t[1:] for t in encoder.clips if t[0] == long.stem],
                         [(0, 16000), (8000, 24000), (9500, 25500)])
        self.assertEqual([t[1:] for t in encoder.clips if t[0] == short.stem], [(0, 5250)])
        browse = self.hits("  ", encoder)
        self.assertEqual([r["title"] for r in browse], [short.stem, long.stem])
        self.assertEqual(encoder.queries, [])
        self.assertTrue(all(r["kind"] == "window" and r["start_ms"] == 0 for r in browse))
        self.assertEqual(self.hits("ＲＡＩＮ")[0]["kind"], "title")
        cue, = self.hits("月光")
        self.assertEqual(set(cue), RESULT_KEYS)
        self.assertEqual((cue["evidence"], cue["kind"]), ("月光 照进窗前。", "subtitle"))
        self.assertEqual((cue["start_ms"], cue["end_ms"], cue["play_start_ms"], cue["duration_ms"]),
                         (12345, 13750, 9345, 25500))
        for key in ("id", "asset_id", "library_id", "revision"):
            self.assertRegex(cue[key], re.compile(r"^[A-Za-z0-9_-]+$"))
        resolved = self.catalog.resolve(cue["id"])
        self.assertTrue(resolved.pop('file_sig'))
        self.assertEqual(resolved, {**cue, "path": str(long)})
        tail, = self.hits("落幕")
        self.assertEqual((tail["evidence"], tail["start_ms"], tail["end_ms"]), ("片尾 & 落幕", 24750, 25500))
        self.assertEqual(self.hits("秘密备注"), [])
        self.assertEqual(self.hits("越界对白"), [])

    def test_browse_keeps_global_order_and_skips_stale_media_before_the_limit(self):
        other = self.base / 'second-library'
        hidden = self.base / 'hidden-library'
        other.mkdir()
        hidden.mkdir()
        libraries = {root: self.catalog.add_library(str(root))['id'] for root in (self.root, other, hidden)}
        obsolete = self.root / '00 obsolete.mp4'
        expected = []
        with patch.object(catalog, '_duration_ms', return_value=24_000):
            for root, titles in ((self.root, ('00 obsolete', 'Same Title', '雨')),
                                 (other, ('Same Title', 'Zebra', '🎥')),
                                 (hidden, ('00 hidden',))):
                for title in titles:
                    name = f'{title}.mp4'
                    (root / name).write_bytes(b'indexed media')
                    if root != hidden and root / name != obsolete:
                        expected.append((title, catalog._id(libraries[root], name), libraries[root]))
                (root / f'{titles[-1]}.srt').write_text(
                    '1\n00:00:00,000 --> 00:00:01,000\nSubtitle at zero\n', encoding='utf-8',
                )
                self.catalog.scan(libraries[root])

        obsolete.write_bytes(b'a replacement with a different size')
        encoder = TestEncoder()
        for max_merge_libraries in (1, 32):
            with self.subTest(max_merge_libraries=max_merge_libraries), \
                 patch.object(catalog, '_MAX_BROWSE_MERGE_LIBRARIES', max_merge_libraries):
                scope = [libraries[other], self.lid, libraries[other]]
                for limit in (1, 3, 20):
                    hits = self.catalog.search('  ', scope, limit, encoder)
                    self.assertEqual([(hit['title'], hit['asset_id'], hit['library_id']) for hit in hits],
                                     sorted(expected)[:limit])
                    self.assertTrue(all(hit['kind'] == 'window' and hit['start_ms'] == 0 for hit in hits))
        self.assertEqual(encoder.queries, [])

    def test_sqlite_can_reverse_only_some_values_of_the_binary_collation(self):
        def asymmetric(left, right):
            sign = (left > right) - (left < right)
            return -sign if '中' in left and '中' in right else sign

        with closing(self.catalog._connect()) as db:
            db.create_collation('BINARY', asymmetric)
            probes = (('a', 'b'), ('a', 'A'), ('é', 'z'), ('a\x00x', 'a\x00'))
            for left, right in probes:
                relation = db.execute('SELECT ? COLLATE BINARY < ?', (left, right)).fetchone()[0]
                self.assertEqual(bool(relation), left.encode('utf-8') < right.encode('utf-8'))
            left, right = '中一', '中四'
            relation = db.execute('SELECT ? COLLATE BINARY < ?', (left, right)).fetchone()[0]
            self.assertNotEqual(bool(relation), left.encode('utf-8') < right.encode('utf-8'))

    def test_browse_does_not_rebind_library_ids_through_custom_sqlite_adapters(self):
        class FirstBind(str):
            pass

        (self.root / 'movie.mp4').write_bytes(b'fixture')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(self.lid)
        before = sqlite3.adapters.get((str, sqlite3.PrepareProtocol))
        sqlite3.register_adapter(FirstBind, lambda _: self.lid)
        sqlite3.register_adapter(str, lambda _: 'not-a-library')
        try:
            for aliases in ([FirstBind('alias')], [FirstBind('alias'), FirstBind('alias')]):
                with self.subTest(aliases=aliases):
                    hits = self.catalog.search('', aliases, 1)
                    self.assertEqual([row['title'] for row in hits], ['movie'])
        finally:
            sqlite3.adapters.pop((FirstBind, sqlite3.PrepareProtocol), None)
            if before is None:
                sqlite3.adapters.pop((str, sqlite3.PrepareProtocol), None)
            else:
                sqlite3.register_adapter(str, before)

    def test_browse_obeys_runtime_sqlite_limits(self):
        if not hasattr(sqlite3.Connection, 'setlimit'):
            self.skipTest('SQLite limit controls require Python 3.11 or later')
        roots = [self.root]
        ids = [self.lid]
        for index in range(2):
            path = self.base / f'limit-library-{index}'
            path.mkdir()
            roots.append(path)
            ids.append(self.catalog.add_library(str(path))['id'])
        (roots[1] / 'movie.mp4').write_bytes(b'fixture')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(ids[1])
        connect = self.catalog._connect
        def limited(category, value):
            db = connect()
            db.setlimit(category, value)
            return db
        for category, value, selected in ((sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2, ids),
                                          (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 2, ids)):
            with self.subTest(category=category), patch.object(self.catalog, '_connect', side_effect=lambda: limited(category, value)):
                self.assertEqual([row['title'] for row in self.catalog.search('', selected, 1)], ['movie'])

    def test_browse_checks_only_candidate_roots_and_still_validates_the_full_scope(self):
        libraries, paths = [self.lid], [self.root]
        for index in range(11):
            path = self.base / f'library-{index:02}'
            path.mkdir()
            paths.append(path)
            libraries.append(self.catalog.add_library(str(path))['id'])
        for path, title in ((paths[0], '00-first'), (paths[1], '10-second'), (paths[2], '20-third')):
            (path / f'{title}.mp4').write_bytes(title.encode())
        with patch.object(catalog, '_duration_ms', return_value=1000):
            for library in libraries:
                self.catalog.scan(library)
        for max_merge in (1, 32):
            with self.subTest(max_merge=max_merge), patch.object(catalog, '_MAX_BROWSE_MERGE_LIBRARIES', max_merge):
                with patch.object(catalog, '_root_info', wraps=catalog._root_info) as roots:
                    result = self.catalog.search('', libraries, 1)
                self.assertEqual([item['title'] for item in result], ['00-first'])
                self.assertEqual([call.args[0] for call in roots.call_args_list], [paths[0]])
                with patch.object(catalog, '_root_info', wraps=catalog._root_info) as roots:
                    with self.assertRaises(KeyError):
                        self.catalog.search('', [*libraries, 'missing-library'], 1)
                roots.assert_not_called()

        # A source change detected while selecting the first result must not bypass later roots.
        (paths[0] / '00-first.mp4').write_bytes(b'changed')
        with patch.object(catalog, '_root_info', wraps=catalog._root_info) as roots:
            result = self.catalog.search('', libraries, 1)
        self.assertEqual([item['title'] for item in result], ['10-second'])
        self.assertEqual([call.args[0] for call in roots.call_args_list], paths[:2])
        with patch.object(catalog, '_root_info', wraps=catalog._root_info) as roots:
            self.catalog.search('second', libraries, 1)
        self.assertEqual([call.args[0] for call in roots.call_args_list], paths[:3])
        with patch.object(catalog, '_root_info', wraps=catalog._root_info) as roots:
            self.catalog.search('second', libraries, 1, encoder=TestEncoder())
        self.assertEqual(len(roots.call_args_list), len(libraries))
        with self.assertRaises(KeyError) as error:
            self.catalog.search('second', [libraries[-1], 'unknown-first', 'unknown-second'], 1)
        self.assertEqual(error.exception.args, ('unknown-first',))

    def test_lexical_scope_observes_assets_from_one_read_snapshot(self):
        late = self.base / 'late-library'
        late.mkdir()
        late_id = self.catalog.add_library(str(late))['id']
        (self.root / 'movie early.mp4').write_bytes(b'early media')
        (late / 'movie late.mp4').write_bytes(b'late media')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(self.lid)
        root_info = catalog._root_info
        published = False

        def publish_during_check(path):
            nonlocal published
            if path == self.root and not published:
                published = True
                self.catalog.scan(late_id)
            return root_info(path)

        with patch.object(catalog, '_root_info', side_effect=publish_during_check), \
             patch.object(catalog, '_duration_ms', return_value=1000):
            result = self.catalog.search('movie', [self.lid, late_id], 10)
        self.assertTrue(published)
        self.assertEqual([row['title'] for row in result], ['movie early'])
        self.assertEqual([row['title'] for row in self.catalog.search('movie', [self.lid, late_id], 10)],
                         ['movie early', 'movie late'])

    def test_lexical_scope_excludes_unavailable_roots_before_decoding_titles(self):
        (self.root / 'movie.mp4').write_bytes(b'fixture')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(self.lid)
        with closing(self.catalog._connect()) as db, db:
            key = db.execute('SELECT root_key FROM libraries WHERE id=?', (self.lid,)).fetchone()[0]
            db.execute("UPDATE assets SET title=CAST(x'ff' AS TEXT) WHERE library_id=?", (self.lid,))
            db.execute("UPDATE libraries SET root_key='replaced' WHERE id=?", (self.lid,))
        self.assertEqual(self.hits('movie'), [])
        with closing(self.catalog._connect()) as db, db:
            db.execute('UPDATE libraries SET root_key=? WHERE id=?', (key, self.lid))
        with self.assertRaises(sqlite3.OperationalError):
            self.hits('movie')

    def test_lexical_scope_still_validates_malformed_empty_root_paths(self):
        for raw in (b'/bytes/not/a/path', b'bad\x00bytes'):
            with self.subTest(raw=raw):
                with closing(self.catalog._connect()) as db, db:
                    db.execute('UPDATE libraries SET path=? WHERE id=?', (raw, self.lid))
                with self.assertRaises(TypeError):
                    self.catalog.search('movie', [self.lid], 1)

    def test_lexical_scope_preserves_the_binding_order_for_adapters(self):
        class Alias(str):
            pass

        other = self.base / 'assembled-library'
        other.mkdir()
        target = self.catalog.add_library(str(other))['id']
        (other / 'movie.mp4').write_bytes(b'fixture')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(target)
        for kind in (str, Alias):
            saved = sqlite3.adapters.get((kind, sqlite3.PrepareProtocol))
            actual_ids = iter((self.lid, target))
            sqlite3.register_adapter(kind, lambda _: next(actual_ids))
            try:
                result = self.catalog.search('movie', [kind('request')], 1)
                self.assertEqual([(row['title'], row['library_id']) for row in result], [('movie', target)])
            finally:
                if saved is None:
                    sqlite3.adapters.pop((kind, sqlite3.PrepareProtocol), None)
                else:
                    sqlite3.register_adapter(kind, saved)

    def test_browse_scope_preserves_id_error_order_and_offline_filtering(self):
        other = self.base / 'other-scope'
        other.mkdir()
        other_id = self.catalog.add_library(str(other))['id']
        with closing(self.catalog._connect()) as db, db:
            db.execute("UPDATE libraries SET status='offline' WHERE id=?", (other_id,))
        values = (self.lid, other_id, 'missing-a', 'missing-b', '\ud800')
        for size in range(1, 4):
            for ids in product(values, repeat=size):
                expected = None
                for item in dict.fromkeys(ids):
                    if item == '\ud800':
                        expected = UnicodeEncodeError
                        break
                    if item.startswith('missing-'):
                        expected = KeyError
                        break
                with self.subTest(ids=ids):
                    if expected is None:
                        self.assertEqual(self.catalog.search('', list(ids), 1), [])
                    else:
                        with self.assertRaises(expected) as error:
                            self.catalog.search('', list(ids), 1)
                        if expected is KeyError:
                            self.assertEqual(error.exception.args, (next(item for item in ids if item.startswith('missing-')),))
        with closing(self.catalog._connect()) as db:
            db.execute('CREATE TEMP TABLE scope(id TEXT PRIMARY KEY)')
            catalog._prepare_browse_scope(db, [other_id, self.lid, other_id])
            self.assertEqual([row['id'] for row in db.execute('SELECT id FROM scope ORDER BY rowid')], [self.lid])

    def test_browse_scope_preserves_string_subclass_bindings_and_error_precedence(self):
        class Ref(str):
            pass

        sqlite3.register_adapter(Ref, lambda value: object() if value == 'invalid' else str(value))
        class EqualRefs(str):
            def __eq__(self, other):
                return isinstance(other, EqualRefs)
            def __hash__(self):
                return 1

        sqlite3.register_adapter(EqualRefs, str)
        try:
            self.assertEqual(self.catalog.search('', [Ref(self.lid), EqualRefs('missing')], 0), [])
            self.assertEqual(self.catalog.search('', [EqualRefs(self.lid), EqualRefs('missing')], 1), [])
            with self.assertRaises(KeyError) as missing:
                self.catalog.search('', ['missing-first', Ref('invalid')], 1)
            self.assertEqual(missing.exception.args, ('missing-first',))
            with self.assertRaises(sqlite3.ProgrammingError):
                self.catalog.search('', [Ref(self.lid), Ref('invalid'), 'missing-last'], 1)
        finally:
            sqlite3.adapters.pop((Ref, sqlite3.PrepareProtocol), None)
            sqlite3.adapters.pop((EqualRefs, sqlite3.PrepareProtocol), None)
        old_adapter = sqlite3.adapters.get((str, sqlite3.PrepareProtocol))
        sqlite3.register_adapter(str, lambda value: 'mapped' if value == self.lid else value)
        try:
            with self.assertRaises(KeyError) as missing:
                self.catalog.search('', [self.lid], 1)
            self.assertEqual(missing.exception.args, (self.lid,))
        finally:
            if old_adapter is None:
                sqlite3.adapters.pop((str, sqlite3.PrepareProtocol), None)
            else:
                sqlite3.register_adapter(str, old_adapter)

    def test_browse_rejects_root_swapped_after_first_candidate(self):
        other = self.base / 'second-root'
        other.mkdir()
        other_id = self.catalog.add_library(str(other))['id']
        for root, library, name in ((self.root, self.lid, '00-first'), (other, other_id, '10-second')):
            (root / f'{name}.mp4').write_bytes(name.encode())
            with patch.object(catalog, '_duration_ms', return_value=1000):
                self.catalog.scan(library)
        # Prepare the replacement hard link before indexing so its signature remains unchanged during the swap.
        replacement = self.base / 'replacement-root'
        replacement.mkdir()
        try:
            os.link(other / '10-second.mp4', replacement / '10-second.mp4')
        except OSError as exc:
            self.skipTest(f'hard links unavailable: {exc}')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.catalog.scan(other_id)  # Creating the hard link changes the source file ctime.
        signature = catalog._signature(catalog._stat(other / '10-second.mp4'))
        current_path = catalog._current_path
        parked = self.base / 'parked-root'

        def replace_on_first(row):
            result = current_path(row)
            if row['library_id'] == self.lid:
                self.assertEqual(other.resolve(strict=True), self.base / 'second-root')
                self.assertFalse(parked.exists())
                other.rename(parked)
                replacement.rename(other)
                self.assertEqual(catalog._signature(catalog._stat(other / '10-second.mp4')), signature)
            return result

        with patch.object(catalog, '_current_path', side_effect=replace_on_first):
            result = self.catalog.search('', [self.lid, other_id], 2)
        self.assertEqual([item['title'] for item in result], ['00-first'])

    def test_variable_frame_timestamps_and_nonzero_origin(self):
        # Five presentations at 0, 0.25, 1, 2.25, 4 seconds, plus one 0.25 s frame duration.
        movie(self.root / "节奏.mp4", "1.25", offset=7,
              filters=("-vf", "setpts=N*N", "-fps_mode", "vfr"))
        self.catalog.scan(self.lid)
        clip, = self.hits()
        self.assertEqual((clip["start_ms"], clip["end_ms"], clip["duration_ms"]), (0, 4250, 4250))

    def test_fractional_stream_origin_uses_exact_pts(self):
        movie(self.root / "三分之一.mp4", "4", offset="7.333333", rate=3,
              filters=("-video_track_timescale", "3", "-movie_timescale", "3"))
        self.catalog.scan(self.lid)
        clip, = self.hits()
        self.assertEqual(clip["duration_ms"], 4000)

    def test_persistence_subtitle_edits_and_source_replacement(self):
        source = movie(self.root / "长镜头.mp4", "4.5")
        sub = source.with_suffix(".srt")
        sub.write_text("1\n00:00:01,250 --> 00:00:02,250\n准备开拍\n", encoding="utf-8")
        encoder = TestEncoder()
        self.catalog.scan(self.lid, encoder)
        original, = self.hits()
        old_cue, = self.hits("开拍")
        self.catalog = Catalog(self.data)
        self.assertEqual(self.catalog.add_library(str(self.root))["id"], self.lid)
        self.assertEqual(self.hits(), [original])
        with patch("cueback.catalog._duration_ms", side_effect=AssertionError("unnecessary ffprobe")):
            self.catalog.scan(self.lid, encoder)
            os.utime(source, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns + 2_000_000))
            self.catalog.scan(self.lid, encoder)
            self.assertEqual(self.hits(), [original])
            sub.write_text("1\n00:00:03,000 --> 00:00:04,000\n拍摄结束\n", encoding="utf-8")
            self.catalog.scan(self.lid, encoder)
        self.assertEqual(len(encoder.clips), 1)
        self.assertEqual(self.hits("开拍"), [])
        self.assertEqual(self.hits("结束")[0]["revision"], original["revision"])
        with self.assertRaises(KeyError):
            self.catalog.resolve(old_cue["id"])
        movie(source, "2.0", color="blue")
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(original["id"])
        self.assertEqual(self.hits(), [])
        self.catalog.scan(self.lid, encoder)
        updated, = self.hits()
        self.assertEqual(updated["asset_id"], original["asset_id"])
        self.assertNotEqual(updated["revision"], original["revision"])
        self.assertNotEqual(updated["id"], original["id"])
        self.assertEqual(len(encoder.clips), 2)
        with self.assertRaises(KeyError):
            self.catalog.resolve(original["id"])
        source.unlink()
        status = self.catalog.scan(self.lid)
        self.assertEqual((status["asset_count"], status["clip_count"]), (0, 0))

    def test_catalog_passes_the_current_file_signature_to_the_restricted_protocol(self):
        source = movie(self.root / "受限编码.mp4", "4")
        encoder = CatalogProtocolEncoder()
        self.catalog.scan(self.lid, encoder)
        expected = catalog._signature(catalog._stat(source))
        self.assertTrue(encoder.expected)
        self.assertTrue(all(call[0] == source and call[3] == expected
                            for call in encoder.expected))

    def test_source_change_during_encoding_does_not_publish_staged_vectors(self):
        source = movie(self.root / "编码中变化.mp4", "24")

        class ChangingEncoder(CatalogProtocolEncoder):
            def _encode_clip_for_catalog(encoder, path, start_ms, end_ms,
                                         *, expected_file_sig):
                result = super()._encode_clip_for_catalog(
                    path, start_ms, end_ms, expected_file_sig=expected_file_sig)
                path.write_bytes(b"changed after encoding")
                return result

        with self.assertRaises(CatalogError):
            self.catalog.scan(self.lid, ChangingEncoder())
        with closing(sqlite3.connect(self.catalog._database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM models").fetchone()[0], 0)

    def test_isolation_offline_retention_and_symlink_substitution(self):
        other = self.base / "其他库"
        other.mkdir()
        oid = self.catalog.add_library(str(other))["id"]
        prefix = self.root / "下层"
        prefix.mkdir()
        inside = movie(prefix / "本库.mp4", "2")
        outside = movie(other / "隔壁.mp4", "2", color="blue")
        (other / "隔壁.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n隔壁台词\n", encoding="utf-8")
        try:
            (self.root / "外部文件.mp4").symlink_to(outside)
            (self.root / "外部目录").symlink_to(other, target_is_directory=True)
            inside.with_suffix(".srt").symlink_to(other / "隔壁.srt")
            (self.root / "循环.mp4").symlink_to(self.root / "循环.mp4")
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(self.root / "外部目录"))
        self.assertEqual(self.catalog.scan(self.lid)["clip_count"], 1)
        self.catalog.scan(oid)
        clip, = self.hits()
        self.assertEqual(clip["title"], "本库")
        self.assertEqual(self.hits("隔壁"), [])
        self.assertEqual(self.catalog.search("隔壁台词", [oid], 10)[0]["library_id"], oid)
        self.assertEqual(self.catalog.search("", [], 10), [])
        parked = self.base / "暂时离线"
        self.root.rename(parked)
        for empty_mountpoint in (False, True):
            if empty_mountpoint:
                self.root.mkdir()
            state = self.catalog.scan(self.lid)
            self.assertEqual((state["status"], state["asset_count"], state["clip_count"]), ("offline", 1, 1))
            self.assertEqual(self.hits(), [])
            with self.assertRaises(FileNotFoundError):
                self.catalog.resolve(clip["id"])
        self.root.rmdir()
        parked.rename(self.root)
        self.assertEqual(self.catalog.scan(self.lid)["status"], "ready")
        self.assertEqual(self.hits(), [clip])
        # The original file remains physically present behind a new symlink ancestor.
        saved = self.base / "原目录"
        prefix.rename(saved)
        prefix.symlink_to(saved, target_is_directory=True)
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(clip["id"])
        self.assertEqual(self.hits(), [])
        self.assertEqual(self.catalog.scan(self.lid)["asset_count"], 0)

    def test_bad_file_and_interrupted_directory_walk_preserve_other_assets(self):
        bad = self.root / "01-broken.mp4"
        bad.write_bytes(b"not video")
        movie(self.root / "02-good.mp4", "2")
        movie(self.root / "03-good.mp4", "2")
        with self.assertRaises(CatalogError):
            self.catalog.scan(self.lid)
        status, = self.catalog.libraries()
        self.assertEqual((status["status"], status["asset_count"]), ("error", 2))
        self.assertEqual(len(self.hits()), 2)
        bad.unlink()
        self.catalog.scan(self.lid)

        def interrupted(root):
            yield root / "02-good.mp4", []
            raise PermissionError("unreadable subtree")

        with patch("cueback.catalog._walk", interrupted), self.assertRaises(CatalogError):
            self.catalog.scan(self.lid)
        self.assertEqual(len(self.hits()), 2)
        self.assertEqual(self.catalog.scan(self.lid)["status"], "ready")

    def test_fused_semantic_ranking_keeps_distinct_events_and_enforces_scope(self):
        other = self.base / "其他库"
        other.mkdir()
        oid = self.catalog.add_library(str(other))["id"]
        for directory, stem in ((self.root, "长片"), (self.root, "短片"), (other, "隐私素材")):
            (directory / (stem + ".mp4")).write_bytes(stem.encode())
        (self.root / "长片.srt").write_text("1\n00:00:00,500 --> 00:00:01,750\n又失约了\n\n"
                                            "2\n00:00:34,050 --> 00:00:35,125\n又失约了\n", encoding="utf-8")

        def encode(path, start):
            if path.stem == "长片":
                return {0: [1, 2], 8000: [1, 4], 32000: [8, 0]}.get(start, [0, 2])
            return [6, 8] if path.stem == "短片" else [1, 0]

        encoder = TestEncoder(encode)
        with patch("cueback.catalog._duration_ms", lambda path: 48000 if path.stem == "长片" else 6000):
            self.catalog.scan(self.lid, encoder)
            self.catalog.scan(oid, encoder)
        self.assertEqual(self.hits("两人缓慢靠拢"), [])
        semantic = self.hits("两人缓慢靠拢", encoder)
        self.assertEqual([(r["title"], r["start_ms"]) for r in semantic], [("长片", 32000), ("短片", 0), ("长片", 0)])
        self.assertTrue(all(r["kind"] == "semantic" and "余弦" in r["evidence"] for r in semantic))
        fused = self.hits("失约", encoder)
        self.assertEqual([(r["kind"], r["start_ms"]) for r in fused[:2]], [("subtitle", 34050), ("subtitle", 500)])
        self.assertNotIn(32000, [r["start_ms"] for r in fused])
        self.assertTrue(all(r["library_id"] == self.lid for r in fused))
        self.assertEqual(self.hits("失约", encoder, limit=1), fused[:1])
        fresh = TestEncoder()
        fresh.fingerprint = "new-revision"
        self.assertEqual(self.hits("两人缓慢靠拢", fresh), [])
        self.assertEqual([r["kind"] for r in self.hits("失约", fresh)], ["subtitle", "subtitle"])
        self.assertEqual(Catalog(self.data).search("两人缓慢靠拢", [self.lid], 20, encoder), semantic)

        class CandidateIndex:
            def window_ids(index, db, fingerprint, unit, limit):
                self.assertEqual(fingerprint, encoder.fingerprint)
                self.assertEqual([row[0] for row in db.execute('SELECT id FROM temp.scope')], [self.lid])
                # Inject an out-of-scope ID to verify the final join rechecks scope.
                foreign_id = db.execute("""SELECT c.rowid FROM clips c JOIN assets a ON c.asset_id=a.id
                                           WHERE a.library_id=? LIMIT 1""", (oid,)).fetchone()[0]
                local_id = db.execute('SELECT rowid FROM clips WHERE id=?', (semantic[1]['id'],)).fetchone()[0]
                return [foreign_id, local_id]

        index = CandidateIndex()
        self.assertEqual(self.catalog.search('两人缓慢靠拢', [self.lid], 1, encoder, candidate_index=index), semantic[1:2])
        self.assertEqual(self.catalog.search('两人缓慢靠拢', [self.lid], 20, encoder, candidate_index=index), semantic)
        self.assertEqual(self.catalog.search('失约', [self.lid], 1, encoder, candidate_index=index), fused[:1])

    def test_model_failure_rolls_back_only_that_films_vectors(self):
        for name in ("a", "b"):
            (self.root / (name + ".mp4")).write_bytes(name.encode())

        def failing(path, start):
            if path.stem == "a" and start:
                raise RuntimeError("decoder failed")
            return [2, 0]

        encoder = TestEncoder(failing)
        with patch("cueback.catalog._duration_ms", return_value=24000), self.assertRaisesRegex(ModelError, "decoder failed"):
            self.catalog.scan(self.lid, encoder)
        self.assertEqual(self.catalog.libraries()[0]["status"], "error")
        self.assertEqual([r["title"] for r in self.hits()], ["a", "b"])
        self.assertEqual([r["title"] for r in self.hits("靠拢", encoder)], ["b"])
        retry = TestEncoder()
        self.assertEqual(self.catalog.scan(self.lid, retry)["status"], "ready")
        self.assertEqual([name for name, _, _ in retry.clips], ["a", "a"])
        self.assertEqual({r["title"] for r in self.hits("靠拢", retry)}, {"a", "b"})
        other = TestEncoder(lambda path, start: [1, 0, 0] if start else [1, 1])
        other.fingerprint = "changing-width"
        with self.assertRaisesRegex(ModelError, "维数"):
            self.catalog.scan(self.lid, other)
        self.assertEqual(self.hits("靠拢", other), [])
        self.assertEqual({r["title"] for r in self.hits("靠拢", retry)}, {"a", "b"})
        for invalid in ([], [0, 0], [float("nan"), 0], [float("inf"), 0], [1, 0, 0]):
            with self.subTest(query_vector=invalid), patch.object(retry, "encode_query", return_value=invalid):
                with self.assertRaises(ModelError):
                    self.hits("靠拢", retry)
        with patch.object(retry, "encode_query", side_effect=OSError("runtime unavailable")):
            with self.assertRaisesRegex(ModelError, "runtime unavailable"):
                self.hits("a", retry)
            self.assertEqual(len(self.hits("", retry)), 2)

    def test_slow_encoder_allows_other_libraries_to_publish_and_readers_to_browse(self):
        second = self.base / "第二库"
        second.mkdir()
        oid = self.catalog.add_library(str(second))["id"]
        (self.root / "first.mp4").write_bytes(b"first")
        (second / "second.mp4").write_bytes(b"second")
        peer = Catalog(self.data)
        entered, release = threading.Event(), threading.Event()

        def wait_once(path, start):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("encoder wait timed out")
            return [1, 0]

        encoder = TestEncoder(wait_once)
        with patch("cueback.catalog._duration_ms", return_value=16000), ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.catalog.scan, self.lid, encoder)
            try:
                self.assertTrue(entered.wait(5))
                duplicate = pool.submit(peer.scan, self.lid, encoder)
                other = pool.submit(peer.scan, oid)
                self.assertEqual(other.result(timeout=3)["status"], "ready")
                current = {row["id"]: row["status"] for row in peer.libraries()}
                self.assertEqual(current, {self.lid: "scanning", oid: "ready"})
                self.assertEqual(len(peer.search("", [self.lid, oid], 5)), 2)
                with patch.object(encoder, 'encode_query', side_effect=AssertionError('no publishable vectors')):
                    self.assertEqual(peer.search('something else', [self.lid], 5, encoder), [])
                    self.assertEqual([hit['kind'] for hit in peer.search('first', [self.lid], 5, encoder)], ['title'])
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)["status"], "ready")
            self.assertEqual(duplicate.result(timeout=5)["status"], "ready")
        self.assertEqual(len(encoder.clips), 1)

    def test_validation(self):
        with self.assertRaises((ValueError, KeyError)):
            self.catalog.scan("missing")
        with self.assertRaises(KeyError):
            self.catalog.resolve("../movie.mp4")
        with self.assertRaises(KeyError):
            self.catalog.search("", ["missing"], 1)
        for path in ("", str(self.base / "missing"), str(self.data / "catalog.sqlite3")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.catalog.add_library(path)
        for query, ids, limit in ((None, [self.lid], 1), ("", self.lid, 1), ("", [self.lid], -1)):
            with self.subTest(query=query, ids=ids, limit=limit), self.assertRaises(ValueError):
                self.catalog.search(query, ids, limit)
        self.assertEqual(self.hits("anything", limit=0), [])


class GenerationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "generation-root"
        self.root.mkdir()
        self.data = self.base / "generation-data"
        self.catalog = Catalog(self.data)
        self.library = self.catalog.add_library(str(self.root))
        self.lid = self.library["id"]

    def movie(self, name="movie.mp4", content=b"video"):
        path = self.root / name
        path.write_bytes(content)
        return path

    def scan(self, encoder=None, duration=24000):
        with patch("cueback.catalog._duration_ms", return_value=duration):
            return self.catalog.scan(self.lid, encoder)

    def generation(self, fingerprint="test-v1"):
        return self.catalog.generation(self.lid, fingerprint)

    def connect(self):
        db = sqlite3.connect(self.catalog._database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def default_connect(self):
        return sqlite3.connect(self.catalog._database, timeout=30)

    def test_generation_api_is_read_only_and_validates_inputs(self):
        initial = self.generation()
        self.assertEqual(initial["library_id"], self.lid)
        self.assertEqual(initial["model_fingerprint"], "test-v1")
        self.assertGreaterEqual(initial["library_generation"], 1)
        self.assertEqual(initial["generation"], 0)
        self.assertIsNone(initial["missing_vectors"])
        self.assertFalse(initial["initialized"])
        self.assertEqual(initial["trust_scope"], "process")
        self.assertRegex(initial["incarnation"], r"^[0-9a-f]{64}$")
        self.assertRegex(initial["index_token"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.catalog.get_generation(self.lid, "test-v1"), initial)
        with closing(self.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM vector_generations").fetchone()[0], 0,
            )
        for library_id, fingerprint in (("", "test-v1"), (None, "test-v1"),
                                        (self.lid, ""), (self.lid, None)):
            with self.subTest(library_id=library_id, fingerprint=fingerprint):
                with self.assertRaises(ValueError):
                    self.catalog.generation(library_id, fingerprint)
        with self.assertRaises(KeyError):
            self.catalog.generation("missing-library", "test-v1")

    def test_incarnation_prevents_cross_process_and_restore_aba_reuse(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        script = r"""
import json
import sys
from cueback.catalog import Catalog

catalog = Catalog(sys.argv[1])
print(json.dumps(catalog.generation(sys.argv[2], sys.argv[3]), ensure_ascii=True))
"""
        observed = []
        for _ in range(2):
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script, str(self.data), self.lid, "test-v1"],
                cwd=Path(catalog.__file__).resolve().parents[1],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
            observed.append(json.loads(completed.stdout))
        persisted = ("library_generation", "generation", "missing_vectors", "initialized")
        for current in observed:
            for key in persisted:
                self.assertEqual(current[key], before[key])
            self.assertNotEqual(current["incarnation"], before["incarnation"])
            self.assertNotEqual(current["index_token"], before["index_token"])
        self.assertNotEqual(observed[0]["incarnation"], observed[1]["incarnation"])
        self.assertNotEqual(observed[0]["index_token"], observed[1]["index_token"])

        database = self.catalog._database
        with closing(self.connect()) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        # Keep the old file allocated so its filesystem ID cannot be reused.
        self.assertEqual(database.resolve(), self.data / 'catalog.sqlite3')
        parked = self.base / 'previous-catalog.sqlite3'
        self.assertFalse(parked.exists())
        database.rename(parked)
        shutil.copy2(parked, database)
        restored = self.generation()
        for key in persisted:
            self.assertEqual(restored[key], before[key])
        self.assertNotEqual(restored["incarnation"], before["incarnation"])
        self.assertNotEqual(restored["index_token"], before["index_token"])

    def test_restart_and_noop_scan_preserve_generations(self):
        source = self.movie()
        source.with_suffix(".srt").write_text(
            "1\n00:00:01,000 --> 00:00:02,000\n第一句\n", encoding="utf-8",
        )
        encoder = TestEncoder()
        self.scan(encoder)
        before = self.generation()
        self.assertTrue(before["initialized"])
        self.assertEqual(before["missing_vectors"], 0)

        reopened = Catalog(self.data)
        self.assertEqual(reopened.generation(self.lid, encoder.fingerprint), before)
        calls = len(encoder.clips)
        with patch("cueback.catalog._duration_ms", side_effect=AssertionError("no ffprobe expected")):
            state = reopened.scan(self.lid, encoder)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(len(encoder.clips), calls)
        self.assertEqual(reopened.generation(self.lid, encoder.fingerprint), before)
        self.assertEqual(reopened.add_library(str(self.root))["id"], self.lid)
        self.assertEqual(reopened.generation(self.lid, encoder.fingerprint), before)

        with closing(self.connect()) as db, db:
            db.execute("UPDATE libraries SET scan_token='token-only', status='scanning' WHERE id=?",
                       (self.lid,))
        self.assertEqual(self.catalog.generation(self.lid, encoder.fingerprint), before)

    def test_opening_an_existing_catalog_adds_the_browse_index_without_changing_epochs(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        hits = self.catalog.search('', [self.lid], 5)
        with closing(self.connect()) as db, db:
            schema_version = db.execute('PRAGMA user_version').fetchone()[0]
            db.execute('DROP INDEX IF EXISTS asset_browse')
        self.assertEqual(self.catalog.search('', [self.lid], 5), hits)

        reopened = Catalog(self.data)
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], schema_version)
            columns = [row['name'] for row in db.execute('PRAGMA index_info(asset_browse)')]
            self.assertEqual(columns, ['library_id', 'title', 'id'])
        self.assertEqual(reopened.generation(self.lid, 'test-v1'), before)
        self.assertEqual(reopened.search('', [self.lid], 5), hits)

    def test_catalog_can_browse_a_read_only_snapshot_without_the_optional_index(self):
        class ReadOnlyCatalog(Catalog):
            def _connect(self):
                db = sqlite3.connect(self._database.as_uri() + '?mode=ro', uri=True)
                db.row_factory = sqlite3.Row
                return db

        self.movie()
        self.scan()
        expected = self.catalog.search('', [self.lid], 5)
        self.assertEqual(len(expected), 1)
        with closing(self.connect()) as db, db:
            db.execute('DROP INDEX IF EXISTS asset_browse')
        read_only = ReadOnlyCatalog(self.data)
        self.assertEqual(read_only.search('', [self.lid], 5), expected)

    def test_subtitle_and_source_changes_are_monotonic_and_atomic(self):
        source = self.movie()
        subtitle = source.with_suffix(".srt")
        subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\n旧台词\n", encoding="utf-8")
        encoder = TestEncoder()
        self.scan(encoder)
        before = self.generation()
        window_calls = len(encoder.clips)

        subtitle.write_text("1\n00:00:03,000 --> 00:00:04,000\n新台词\n", encoding="utf-8")
        self.scan(encoder)
        after_subtitle = self.generation()
        self.assertGreater(after_subtitle["library_generation"], before["library_generation"])
        self.assertGreater(after_subtitle["generation"], before["generation"])
        self.assertEqual(after_subtitle["missing_vectors"], 0)
        self.assertEqual(len(encoder.clips), window_calls)

        source.write_bytes(b"replacement-video")
        self.scan(encoder)
        after_source = self.generation()
        self.assertGreater(after_source["library_generation"], after_subtitle["library_generation"])
        self.assertGreater(after_source["generation"], after_subtitle["generation"])
        self.assertEqual(after_source["missing_vectors"], 0)
        self.assertGreater(len(encoder.clips), window_calls)
        source.unlink()
        self.assertEqual(self.scan(encoder)["status"], "ready")
        after_delete = self.generation()
        self.assertGreater(after_delete["library_generation"], after_source["library_generation"])
        self.assertGreater(after_delete["generation"], after_source["generation"])
        self.assertEqual(after_delete["missing_vectors"], 0)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM clip_delete_guard").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 0)

    def test_root_offline_transition_bumps_both_epochs_once_per_change(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        parked = self.base / "parked-root"
        self.root.rename(parked)
        self.root.mkdir()

        state = self.scan()
        self.assertEqual(state["status"], "offline")
        offline = self.generation()
        self.assertGreater(offline["library_generation"], before["library_generation"])
        self.assertGreater(offline["generation"], before["generation"])

        self.assertEqual(self.root.resolve(), self.base / 'generation-root')
        self.root.rmdir()
        parked.rename(self.root)
        self.assertEqual(self.scan()["status"], "ready")
        online = self.generation()
        self.assertGreater(online["library_generation"], offline["library_generation"])
        self.assertGreater(online["generation"], offline["generation"])

    def test_missing_vectors_retries_model_switch_and_direct_vector_delete(self):
        for name in ("a.mp4", "b.mp4"):
            self.movie(name, name.encode())

        def fail_b(path, start):
            if path.stem == "b" and start:
                raise RuntimeError("decoder failed")
            return [2, 0]

        failing = TestEncoder(fail_b)
        with self.assertRaisesRegex(ModelError, "decoder failed"):
            self.scan(failing)
        failed = self.generation()
        self.assertTrue(failed["initialized"])
        self.assertEqual(failed["missing_vectors"], 2)
        self.assertGreater(failed["generation"], 0)

        retry = TestEncoder()
        self.assertEqual(self.scan(retry)["status"], "ready")
        complete = self.generation()
        self.assertEqual(complete["missing_vectors"], 0)
        self.assertGreater(complete["generation"], failed["generation"])

        def fail_everything(path, start):
            raise RuntimeError("model unavailable")

        unavailable = TestEncoder(fail_everything)
        unavailable.fingerprint = "test-unavailable"
        with self.assertRaisesRegex(ModelError, "model unavailable"):
            self.scan(unavailable)
        no_vectors = self.generation(unavailable.fingerprint)
        self.assertTrue(no_vectors["initialized"])
        self.assertEqual(no_vectors["missing_vectors"], 4)

        old_model = self.generation(retry.fingerprint)
        next_model = TestEncoder()
        next_model.fingerprint = "test-v2"
        self.scan(next_model)
        unchanged = self.generation(retry.fingerprint)
        self.assertEqual(unchanged["generation"], old_model["generation"])
        self.assertEqual(unchanged["missing_vectors"], old_model["missing_vectors"])
        switched = self.generation(next_model.fingerprint)
        self.assertTrue(switched["initialized"])
        self.assertEqual(switched["missing_vectors"], 0)

        with closing(self.connect()) as db:
            clip_id = db.execute("""SELECT clip_id FROM vectors WHERE fingerprint=?
                                    LIMIT 1""", (retry.fingerprint,)).fetchone()[0]
            with db:
                db.execute("DELETE FROM vectors WHERE fingerprint=? AND clip_id=?",
                           (retry.fingerprint, clip_id))
        deleted = self.generation(retry.fingerprint)
        self.assertEqual(deleted["missing_vectors"], 1)
        self.assertGreater(deleted["generation"], old_model["generation"])
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO vectors VALUES(?,?,?)",
                       (clip_id, retry.fingerprint, struct.pack("<2f", 0.0, 1.0)))
        restored = self.generation(retry.fingerprint)
        self.assertEqual(restored["missing_vectors"], 0)
        self.assertGreater(restored["generation"], deleted["generation"])
        with closing(self.connect()) as db, db:
            db.execute("UPDATE vectors SET embedding=? WHERE clip_id=? AND fingerprint=?",
                       (struct.pack("<2f", 1.0, 0.0), clip_id, retry.fingerprint))
        updated = self.generation(retry.fingerprint)
        self.assertGreater(updated["library_generation"], restored["library_generation"])
        self.assertGreater(updated["generation"], restored["generation"])
        self.assertEqual(updated["missing_vectors"], 0)

    def test_asset_delete_removes_missing_windows_and_changes_index_revision(self):
        self.movie('indexed.mp4')
        self.scan(TestEncoder())
        missing = self.movie('pending.mp4', b'pending')
        self.scan()
        self.assertEqual(self.generation()['missing_vectors'], 2)
        with closing(self.connect()) as db:
            revision_sql = 'SELECT revision FROM library_index_revisions WHERE library_id=?'
            before = db.execute(revision_sql, (self.lid,)).fetchone()[0]
            try:
                with db:
                    db.execute("DELETE FROM assets WHERE relpath='pending.mp4'")
                    self.assertNotEqual(db.execute(revision_sql, (self.lid,)).fetchone()[0], before)
                    raise RuntimeError('rollback')
            except RuntimeError as exc:
                self.assertEqual(str(exc), 'rollback')
            self.assertEqual(db.execute(revision_sql, (self.lid,)).fetchone()[0], before)
        missing.unlink()
        self.scan()
        self.assertEqual(self.generation()['missing_vectors'], 0)
        with closing(self.connect()) as db:
            self.assertNotEqual(db.execute(revision_sql, (self.lid,)).fetchone()[0], before)

    def test_insert_or_replace_vector_is_rejected_without_losing_missing_count(self):
        for name in ("a.mp4", "b.mp4"):
            self.movie(name, name.encode())
        self.scan(TestEncoder())
        with closing(self.default_connect()) as db:
            self.assertEqual(db.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 0)
            rows = db.execute(
                "SELECT clip_id, fingerprint, embedding FROM vectors ORDER BY clip_id",
            ).fetchall()
            victim, existing = rows[0], rows[1]
            with db:
                db.execute(
                    "DELETE FROM vectors WHERE clip_id=? AND fingerprint=?",
                    victim[:2],
                )
        deleted = self.generation()
        self.assertEqual(deleted["missing_vectors"], 1)

        replacement = struct.pack("<2f", 0.0, 1.0)
        with closing(self.default_connect()) as db:
            db.execute("BEGIN")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "INSERT OR REPLACE"):
                db.execute(
                    "INSERT OR REPLACE INTO vectors VALUES(?,?,?)",
                    (existing[0], existing[1], replacement),
                )
            db.rollback()
            self.assertEqual(
                db.execute(
                    "SELECT embedding FROM vectors WHERE clip_id=? AND fingerprint=?",
                    existing[:2],
                ).fetchone()[0],
                existing[2],
            )
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 3)

        after = self.generation()
        self.assertEqual(after, deleted)
        self.assertEqual(after["missing_vectors"], 1)

    def test_unsupported_direct_identity_and_clip_updates_are_rejected(self):
        self.movie()
        self.scan(TestEncoder())
        other_root = self.base / "other-generation-root"
        other_root.mkdir()
        other_id = self.catalog.add_library(str(other_root))["id"]
        before = self.generation()

        with closing(self.default_connect()) as db:
            self.assertEqual(db.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
            asset_id = db.execute("SELECT id FROM assets LIMIT 1").fetchone()[0]
            asset_row = db.execute("SELECT * FROM assets LIMIT 1").fetchone()
            clip_row = db.execute("SELECT * FROM clips WHERE kind='window' LIMIT 1").fetchone()
            vector_key = db.execute(
                "SELECT clip_id, fingerprint FROM vectors LIMIT 1",
            ).fetchone()
            attempts = (
                ("UPDATE assets SET library_id=?", (other_id,), "素材 ID"),
                ("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?,?,?,?)",
                 (asset_row[0], other_id, *asset_row[2:]), "INSERT OR REPLACE"),
                ("UPDATE clips SET start_ms=start_ms + 1", (), "更新片段"),
                ("UPDATE vectors SET clip_id='replacement-clip'", (), "向量 ID"),
                ("UPDATE vectors SET fingerprint='test-v2'", (), "向量 ID"),
            )
            for statement, parameters, message in attempts:
                with self.subTest(statement=statement):
                    db.execute("BEGIN")
                    with self.assertRaisesRegex(sqlite3.IntegrityError, message):
                        db.execute(statement, parameters)
                    db.rollback()
            db.execute("BEGIN")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "INSERT OR REPLACE"):
                db.execute("INSERT OR REPLACE INTO clips VALUES(?,?,?,?,?,?)", clip_row)
            db.rollback()
            self.assertEqual(
                db.execute("SELECT library_id FROM assets WHERE id=?", (asset_id,)).fetchone()[0],
                self.lid,
            )
            self.assertEqual(
                db.execute(
                    "SELECT clip_id, fingerprint FROM vectors LIMIT 1",
                ).fetchone(),
                vector_key,
            )
        self.assertEqual(self.generation(), before)

        with closing(self.default_connect()) as db, db:
            db.execute("UPDATE assets SET revision='direct-revision' WHERE id=?", (asset_id,))
        updated = self.generation()
        self.assertGreater(updated["library_generation"], before["library_generation"])
        self.assertGreater(updated["generation"], before["generation"])
        self.assertEqual(updated["missing_vectors"], 0)

    def test_rollback_reverts_generation_and_rows_together(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            db.execute("""INSERT INTO assets VALUES(
                          'rollback-asset', ?, 'rollback.mp4', 'rollback', 'rev',
                          'file-sig', 'subtitle-sig', 24000)""", (self.lid,))
            db.execute("""INSERT INTO clips VALUES(
                          'rollback-window', 'rollback-asset', 'window', 0, 16000, '窗口')""")
            db.execute("INSERT INTO models VALUES('rollback-model', 2)")
            db.execute("INSERT INTO vectors VALUES('rollback-window', 'rollback-model', ?)",
                       (struct.pack("<2f", 1.0, 0.0),))
            inside = db.execute("""SELECT generation, missing_vectors FROM vector_generations
                                   WHERE library_id=? AND fingerprint=?""",
                                (self.lid, "test-v1")).fetchone()
            self.assertGreater(inside["generation"], before["generation"])
            self.assertEqual(inside["missing_vectors"], 1)
            db.rollback()
        self.assertEqual(self.generation(), before)
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM assets WHERE id='rollback-asset'",
            ).fetchone())
            self.assertIsNone(db.execute(
                """SELECT 1 FROM vector_generations
                   WHERE library_id=? AND fingerprint='rollback-model'""", (self.lid,),
            ).fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM clip_delete_guard").fetchone()[0], 0)

    def test_delete_library_keeps_epochs_for_safe_recreation(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM libraries WHERE id=?", (self.lid,))
        with self.assertRaises(KeyError):
            self.generation()
        with closing(self.connect()) as db:
            library_epoch = db.execute(
                "SELECT generation FROM library_generations WHERE library_id=?", (self.lid,),
            ).fetchone()[0]
            vector_epoch, missing = db.execute(
                """SELECT generation, missing_vectors FROM vector_generations
                   WHERE library_id=? AND fingerprint=?""", (self.lid, "test-v1"),
            ).fetchone()
            self.assertGreaterEqual(library_epoch, before["library_generation"])
            self.assertGreaterEqual(vector_epoch, before["generation"])
            self.assertEqual(missing, 0)
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM clips").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM clip_delete_guard").fetchone()[0], 0)

        recreated = self.catalog.add_library(str(self.root))
        self.assertEqual(recreated["id"], self.lid)
        self.assertEqual(recreated["asset_count"], 0)
        after = self.generation()
        self.assertGreater(after["library_generation"], before["library_generation"])
        self.assertGreater(after["generation"], before["generation"])
        self.assertEqual(after["missing_vectors"], 0)

    def test_legacy_database_is_migrated_without_losing_data(self):
        legacy_root = self.base / "legacy-root"
        legacy_root.mkdir()
        source = legacy_root / "legacy.mp4"
        source.write_bytes(b"legacy video")
        legacy_data = self.base / "legacy-data"
        legacy_data.mkdir()
        database = legacy_data / "catalog.sqlite3"
        library_id = "legacy-library"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(LEGACY_SCHEMA)
            root_info = catalog._root_info(legacy_root)
            db.execute("INSERT INTO libraries VALUES(?,?,?,?,?,?)",
                       (library_id, str(legacy_root), "legacy", "ready", None,
                        catalog._root_key(root_info)))
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?)",
                       ("legacy-asset", library_id, source.name, "legacy", "revision",
                        catalog._signature(catalog._stat(source)), "subtitle-sig", 24000))
            db.executemany("INSERT INTO clips VALUES(?,?,?,?,?,?)", [
                ("legacy-window-0", "legacy-asset", "window", 0, 16000, "视频时间窗口"),
                ("legacy-window-1", "legacy-asset", "window", 8000, 24000, "视频时间窗口"),
                ("legacy-subtitle", "legacy-asset", "subtitle", 1000, 2000, "旧台词"),
            ])
            db.execute("INSERT INTO models VALUES('legacy-model', 2)")
            db.execute("INSERT INTO vectors VALUES('legacy-window-0', 'legacy-model', ?)",
                       (struct.pack("<2f", 1.0, 0.0),))

        migrated = Catalog(legacy_data)
        state, = migrated.libraries()
        self.assertEqual((state["status"], state["asset_count"], state["clip_count"]),
                         ("ready", 1, 3))
        generation = migrated.generation(library_id, "legacy-model")
        self.assertEqual(generation["library_generation"], 1)
        self.assertEqual(generation["generation"], 1)
        self.assertEqual(generation["missing_vectors"], 1)
        self.assertEqual(migrated.search("旧台词", [library_id], 10)[0]["evidence"], "旧台词")
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM clips").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 1)

        reopened = Catalog(legacy_data)
        self.assertEqual(reopened.generation(library_id, "legacy-model"), generation)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT INTO clips VALUES(?,?,?,?,?,?)",
                       ("legacy-subtitle-2", "legacy-asset", "subtitle", 3000, 4000, "新台词"))
        changed = reopened.generation(library_id, "legacy-model")
        self.assertGreater(changed["library_generation"], generation["library_generation"])
        self.assertGreater(changed["generation"], generation["generation"])
        self.assertEqual(changed["missing_vectors"], 1)

    def test_migration_rebuilds_counters_and_is_atomic(self):
        migration_root = self.base / "migration-root"
        migration_root.mkdir()
        source = migration_root / "migration.mp4"
        source.write_bytes(b"migration video")
        migration_data = self.base / "migration-data"
        migration_data.mkdir()
        database = migration_data / "catalog.sqlite3"
        library_id = "migration-library"
        asset_id = "migration-asset"
        clip_ids = ("migration-window-0", "migration-window-1")

        with closing(sqlite3.connect(database)) as db, db:
            db.executescript(catalog._SCHEMA)
            root_info = catalog._root_info(migration_root)
            db.execute("INSERT INTO libraries VALUES(?,?,?,?,?,?)",
                       (library_id, str(migration_root), "migration", "ready", None,
                        catalog._root_key(root_info)))
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?)",
                       (asset_id, library_id, source.name, "migration", "revision",
                        catalog._signature(catalog._stat(source)), "subtitle-sig", 24000))
            db.executemany("INSERT INTO clips VALUES(?,?,?,?,?,?)", [
                (clip_ids[0], asset_id, "window", 0, 16000, "视频时间窗口"),
                (clip_ids[1], asset_id, "window", 8000, 24000, "视频时间窗口"),
            ])
            db.execute("INSERT INTO models VALUES('migration-model', 2)")
            db.execute("INSERT INTO vectors VALUES(?, 'migration-model', ?)",
                       (clip_ids[0], struct.pack("<2f", 1.0, 0.0)))
            db.execute("UPDATE vector_generations SET missing_vectors=0")
            db.execute("CREATE TABLE migration_marker (value TEXT)")
            db.execute("DROP TRIGGER clip_generation_insert")
            db.execute("""CREATE TRIGGER clip_generation_insert
                          AFTER INSERT ON libraries
                          BEGIN
                              INSERT INTO migration_marker VALUES('old');
                          END""")
            db.execute("PRAGMA user_version=1")

        with patch.object(catalog, "_SCHEMA", catalog._SCHEMA + "\nNOT VALID SQL;\n"):
            with self.assertRaises(sqlite3.OperationalError):
                Catalog(migration_data)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT missing_vectors FROM vector_generations").fetchone()[0],
                0,
            )
            old_trigger = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='clip_generation_insert'",
            ).fetchone()[0]
            self.assertIn("migration_marker", old_trigger)

        migrated = Catalog(migration_data)
        generation = migrated.generation(library_id, "migration-model")
        self.assertEqual(generation["missing_vectors"], 1)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            trigger = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='clip_generation_insert'",
            ).fetchone()[0]
            self.assertNotIn("migration_marker", trigger)
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM clips").fetchone()[0], 2)

    def test_concurrent_processes_do_not_lose_generation_or_missing_updates(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        start = self.base / "start-writers"
        script = r"""
import os
import sqlite3
import sys
import time

database, library_id, prefix, count, start = sys.argv[1:]
while not os.path.exists(start):
    time.sleep(0.005)
db = sqlite3.connect(database, timeout=30)
db.execute("PRAGMA foreign_keys=ON")
for index in range(int(count)):
    asset_id = f"{prefix}-asset-{index}"
    clip_id = f"{prefix}-clip-{index}"
    with db:
        db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?)",
                   (asset_id, library_id, f"{prefix}-{index}.mp4", prefix,
                    "revision", "file-sig", "subtitle-sig", 16000))
        db.execute("INSERT INTO clips VALUES(?,?,?,?,?,?)",
                   (clip_id, asset_id, "window", 0, 16000, "视频时间窗口"))
db.close()
"""
        count = 10
        processes = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", script, str(self.catalog._database),
                 self.lid, prefix, str(count), str(start)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for prefix in ("writer-a", "writer-b")
        ]
        start.write_text("go", encoding="ascii")
        outputs = [process.communicate(timeout=60) for process in processes]
        for process, (stdout, stderr) in zip(processes, outputs):
            self.assertEqual(process.returncode, 0, stderr or stdout)

        after = self.generation()
        self.assertEqual(after["missing_vectors"], before["missing_vectors"] + 2 * count)
        self.assertGreaterEqual(
            after["library_generation"], before["library_generation"] + 4 * count,
        )
        self.assertGreaterEqual(after["generation"], before["generation"] + 4 * count)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM assets WHERE relpath LIKE 'writer-%'",
            ).fetchone()[0], 2 * count)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM clips WHERE id LIKE 'writer-%'",
            ).fetchone()[0], 2 * count)

    def test_crash_without_commit_does_not_publish_generation(self):
        self.movie()
        self.scan(TestEncoder())
        before = self.generation()
        marker = self.base / "crash-ready"
        script = r"""
import os
import sqlite3
import sys

database, library_id, marker = sys.argv[1:]
db = sqlite3.connect(database, timeout=30)
db.execute("PRAGMA foreign_keys=ON")
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?)",
           ("crash-asset", library_id, "crash.mp4", "crash", "revision",
            "file-sig", "subtitle-sig", 16000))
db.execute("INSERT INTO clips VALUES(?,?,?,?,?,?)",
           ("crash-clip", "crash-asset", "window", 0, 16000, "视频时间窗口"))
open(marker, "w").close()
os._exit(17)
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.catalog._database),
             self.lid, str(marker)],
            timeout=30, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(completed.returncode, 17, completed.stderr)
        self.assertTrue(marker.exists())
        self.assertEqual(self.generation(), before)
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM assets WHERE id='crash-asset'",
            ).fetchone())
            self.assertIsNone(db.execute(
                "SELECT 1 FROM clips WHERE id='crash-clip'",
            ).fetchone())


if __name__ == "__main__":
    unittest.main()
