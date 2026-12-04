"""Durable scan requests for one service worker and concurrent status readers."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import closing
from itertools import islice
from pathlib import Path


_LOG = logging.getLogger(__name__)
_ACTIVE = "status IN ('pending','running')"
_TERMINAL = "status IN ('succeeded','failed')"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS scan_jobs (
    id TEXT PRIMARY KEY, library_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('manual','scheduled')),
    status TEXT NOT NULL CHECK (status IN ('pending','running','succeeded','failed')),
    progress TEXT NOT NULL DEFAULT '{{}}', error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, available_at REAL NOT NULL,
    started_at REAL, finished_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS scan_active_library ON scan_jobs(library_id) WHERE {_ACTIVE};
CREATE INDEX IF NOT EXISTS scan_due ON scan_jobs(available_at) WHERE status='pending';
CREATE INDEX IF NOT EXISTS scan_library_history ON scan_jobs(library_id, created_at DESC);
CREATE INDEX IF NOT EXISTS scan_terminal_history ON scan_jobs(finished_at DESC) WHERE {_TERMINAL};
CREATE TABLE IF NOT EXISTS scan_schedule (
    id INTEGER PRIMARY KEY CHECK (id=1), last_sweep REAL NOT NULL
);
"""


class ScanInterrupted(Exception):
    """A progress callback reached a safe boundary during service shutdown."""


def _database_path(path):
    if str(path) == ':memory:':
        raise ValueError('扫描状态需要本地持久数据库')
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect(path, *, timeout=1.0):
    db = sqlite3.connect(path, timeout=timeout)
    db.row_factory = sqlite3.Row
    return db


def _seconds(value, name, *, positive=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or value < 0 or (positive and value == 0)):
        raise ValueError(f'{name} 无效')
    return float(value)


def _job(row):
    if row is None:
        return None
    job = dict(row)
    job['progress'] = json.loads(job['progress'])
    return job


def _library_id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('片库 ID 无效')
    return value


class ScanJobs:
    """Call scan_library(library_id, report_progress, source=...) on one background thread.

    An existing pending/running request, including a delayed retry, absorbs another
    request for the same library. Constructing a reader never recovers live work.
    Only start() acquires worker ownership and recovers interrupted requests.
    """

    def __init__(self, db_path, scan_library, *, list_libraries=None, interval_seconds=0,
                 max_retries=3, backoff_seconds=5, max_backoff_seconds=300, history_limit=500):
        self.interval_seconds = _seconds(interval_seconds, 'interval_seconds')
        self.backoff_seconds = _seconds(backoff_seconds, 'backoff_seconds', positive=True)
        self.max_backoff_seconds = _seconds(max_backoff_seconds, 'max_backoff_seconds', positive=True)
        if not callable(scan_library) or (self.interval_seconds and not callable(list_libraries)):
            raise ValueError('需要扫描回调，启用定时扫描时还需提供片库列表回调')
        if self.max_backoff_seconds < self.backoff_seconds:
            raise ValueError('max_backoff_seconds 小于 backoff_seconds')
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError('max_retries 无效')
        if type(history_limit) is not int or history_limit < 1:
            raise ValueError('history_limit 无效')
        self._path = _database_path(db_path)
        self._scan = scan_library
        self._libraries = list_libraries
        self.max_retries = max_retries
        self.history_limit = history_limit
        self._lifecycle = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        with closing(_connect(self._path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)

    @staticmethod
    def _busy(exc):
        return getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_BUSY or str(exc) == 'database is locked'

    def _acquire_owner(self):
        # The OS releases this separate database's write lock when the process exits.
        owner = sqlite3.connect(str(self._path) + '.worker', timeout=0, check_same_thread=False)
        try:
            owner.execute('BEGIN IMMEDIATE')
            self._recover()
            return owner
        except BaseException:
            owner.close()
            raise

    def _wait_for_owner(self):
        while not self._stop.wait(1.0):
            try:
                owner = self._acquire_owner()
            except sqlite3.OperationalError as exc:
                if not self._busy(exc):
                    _LOG.exception('无法取得后台扫描任务')
                    return
            else:
                self._work(owner)
                return

    def start(self, *, wait_for_owner=False):
        with self._lifecycle:
            if self._thread is not None and self._thread.is_alive():
                if self._stop.is_set():
                    raise RuntimeError('扫描线程正在退出')
                return
            self._stop.clear()
            owner = None
            try:
                owner = self._acquire_owner()
            except sqlite3.OperationalError as exc:
                if not (wait_for_owner and self._busy(exc)):
                    raise
            try:
                target, args = (self._wait_for_owner, ()) if owner is None else (self._work, (owner,))
                self._thread = threading.Thread(target=target, args=args, name='cueback-scan', daemon=True)
                self._thread.start()
            except BaseException:
                if owner is not None:
                    owner.close()
                raise

    def stop(self, timeout=None):
        """Stop admitting work and wait for the current callback. Return whether it exited."""
        if timeout is not None:
            timeout = _seconds(timeout, 'timeout')
        with self._lifecycle:
            thread = self._thread
            self._stop.set()
            self._wake.set()
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def _recover(self):
        now = time.time()
        with closing(_connect(self._path)) as db, db:
            db.execute("""UPDATE scan_jobs SET status='pending', updated_at=?, available_at=?
                          WHERE status='running'""", (now, now))

    @staticmethod
    def _insert(db, library_id, source, now):
        db.execute("""INSERT INTO scan_jobs(id, library_id, source, status, created_at, updated_at, available_at)
                      VALUES (?, ?, ?, 'pending', ?, ?, ?) ON CONFLICT DO NOTHING""",
                   (uuid.uuid4().hex, library_id, source, now, now, now))

    def enqueue(self, library_id, *, source='manual'):
        _library_id(library_id)
        if source not in ('manual', 'scheduled'):
            raise ValueError('任务来源无效')
        with closing(_connect(self._path)) as db, db:
            now = time.time()
            self._insert(db, library_id, source, now)
            if source == 'manual':
                # A person can retry now after reconnecting the drive. Keep the job's
                # failure history and retry budget even when advancing its due time.
                db.execute("UPDATE scan_jobs SET available_at=?, updated_at=? "
                           "WHERE library_id=? AND status='pending' AND available_at>?", (now, now, library_id, now))
            row = db.execute(f'SELECT * FROM scan_jobs WHERE library_id=? AND {_ACTIVE}',
                             (library_id,)).fetchone()
        self._wake.set()
        return _job(row)

    def get(self, job_id):
        with closing(_connect(self._path)) as db:
            return _job(db.execute('SELECT * FROM scan_jobs WHERE id=?', (job_id,)).fetchone())

    def list_jobs(self, *, library_id=None, limit=100):
        if type(limit) is not int or not 0 <= limit <= 1000:
            raise ValueError('任务查询条数须在 0 到 1000 之间')
        where = '' if library_id is None else 'WHERE library_id=?'
        params = () if library_id is None else (_library_id(library_id),)
        with closing(_connect(self._path)) as db:
            rows = db.execute(f'SELECT * FROM scan_jobs {where} ORDER BY created_at DESC, rowid DESC LIMIT ?',
                              (*params, limit))
            return [_job(row) for row in rows]

    def latest_for(self, library_ids):
        """Read the latest visible job per library with one connection."""
        results = {}
        with closing(_connect(self._path)) as db:
            db.execute('BEGIN')
            for library_id in library_ids:
                row = db.execute('SELECT * FROM scan_jobs WHERE library_id=? '
                                 'ORDER BY created_at DESC, rowid DESC LIMIT 1', (library_id,)).fetchone()
                if row is not None:
                    results[library_id] = _job(row)
        return results

    def _sweep(self, due, now):
        # Enumerate registered library IDs without holding a SQLite transaction.
        # A scan that just finished after this tick already covered that library.
        ids = iter(dict.fromkeys(_library_id(library) for library in self._libraries()))
        cutoff = max(due, now - self.interval_seconds)
        with closing(_connect(self._path)) as db:
            while batch := list(islice(ids, 32)):
                if self._stop.is_set():
                    return
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    for library_id in batch:
                        recent = db.execute('SELECT 1 FROM scan_jobs WHERE library_id=? AND finished_at>=? LIMIT 1',
                                            (library_id, cutoff)).fetchone()
                        if not recent:
                            self._insert(db, library_id, 'scheduled', now)
            # A crash before this mark simply replays idempotent insertions next start.
            with db:
                db.execute('INSERT OR REPLACE INTO scan_schedule VALUES (1,?)', (now,))

    def _claim(self):
        now = time.time()
        with closing(_connect(self._path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT id, library_id, attempts, retries, source FROM scan_jobs
                                WHERE status='pending' AND available_at<=?
                                ORDER BY available_at, rowid LIMIT 1""", (now,)).fetchone()
            if row is not None:
                db.execute("""UPDATE scan_jobs SET status='running', attempts=attempts+1,
                              started_at=?, updated_at=? WHERE id=?""", (now, now, row['id']))
            return row

    def _report(self, job_id, attempt, progress):
        if not isinstance(progress, Mapping):
            raise ValueError('扫描进度需要 JSON 对象')
        payload = json.dumps(dict(progress), ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        if len(payload.encode()) > 16 * 1024:
            raise ValueError('扫描进度超过 16 KiB')
        with closing(_connect(self._path)) as db, db:
            db.execute("""UPDATE scan_jobs SET progress=?, updated_at=?
                          WHERE id=? AND status='running' AND attempts=?""",
                       (payload, time.time(), job_id, attempt))
        if self._stop.is_set():
            raise ScanInterrupted()

    def _execute(self, row):
        job_id, library_id, attempts, retries, source = row
        status, error, delay = 'succeeded', None, 0.0
        try:
            if self._stop.is_set():
                raise ScanInterrupted()
            result = self._scan(library_id, lambda progress: self._report(job_id, attempts + 1, progress), source=source)
            if isinstance(result, Mapping) and result.get('status') in ('offline', 'error'):
                raise RuntimeError('片库离线' if result['status'] == 'offline' else '片库扫描失败')
        except ScanInterrupted:
            status = 'pending'
        except Exception as exc:
            error = (str(exc) or type(exc).__name__)[:2048]
            status = 'failed'
            if retries < self.max_retries:
                status = 'pending'
                # Saturate before exponentiation, including for very large retry counts.
                if retries >= math.log2(self.max_backoff_seconds) - math.log2(self.backoff_seconds):
                    delay = self.max_backoff_seconds
                else:
                    delay = math.ldexp(self.backoff_seconds, retries)
                retries += 1
        now = time.time()
        finished_at = None if status == 'pending' else now
        with closing(_connect(self._path)) as db, db:
            db.execute('''UPDATE scan_jobs SET status=?, error=coalesce(?,error), retries=?,
                          available_at=?, updated_at=?, finished_at=? WHERE id=?''',
                       (status, error, retries, now + delay, now, finished_at, job_id))
            if finished_at is not None:
                db.execute(f'''DELETE FROM scan_jobs WHERE id IN (SELECT id FROM scan_jobs WHERE {_TERMINAL}
                               ORDER BY finished_at DESC, rowid DESC LIMIT 64 OFFSET ?)''', (self.history_limit,))

    def _work(self, owner):
        try:
            sweep_due = None
            recover = False
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    if recover:
                        self._recover()
                        recover = False
                    now = time.time()
                    if self.interval_seconds:
                        if sweep_due is None:
                            with closing(_connect(self._path)) as db:
                                row = db.execute('SELECT last_sweep FROM scan_schedule WHERE id=1').fetchone()
                            sweep_due = row[0] + self.interval_seconds if row else now
                        if sweep_due <= now:
                            try:
                                self._sweep(sweep_due, now)
                            except Exception:
                                _LOG.exception('无法安排定时片库扫描')
                            sweep_due = now + self.interval_seconds
                    row = self._claim()
                    if row is not None:
                        self._execute(row)
                        continue
                    with closing(_connect(self._path)) as db:
                        available = db.execute("SELECT min(available_at) FROM scan_jobs WHERE status='pending'").fetchone()[0]
                    # The periodic upper bound also notices requests committed by a peer.
                    now = time.time()
                    deadlines = (now + 30.0, available, sweep_due)
                    next_wake = min(deadline for deadline in deadlines if deadline is not None)
                    timeout = max(0.0, next_wake - now)
                except sqlite3.Error:
                    _LOG.exception('暂时无法更新扫描队列')
                    recover = True
                    timeout = 1.0
                if not self._stop.is_set():
                    self._wake.wait(timeout)
        finally:
            owner.close()
