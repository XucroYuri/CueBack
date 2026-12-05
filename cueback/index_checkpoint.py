"""Private, restartable window staging. Only Catalog publishes searchable vectors."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
import time
from contextlib import closing
from dataclasses import dataclass

from .scan_jobs import _connect, _database_path, _seconds


_BATCH = 64
_MAX_VECTOR_BYTES = 1024 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoint_windows (
    scope BLOB NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    embedding BLOB NOT NULL, checksum BLOB NOT NULL, saved_at REAL NOT NULL,
    PRIMARY KEY (scope, start_ms, end_ms)
);
CREATE INDEX IF NOT EXISTS checkpoint_age ON checkpoint_windows(saved_at);
CREATE TABLE IF NOT EXISTS checkpoint_usage (
    id INTEGER PRIMARY KEY CHECK (id=1), windows INTEGER NOT NULL, payload_bytes INTEGER NOT NULL
);
INSERT OR IGNORE INTO checkpoint_usage VALUES (1,0,0);
CREATE TRIGGER IF NOT EXISTS checkpoint_insert AFTER INSERT ON checkpoint_windows BEGIN
    UPDATE checkpoint_usage SET windows=windows+1, payload_bytes=payload_bytes+length(NEW.embedding);
END;
CREATE TRIGGER IF NOT EXISTS checkpoint_replace AFTER UPDATE OF embedding ON checkpoint_windows BEGIN
    UPDATE checkpoint_usage SET payload_bytes=payload_bytes-length(OLD.embedding)+length(NEW.embedding);
END;
CREATE TRIGGER IF NOT EXISTS checkpoint_delete AFTER DELETE ON checkpoint_windows BEGIN
    UPDATE checkpoint_usage SET windows=windows-1, payload_bytes=payload_bytes-length(OLD.embedding);
END;
"""


def _window(start, end):
    if type(start) is not int or type(end) is not int or not 0 <= start < end < 2**63:
        raise ValueError('检查点窗口需要有效的毫秒区间')
    return struct.pack('<qq', start, end)


def _checksum(scope, coordinates, data):
    digest = hashlib.sha256(scope + coordinates)
    digest.update(data)
    return digest.digest()


class WindowCheckpoints:
    """A bounded local WAL cache of packed, little-endian, unit-length float32 vectors."""

    def __init__(self, db_path, *, max_bytes=256 * 1024 * 1024, max_windows=50_000,
                 max_age_seconds=7 * 24 * 3600):
        if type(max_bytes) is not int or max_bytes < 1 or type(max_windows) is not int or max_windows < 1:
            raise ValueError('检查点的容量与窗口数上限必须是正整数')
        self.max_age_seconds = _seconds(max_age_seconds, 'max_age_seconds', positive=True)
        self.max_bytes = max_bytes
        self.max_windows = max_windows
        self._path = _database_path(db_path)
        with closing(_connect(self._path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)
        self.cleanup()

    def open(self, *, library_id, root_key, asset_id, media_revision, file_signature, model_fingerprint) -> _FilmWindows:
        identity = (library_id, root_key, asset_id, media_revision, file_signature, model_fingerprint)
        if not all(isinstance(part, str) and part.strip() for part in identity):
            raise ValueError('片库、根目录身份、素材、修订、文件签名和模型指纹均为必填')
        # This format version describes normalized float32 data and exact window coordinates.
        encoded = json.dumps(('cueback-window-f32-v1', *identity), separators=(',', ':')).encode('ascii')
        return _FilmWindows(self, hashlib.sha256(encoded).digest())

    def _connect(self):
        # Each lookup/write closes before returning. No handle holds a lock over inference.
        return _connect(self._path, timeout=0.15)

    def _prune(self, db, now, *, extra_windows=0, extra_bytes=0, keep_scope=None, keep_row=None):
        windows, size = db.execute('SELECT windows, payload_bytes FROM checkpoint_usage WHERE id=1').fetchone()
        windows += extra_windows
        size += extra_bytes
        oldest = db.execute('''SELECT rowid, scope, saved_at, length(embedding) FROM checkpoint_windows
                               ORDER BY saved_at, rowid LIMIT ?''', (_BATCH,))
        remove = []
        for rowid, scope, saved, length in oldest:
            expired = saved < now - self.max_age_seconds
            if not expired and windows <= self.max_windows and size <= self.max_bytes:
                break
            # Preserve this film's first completed windows even if it exceeds the whole budget.
            if rowid == keep_row or (not expired and scope == keep_scope):
                continue
            remove.append((rowid,))
            windows -= 1
            size -= length
        db.executemany('DELETE FROM checkpoint_windows WHERE rowid=?', remove)
        return len(remove), windows <= self.max_windows and size <= self.max_bytes

    def cleanup(self):
        """Reclaim up to 64 expired or excess windows in one short transaction."""
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                removed, _ = self._prune(db, time.time())
                return removed
        except sqlite3.Error:
            return 0


@dataclass(frozen=True)
class _FilmWindows:
    store: WindowCheckpoints
    scope: bytes

    def get(self, start_ms, end_ms, *, dimensions=None):
        coordinates = _window(start_ms, end_ms)
        max_length = min(_MAX_VECTOR_BYTES, self.store.max_bytes)
        try:
            with closing(self.store._connect()) as db:
                row = db.execute('''SELECT embedding, checksum FROM checkpoint_windows
                                    WHERE scope=? AND start_ms=? AND end_ms=? AND saved_at>=?
                                      AND length(embedding) BETWEEN 4 AND ?''',
                                 (self.scope, start_ms, end_ms, time.time() - self.store.max_age_seconds,
                                  max_length)).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        data, checksum = row
        if not isinstance(data, bytes) or len(data) % 4 or (dimensions is not None and len(data) != dimensions * 4):
            return None
        if _checksum(self.scope, coordinates, data) != checksum:
            return None
        return data

    def put(self, start_ms, end_ms, data):
        """Commit one completed vector. A full or busy cache can decline admission."""
        coordinates = _window(start_ms, end_ms)
        if not isinstance(data, bytes) or not data or len(data) % 4:
            raise ValueError('检查点需要 little-endian float32 字节串')
        if len(data) > min(_MAX_VECTOR_BYTES, self.store.max_bytes):
            return False
        norm2 = math.fsum(value * value for (value,) in struct.iter_unpack('<f', data))
        if not math.isclose(norm2, 1.0, rel_tol=1e-5):
            raise ValueError('检查点需要归一化的有限向量')
        checksum = _checksum(self.scope, coordinates, data)
        now = time.time()
        try:
            with closing(self.store._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                prior = db.execute('''SELECT rowid, length(embedding) FROM checkpoint_windows
                                      WHERE scope=? AND start_ms=? AND end_ms=?''',
                                   (self.scope, start_ms, end_ms)).fetchone()
                previous_id, previous_size = prior if prior else (None, 0)
                _, fits = self.store._prune(db, now, extra_windows=int(prior is None),
                                            extra_bytes=len(data) - previous_size,
                                            keep_scope=self.scope, keep_row=previous_id)
                if not fits:
                    return False
                db.execute('''INSERT INTO checkpoint_windows(scope,start_ms,end_ms,embedding,checksum,saved_at)
                              VALUES (?,?,?,?,?,?) ON CONFLICT(scope,start_ms,end_ms) DO UPDATE SET
                              embedding=excluded.embedding, checksum=excluded.checksum, saved_at=excluded.saved_at''',
                           (self.scope, start_ms, end_ms, data, checksum, now))
                return True
        except sqlite3.Error:
            return False

    def discard(self):
        """After publication, delete this exact film/model identity, committing every 64 rows."""
        removed = 0
        try:
            while removed < self.store.max_windows:
                limit = min(_BATCH, self.store.max_windows - removed)
                with closing(self.store._connect()) as db, db:
                    count = db.execute('''DELETE FROM checkpoint_windows WHERE rowid IN (
                                          SELECT rowid FROM checkpoint_windows WHERE scope=? LIMIT ?)''',
                                       (self.scope, limit)).rowcount
                removed += count
                if count < limit:
                    break
        except sqlite3.Error:
            pass  # Remaining rows retain their TTL and count toward the same budget.
        return removed
