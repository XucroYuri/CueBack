"""Local restart, scheduling and window checkpoint regressions. No model or media tools."""
from __future__ import annotations

import sqlite3
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cueback.catalog import Catalog
from cueback.index_checkpoint import WindowCheckpoints
from cueback.scan_jobs import ScanJobs


IDENTITY = dict(library_id='library-a', root_key='1:2', asset_id='asset-a',
                media_revision='revision-a', file_signature='file-a', model_fingerprint='model-a')
VECTOR = struct.pack('<2f', 0.6, 0.8)


def wait_for(read, accept=bool):
    deadline = time.monotonic() + 5
    while True:
        value = read()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f'Condition did not become true. Last value was {value!r}')
        time.sleep(0.01)


class LocalStateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.db_path = self.base / 'data' / 'scan-jobs.sqlite3'

    def queue(self, scan, **options):
        jobs = ScanJobs(self.db_path, scan, **options)
        self.addCleanup(jobs.stop, 5)
        return jobs


class ScanJobTests(LocalStateTest):
    def test_process_exit_recovers_same_job_with_progress_and_retry_history(self):
        original = self.queue(lambda library_id, report, **_: None)
        job_id = original.enqueue('library-a')['id']
        program = textwrap.dedent('''
            import os, sys, threading
            from cueback.scan_jobs import ScanJobs
            calls = 0
            def scan(library_id, report, *, source="manual"):
                global calls
                calls += 1
                report({'windows_done': calls})
                if calls == 1:
                    raise OSError('drive unavailable')
                os._exit(29)
            ScanJobs(sys.argv[1], scan, backoff_seconds=0.01).start()
            threading.Event().wait(5)
        ''')
        child = subprocess.run([sys.executable, '-B', '-c', program, str(self.db_path)],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=8)
        self.assertEqual(child.returncode, 29, child.stderr.decode())
        crashed = original.get(job_id)
        self.assertEqual((crashed['status'], crashed['attempts'], crashed['retries']), ('running', 2, 1))
        self.assertEqual(crashed['progress'], {'windows_done': 2})
        self.assertEqual(crashed['error'], 'drive unavailable')

        enumerating, resume = threading.Event(), threading.Event()
        def libraries():
            enumerating.set()
            if not resume.wait(4):
                raise TimeoutError('worker not released')
            return ['library-a']

        calls = []
        recovered = self.queue(lambda library_id, report, **_: calls.append(library_id),
                               list_libraries=libraries, interval_seconds=60)
        recovered.start()
        try:
            self.assertTrue(enumerating.wait(3))
            pending = recovered.get(job_id)
            self.assertEqual(pending['status'], 'pending')
            for field in ('id', 'attempts', 'retries', 'error', 'progress', 'created_at', 'source'):
                self.assertEqual(pending[field], crashed[field])
        finally:
            resume.set()
        finished = wait_for(lambda: recovered.get(job_id), lambda row: row['status'] == 'succeeded')
        self.assertEqual((finished['attempts'], finished['retries'], finished['error']), (3, 1, 'drive unavailable'))
        self.assertEqual(calls, ['library-a'])
        self.assertEqual([row['id'] for row in recovered.list_jobs()], [job_id])

    def test_bounded_backoff_survives_reopen_and_stops_at_retry_limit(self):
        now = [100.0]
        calls = []
        def scan(library_id, report, *, source="manual"):
            if library_id == 'other':
                return
            calls.append(now[0])
            report({'attempt': len(calls)})
            return {'status': 'offline'}

        options = dict(max_retries=3, backoff_seconds=2, max_backoff_seconds=3)
        with patch('cueback.scan_jobs.time', SimpleNamespace(time=lambda: now[0])):
            jobs = self.queue(scan, **options)
            job_id = jobs.enqueue('library-a')['id']
            jobs.start()
            for retry, delay in enumerate((2, 3, 3), start=1):
                pending = wait_for(lambda: jobs.get(job_id),
                                   lambda row: row['status'] == 'pending' and row['retries'] == retry)
                self.assertEqual(pending['available_at'], now[0] + delay)
                self.assertEqual(pending['error'], '片库离线')
                self.assertEqual(pending['attempts'], retry)
                if retry == 1:
                    self.assertTrue(jobs.stop(2))
                    jobs = self.queue(scan, **options)
                    jobs.start()
                    self.assertEqual(jobs.get(job_id), pending)
                    other = jobs.enqueue('other')['id']
                    wait_for(lambda: jobs.get(other), lambda row: row['status'] == 'succeeded')
                    self.assertEqual(jobs.get(job_id)['attempts'], 1)
                now[0] += delay
                self.assertEqual(jobs.enqueue('library-a')['id'], job_id)
            failed = wait_for(lambda: jobs.get(job_id), lambda row: row['status'] == 'failed')
            self.assertEqual((failed['attempts'], failed['retries'], failed['progress']), (4, 3, {'attempt': 4}))
            self.assertEqual(calls, [100, 102, 105, 108])
            self.assertTrue(jobs.stop(2))
            new = jobs.enqueue('library-a')
            self.assertNotEqual(new['id'], job_id)
            self.assertEqual(new['retries'], 0)

    def test_manual_retry_after_reconnect_preserves_history_and_job_identity(self):
        actual_calls = []
        def scan(library, report, *, source="manual"):
            actual_calls.append(library)
            if len(actual_calls) == 1:
                report({'files_done': 1})
                raise OSError('drive disconnected')

        jobs = self.queue(scan, backoff_seconds=60)
        job_id = jobs.enqueue('library', source='scheduled')['id']
        jobs.start()
        waiting = wait_for(lambda: jobs.get(job_id), lambda row: row['retries'] == 1)
        automatic = jobs.enqueue('library', source='scheduled')
        self.assertEqual(automatic['available_at'], waiting['available_at'])
        manual = jobs.enqueue('library')
        self.assertLess(manual['available_at'], waiting['available_at'])
        for key in ('id', 'source', 'retries', 'attempts', 'error', 'progress'):
            self.assertEqual(manual[key], waiting[key])
        done = wait_for(lambda: jobs.get(job_id), lambda row: row['status'] == 'succeeded')
        self.assertEqual((done['attempts'], done['retries'], done['error']), (2, 1, 'drive disconnected'))
        self.assertEqual(actual_calls, ['library', 'library'])

    def test_duplicate_submissions_readers_and_graceful_interruption(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def scan(library_id, report, *, source="manual"):
            calls.append(library_id)
            report({'windows_done': 1})
            if len(calls) == 1:
                entered.set()
                if not release.wait(4):
                    raise TimeoutError('worker not released')
            report({'windows_done': 2})

        jobs = self.queue(scan, history_limit=1)
        first_id = jobs.enqueue('first')['id']
        jobs.start()
        try:
            self.assertTrue(entered.wait(3))
            reader = self.queue(scan)
            with self.assertRaises(sqlite3.OperationalError):
                reader.start()
            with ThreadPoolExecutor(4) as pool:
                duplicates = [pool.submit(reader.enqueue, 'first') for _ in range(8)]
                self.assertTrue(all(request.result(2)['id'] == first_id for request in duplicates))
            second_id = jobs.enqueue('second')['id']
            self.assertEqual(reader.list_jobs(library_id='first')[0]['progress'], {'windows_done': 1})
            self.assertEqual(reader.get(second_id)['status'], 'pending')
            self.assertFalse(jobs.stop(0))
        finally:
            release.set()
        self.assertTrue(jobs.stop(3))
        row = jobs.get(first_id)
        self.assertEqual((row['status'], row['progress'], row['retries'], row['error']),
                         ('pending', {'windows_done': 2}, 0, None))
        jobs.start()
        wait_for(lambda: jobs.list_jobs(), lambda rows: len(rows) == 1 and rows[0]['status'] == 'succeeded')
        self.assertCountEqual(calls, ['first', 'first', 'second'])
        self.assertEqual(len(jobs.list_jobs(limit=0)), 0)

    def test_overdue_tick_does_not_rescan_a_just_finished_library(self):
        now = [100.0]
        scanning, finish, second_tick = threading.Event(), threading.Event(), threading.Event()
        visits, sweeps = [], []
        def libraries():
            sweeps.append(now[0])
            if len(sweeps) == 2:
                second_tick.set()
            return ['long scan', 'long scan']

        def scan(library, report, *, source="manual"):
            visits.append(library)
            if library == 'long scan':
                scanning.set()
                if not finish.wait(3):
                    raise TimeoutError('scan not released')

        with patch('cueback.scan_jobs.time', SimpleNamespace(time=lambda: now[0])):
            jobs = self.queue(scan, list_libraries=libraries, interval_seconds=10)
            jobs.start()
            try:
                self.assertTrue(scanning.wait(2))
                now[0] = 145.0
                finish.set()
                self.assertTrue(second_tick.wait(2))
                # This manual job is an execution barrier behind the overdue sweep.
                other_id = jobs.enqueue('other')['id']
                wait_for(lambda: jobs.get(other_id), lambda row: row['status'] == 'succeeded')
                self.assertEqual(visits, ['long scan', 'other'])
                self.assertEqual(len(jobs.list_jobs(library_id='long scan')), 1)
            finally:
                finish.set()
                jobs.stop(3)
            now[0] = 154.0
            restarted = self.queue(scan, list_libraries=libraries, interval_seconds=10)
            restarted.start()
            try:
                other_id = restarted.enqueue('other')['id']
                wait_for(lambda: restarted.get(other_id), lambda row: row['status'] == 'succeeded')
                self.assertEqual(sweeps, [100.0, 145.0])
            finally:
                restarted.stop(3)


class CheckpointTests(LocalStateTest):
    def test_every_identity_component_window_bounds_and_packed_bytes_survive_reopen(self):
        store = WindowCheckpoints(self.db_path)
        film = store.open(**IDENTITY)
        self.assertTrue(film.put(0, 16000, VECTOR))
        reopened = WindowCheckpoints(self.db_path)
        self.assertEqual(reopened.open(**IDENTITY).get(0, 16000, dimensions=2), VECTOR)
        self.assertIsNone(film.get(0, 16000, dimensions=3))
        self.assertIsNone(film.get(0, 15999))
        self.assertIsNone(film.get(1, 16000))
        for field in IDENTITY:
            with self.subTest(field=field):
                other = reopened.open(**(IDENTITY | {field: IDENTITY[field] + '-other'}))
                self.assertIsNone(other.get(0, 16000))
                self.assertEqual(other.discard(), 0)
                with self.assertRaises(ValueError):
                    reopened.open(**(IDENTITY | {field: ''}))
        self.assertEqual(film.discard(), 1)
        self.assertIsNone(reopened.open(**IDENTITY).get(0, 16000))

    def test_invalid_or_corrupt_vector_is_a_cache_miss(self):
        film = WindowCheckpoints(self.db_path).open(**IDENTITY)
        for data in (b'', b'x', struct.pack('<f', 0), struct.pack('<f', float('nan')),
                     struct.pack('<f', float('inf')), struct.pack('<f', 2)):
            with self.subTest(data=data), self.assertRaises(ValueError):
                film.put(0, 16, data)
        with self.assertRaises(ValueError):
            film.put(16, 16, VECTOR)
        self.assertTrue(film.put(0, 16, VECTOR))
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE checkpoint_windows SET embedding=?', (struct.pack('<2f', 0, 1),))
        self.assertIsNone(film.get(0, 16))
        self.assertTrue(film.put(0, 16, VECTOR))
        self.assertEqual(film.get(0, 16), VECTOR)

    def test_capacity_limits_preserve_current_film_prefix_and_evict_other_scopes(self):
        for max_windows, max_bytes in ((2, 1024), (20, 16)):
            with self.subTest(max_windows=max_windows, max_bytes=max_bytes):
                store = WindowCheckpoints(self.db_path, max_windows=max_windows, max_bytes=max_bytes)
                first = store.open(**IDENTITY)
                self.assertTrue(first.put(0, 16, VECTOR))
                self.assertTrue(first.put(8, 24, VECTOR))
                self.assertTrue(first.put(0, 16, VECTOR))  # replace at budget without double counting
                self.assertFalse(first.put(16, 32, VECTOR))
                self.assertEqual(first.get(0, 16), VECTOR)
                second = store.open(**(IDENTITY | {'media_revision': 'new revision'}))
                self.assertTrue(second.put(0, 16, VECTOR))
                with closing(sqlite3.connect(self.db_path)) as db:
                    self.assertEqual(db.execute('SELECT windows,payload_bytes FROM checkpoint_usage').fetchone(), (2, 16))
                self.assertEqual(second.discard(), 1)
                self.assertEqual(first.discard(), 1)

    def test_expiry_discards_in_batches_and_locked_cache_can_be_bypassed(self):
        now = [100.0]
        with patch('cueback.index_checkpoint.time', SimpleNamespace(time=lambda: now[0])):
            store = WindowCheckpoints(self.db_path, max_age_seconds=5)
            film = store.open(**IDENTITY)
            for start in range(70):
                self.assertTrue(film.put(start, start + 16, VECTOR))
            with closing(sqlite3.connect(self.db_path)) as blocker:
                blocker.execute('BEGIN IMMEDIATE')
                self.assertEqual(film.get(0, 16), VECTOR)
                before = time.monotonic()
                self.assertFalse(film.put(71, 87, VECTOR))
                self.assertLess(time.monotonic() - before, 1.5)
                blocker.rollback()
            now[0] += 6
            self.assertIsNone(film.get(0, 16))
            self.assertEqual(store.cleanup(), 64)
            self.assertEqual(store.cleanup(), 6)
            self.assertEqual(film.discard(), 0)
            self.assertTrue(film.put(0, 16, VECTOR))
            self.assertEqual(film.get(0, 16), VECTOR)


class RecordingEncoder:
    fingerprint = 'checkpoint-test-v1'

    def __init__(self):
        self.windows = []

    def encode_clip(self, path, start_ms, end_ms):
        self.windows.append((path.name, start_ms, end_ms))
        return (3, 4)

    def encode_query(self, text):
        return (3, 4)


class CatalogJobTests(LocalStateTest):
    def setUp(self):
        super().setUp()
        self.root = self.base / 'local movies'
        self.root.mkdir()
        self.catalog = Catalog(self.db_path.parent)
        self.library = self.catalog.add_library(str(self.root))['id']
        self.encoder = RecordingEncoder()
        self.store = WindowCheckpoints(self.db_path)

    def scan(self, library, report, *, source="manual"):
        return self.catalog.scan(library, self.encoder, checkpoints=self.store, progress=report)

    def published(self, movie):
        with closing(sqlite3.connect(self.db_path.parent / 'catalog.sqlite3')) as db:
            return db.execute('''SELECT count(*) FROM vectors v JOIN clips c ON c.id=v.clip_id
                                 JOIN assets a ON a.id=c.asset_id WHERE a.relpath=?''', (movie,)).fetchone()[0]

    def cached(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute('SELECT windows FROM checkpoint_usage').fetchone()[0]

    @patch('cueback.catalog._duration_ms', return_value=16_000)
    def test_interval_scan_discovers_new_local_film_and_skips_unchanged_windows(self, probe):
        (self.root / 'old.mp4').write_bytes(b'first movie')
        jobs = self.queue(self.scan, list_libraries=lambda: [self.library], interval_seconds=0.15)
        jobs.start()
        try:
            wait_for(lambda: jobs.list_jobs(), lambda rows: rows and rows[0]['status'] == 'succeeded')
            self.assertEqual(self.encoder.windows, [('old.mp4', 0, 16000)])
            (self.root / 'new.mp4').write_bytes(b'second movie')
            wait_for(lambda: self.published('new.mp4'))
            titles = {row['title'] for row in self.catalog.search('', [self.library], 10)}
            self.assertEqual(titles, {'old', 'new'})
            self.assertCountEqual(self.encoder.windows, [('old.mp4', 0, 16000), ('new.mp4', 0, 16000)])
            self.assertCountEqual([call.args[0].name for call in probe.call_args_list], ['old.mp4', 'new.mp4'])
            self.assertTrue(all(job['source'] == 'scheduled' for job in jobs.list_jobs()))
        finally:
            self.assertTrue(jobs.stop(3))

    @patch('cueback.catalog._duration_ms', return_value=32_000)
    def test_hard_exit_during_long_film_leaves_only_old_published_vectors_searchable(self, _probe):
        (self.root / 'old.mp4').write_bytes(b'published movie')
        self.scan(self.library, lambda counters: None)
        (self.root / 'long.mp4').write_bytes(b'film with three windows')
        jobs = self.queue(self.scan)
        job_id = jobs.enqueue(self.library)['id']
        program = textwrap.dedent('''
            import os, sys, threading
            from pathlib import Path
            from unittest.mock import patch
            from cueback.catalog import Catalog
            from cueback.index_checkpoint import WindowCheckpoints
            from cueback.scan_jobs import ScanJobs
            class Encoder:
                fingerprint = 'checkpoint-test-v1'
                def encode_clip(self, path, start_ms, end_ms):
                    return (3, 4)
            path = Path(sys.argv[1])
            catalog, store = Catalog(path.parent), WindowCheckpoints(path)
            def scan(library, report, *, source="manual"):
                def stop_after_two(counters):
                    report(counters)
                    if counters.get('windows_done') == 2:
                        os._exit(31)
                return catalog.scan(library, Encoder(), checkpoints=store, progress=stop_after_two)
            with patch('cueback.catalog._duration_ms', return_value=32000):
                ScanJobs(path, scan).start()
                threading.Event().wait(5)
        ''')
        child = subprocess.run([sys.executable, '-B', '-c', program, str(self.db_path)],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=8)
        self.assertEqual(child.returncode, 31, child.stderr.decode())
        self.assertEqual((self.cached(), self.published('long.mp4'), self.published('old.mp4')), (2, 0, 3))
        self.assertEqual(jobs.get(job_id)['progress']['windows_done'], 2)

        at_boundary, release = threading.Event(), threading.Event()
        reopened = Catalog(self.db_path.parent)
        restarted_store = WindowCheckpoints(self.db_path)
        def resume(library_id, report, *, source="manual"):
            def pause(counters):
                report(counters)
                if counters.get('windows_done') == 2:
                    at_boundary.set()
                    if not release.wait(5):
                        raise TimeoutError('reader did not finish')
            return reopened.scan(library_id, self.encoder, checkpoints=restarted_store, progress=pause)

        jobs = self.queue(resume)
        self.encoder.windows.clear()
        jobs.start()
        with ThreadPoolExecutor(1) as readers:
            try:
                self.assertTrue(at_boundary.wait(3))
                self.assertEqual(self.encoder.windows, [])
                self.assertEqual(jobs.get(job_id)['status'], 'running')
                # Query the same library and model while its TEMP transaction has two windows.
                future = readers.submit(self.catalog.search, 'unmatched words', [self.library], 10, self.encoder)
                self.assertEqual({row['title'] for row in future.result(2)}, {'old'})
                self.assertEqual(self.published('long.mp4'), 0)
            finally:
                release.set()
        final = wait_for(lambda: jobs.get(job_id), lambda row: row['status'] == 'succeeded')
        self.assertEqual((final['attempts'], final['retries']), (2, 0))
        self.assertEqual(self.encoder.windows, [('long.mp4', 16000, 32000)])
        self.assertEqual((self.cached(), self.published('long.mp4')), (0, 3))
        hits = self.catalog.search('unmatched words', [self.library], 10, self.encoder)
        self.assertEqual({row['title'] for row in hits}, {'long', 'old'})
