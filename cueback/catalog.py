"""Persistent local media catalog. Each operation owns its SQLite connection."""
from __future__ import annotations

import codecs
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import struct
import subprocess
import threading
import unicodedata
import uuid
import weakref
from contextlib import closing, contextmanager, nullcontext
from fractions import Fraction
from pathlib import Path

from .browse import cursor_position, next_cursor, validate_options
from .media import executable, file_signature, inspect_handle, inspect_path


_VIDEO = frozenset(".mp4 .m4v .mov .mkv .webm .avi .mpg .mpeg .mpe .m2v .ts .mts .m2ts .wmv .asf .flv .3gp .3g2 .ogv .vob .mxf".split())
_SUBTITLE = {".srt", ".vtt"}
# Self-contained video demuxers. A file submitted as a movie cannot open a playlist's other paths.
_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,mpegvideo,asf,flv,ogg,mxf"
_GENERATION_SCHEMA_VERSION = 3
_MANUAL_KIND = "manual"
_MANUAL_EVIDENCE = "手动选择"
_MANUAL_MAX_MS = 120_000
_CATALOG_CLIP_PROTOCOL = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries (
    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new', scan_token TEXT, root_key TEXT
);
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY, library_id TEXT NOT NULL REFERENCES libraries ON DELETE CASCADE,
    relpath TEXT NOT NULL, title TEXT NOT NULL, revision TEXT NOT NULL,
    file_sig TEXT NOT NULL, subtitle_sig TEXT NOT NULL, duration_ms INTEGER NOT NULL,
    UNIQUE(library_id, relpath)
);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets ON DELETE CASCADE,
    kind TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS clip_time ON clips(asset_id, kind, start_ms, end_ms);
CREATE TABLE IF NOT EXISTS models (fingerprint TEXT PRIMARY KEY, dimensions INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS vectors (
    clip_id TEXT NOT NULL REFERENCES clips ON DELETE CASCADE,
    fingerprint TEXT NOT NULL REFERENCES models, embedding BLOB NOT NULL,
    PRIMARY KEY(clip_id, fingerprint)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS library_generations (
    library_id TEXT PRIMARY KEY,
    generation INTEGER NOT NULL DEFAULT 0 CHECK(generation >= 0)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS library_index_revisions (
    library_id TEXT PRIMARY KEY,
    revision TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS vector_generations (
    library_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0 CHECK(generation >= 0),
    missing_vectors INTEGER NOT NULL DEFAULT 0 CHECK(missing_vectors >= 0),
    PRIMARY KEY(library_id, fingerprint)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS vector_generation_model
    ON vector_generations(fingerprint, library_id);
CREATE TABLE IF NOT EXISTS clip_delete_guard (
    clip_id TEXT PRIMARY KEY,
    library_id TEXT NOT NULL,
    kind TEXT NOT NULL
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS index_revision_insert AFTER INSERT ON library_generations
BEGIN
    INSERT INTO library_index_revisions(library_id, revision)
    VALUES(NEW.library_id, hex(randomblob(16)))
    ON CONFLICT(library_id) DO UPDATE SET revision=excluded.revision;
END;

CREATE TRIGGER IF NOT EXISTS index_revision_update AFTER UPDATE OF generation ON library_generations
BEGIN
    INSERT INTO library_index_revisions(library_id, revision)
    VALUES(NEW.library_id, hex(randomblob(16)))
    ON CONFLICT(library_id) DO UPDATE SET revision=excluded.revision;
END;

CREATE TRIGGER IF NOT EXISTS library_generation_insert AFTER INSERT ON libraries
BEGIN
    INSERT INTO library_generations(library_id, generation) VALUES(NEW.id, 1)
    ON CONFLICT(library_id) DO UPDATE SET generation=library_generations.generation + 1;
    UPDATE vector_generations SET generation=generation + 1, missing_vectors=0
    WHERE library_id=NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS library_generation_update
AFTER UPDATE OF path, status, root_key ON libraries
WHEN OLD.path IS NOT NEW.path OR OLD.root_key IS NOT NEW.root_key
  OR ((OLD.status = 'offline') IS NOT (NEW.status = 'offline'))
BEGIN
    UPDATE library_generations SET generation=generation + 1 WHERE library_id=NEW.id;
    UPDATE vector_generations SET generation=generation + 1 WHERE library_id=NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS library_generation_delete AFTER DELETE ON libraries
BEGIN
    UPDATE library_generations SET generation=generation + 1 WHERE library_id=OLD.id;
    UPDATE vector_generations SET generation=generation + 1, missing_vectors=0
    WHERE library_id=OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS library_identity_guard
BEFORE UPDATE OF id ON libraries
WHEN OLD.id IS NOT NEW.id
BEGIN
    SELECT RAISE(ABORT, '不支持直接更新片库 ID');
END;

CREATE TRIGGER IF NOT EXISTS asset_generation_insert AFTER INSERT ON assets
BEGIN
    UPDATE library_generations SET generation=generation + 1 WHERE library_id=NEW.library_id;
    UPDATE vector_generations SET generation=generation + 1 WHERE library_id=NEW.library_id;
END;

CREATE TRIGGER IF NOT EXISTS asset_insert_guard
BEFORE INSERT ON assets
WHEN EXISTS (
    SELECT 1 FROM assets
    WHERE id=NEW.id
       OR (library_id=NEW.library_id AND relpath=NEW.relpath)
)
BEGIN
    SELECT RAISE(ABORT, '不支持用 INSERT OR REPLACE 覆盖素材');
END;

CREATE TRIGGER IF NOT EXISTS asset_identity_guard
BEFORE UPDATE OF id, library_id ON assets
WHEN OLD.id IS NOT NEW.id OR OLD.library_id IS NOT NEW.library_id
BEGIN
    SELECT RAISE(ABORT, '不支持直接更新素材 ID 或所属片库');
END;

CREATE TRIGGER IF NOT EXISTS asset_generation_update AFTER UPDATE ON assets
WHEN OLD.id IS NOT NEW.id OR OLD.library_id IS NOT NEW.library_id
  OR OLD.relpath IS NOT NEW.relpath OR OLD.title IS NOT NEW.title
  OR OLD.revision IS NOT NEW.revision OR OLD.file_sig IS NOT NEW.file_sig
  OR OLD.subtitle_sig IS NOT NEW.subtitle_sig OR OLD.duration_ms IS NOT NEW.duration_ms
BEGIN
    UPDATE library_generations SET generation=generation + 1 WHERE library_id=NEW.library_id;
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=OLD.library_id AND OLD.library_id IS NOT NEW.library_id;
    UPDATE vector_generations SET generation=generation + 1 WHERE library_id=NEW.library_id;
    UPDATE vector_generations SET generation=generation + 1
    WHERE library_id=OLD.library_id AND OLD.library_id IS NOT NEW.library_id;
END;

-- Delete clips while their library is still visible to the clip and vector triggers.
CREATE TRIGGER IF NOT EXISTS asset_delete_clips BEFORE DELETE ON assets
BEGIN
    DELETE FROM clips WHERE asset_id=OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS asset_generation_delete AFTER DELETE ON assets
BEGIN
    UPDATE library_generations SET generation=generation + 1 WHERE library_id=OLD.library_id;
    UPDATE vector_generations SET generation=generation + 1 WHERE library_id=OLD.library_id;
END;

CREATE TRIGGER IF NOT EXISTS clip_generation_insert AFTER INSERT ON clips
BEGIN
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=(SELECT library_id FROM assets WHERE id=NEW.asset_id);
    UPDATE vector_generations SET generation=generation + 1,
        missing_vectors=missing_vectors + (CASE WHEN NEW.kind='window' THEN 1 ELSE 0 END)
    WHERE library_id=(SELECT library_id FROM assets WHERE id=NEW.asset_id);
END;

CREATE TRIGGER IF NOT EXISTS clip_insert_guard
BEFORE INSERT ON clips
WHEN EXISTS (SELECT 1 FROM clips WHERE id=NEW.id)
BEGIN
    SELECT RAISE(ABORT, '不支持用 INSERT OR REPLACE 覆盖片段');
END;

CREATE TRIGGER IF NOT EXISTS clip_update_guard
BEFORE UPDATE ON clips
BEGIN
    SELECT RAISE(ABORT, '不支持直接更新片段；请删除后重新插入');
END;

CREATE TRIGGER IF NOT EXISTS clip_generation_delete_begin BEFORE DELETE ON clips
BEGIN
    INSERT OR REPLACE INTO clip_delete_guard(clip_id, library_id, kind)
    SELECT OLD.id, library_id, OLD.kind FROM assets WHERE id=OLD.asset_id;
END;

CREATE TRIGGER IF NOT EXISTS clip_generation_delete AFTER DELETE ON clips
BEGIN
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=(SELECT library_id FROM assets WHERE id=OLD.asset_id);
    UPDATE vector_generations SET generation=generation + 1,
        missing_vectors=missing_vectors - (
            CASE WHEN OLD.kind='window'
                 AND NOT EXISTS (
                     SELECT 1 FROM vectors v
                     WHERE v.clip_id=OLD.id
                       AND v.fingerprint=vector_generations.fingerprint
                 )
                 THEN 1 ELSE 0 END)
    WHERE library_id=(SELECT library_id FROM assets WHERE id=OLD.asset_id);
    DELETE FROM clip_delete_guard WHERE clip_id=OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS vector_insert_guard
BEFORE INSERT ON vectors
WHEN EXISTS (SELECT 1 FROM vectors
             WHERE clip_id=NEW.clip_id AND fingerprint=NEW.fingerprint)
BEGIN
    SELECT RAISE(ABORT, '不支持用 INSERT OR REPLACE 覆盖向量');
END;

CREATE TRIGGER IF NOT EXISTS vector_generation_insert AFTER INSERT ON vectors
BEGIN
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=(SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
                      WHERE c.id=NEW.clip_id);
    INSERT INTO vector_generations(library_id, fingerprint, generation, missing_vectors)
    SELECT a.library_id, NEW.fingerprint, 0,
           1 + (SELECT count(*) FROM clips c2 JOIN assets a2 ON a2.id=c2.asset_id
            WHERE a2.library_id=a.library_id AND c2.kind='window'
              AND NOT EXISTS (SELECT 1 FROM vectors v2
                              WHERE v2.clip_id=c2.id AND v2.fingerprint=NEW.fingerprint))
    FROM clips c JOIN assets a ON a.id=c.asset_id
    WHERE c.id=NEW.clip_id AND c.kind='window'
      AND NOT EXISTS (SELECT 1 FROM vector_generations g
                      WHERE g.library_id=a.library_id
                        AND g.fingerprint=NEW.fingerprint);
    UPDATE vector_generations SET generation=generation + 1,
        missing_vectors=missing_vectors - (
            CASE WHEN EXISTS (SELECT 1 FROM clips c
                              WHERE c.id=NEW.clip_id AND c.kind='window')
                 THEN 1 ELSE 0 END)
    WHERE library_id=(SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
                      WHERE c.id=NEW.clip_id)
      AND fingerprint=NEW.fingerprint;
END;

CREATE TRIGGER IF NOT EXISTS vector_generation_delete AFTER DELETE ON vectors
BEGIN
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=(
        SELECT library_id FROM clip_delete_guard WHERE clip_id=OLD.clip_id
        UNION ALL
        SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
        WHERE c.id=OLD.clip_id
    );
    INSERT INTO vector_generations(library_id, fingerprint, generation, missing_vectors)
    SELECT loc.library_id, OLD.fingerprint, 0,
           (SELECT count(*) FROM clips c2 JOIN assets a2 ON a2.id=c2.asset_id
            WHERE a2.library_id=loc.library_id AND c2.kind='window'
              AND NOT EXISTS (SELECT 1 FROM vectors v2
                              WHERE v2.clip_id=c2.id AND v2.fingerprint=OLD.fingerprint))
           - (CASE WHEN EXISTS (SELECT 1 FROM clip_delete_guard
                                WHERE clip_id=OLD.clip_id) THEN 0 ELSE 1 END)
    FROM (
        SELECT library_id FROM clip_delete_guard WHERE clip_id=OLD.clip_id
        UNION ALL
        SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
        WHERE c.id=OLD.clip_id
    ) loc
    WHERE coalesce(
        (SELECT kind FROM clips WHERE id=OLD.clip_id),
        (SELECT kind FROM clip_delete_guard WHERE clip_id=OLD.clip_id)
    ) = 'window'
      AND NOT EXISTS (SELECT 1 FROM vector_generations g
                      WHERE g.library_id=loc.library_id
                        AND g.fingerprint=OLD.fingerprint);
    UPDATE vector_generations SET generation=generation + 1,
        missing_vectors=missing_vectors + (
            CASE WHEN coalesce(
                (SELECT kind FROM clips WHERE id=OLD.clip_id),
                (SELECT kind FROM clip_delete_guard WHERE clip_id=OLD.clip_id)
            ) = 'window' THEN 1 ELSE 0 END)
    WHERE library_id=(
        SELECT library_id FROM clip_delete_guard WHERE clip_id=OLD.clip_id
        UNION ALL
        SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
        WHERE c.id=OLD.clip_id
    )
      AND fingerprint=OLD.fingerprint;
END;

CREATE TRIGGER IF NOT EXISTS vector_identity_guard
BEFORE UPDATE OF clip_id, fingerprint ON vectors
WHEN OLD.clip_id IS NOT NEW.clip_id OR OLD.fingerprint IS NOT NEW.fingerprint
BEGIN
    SELECT RAISE(ABORT, '不支持直接更新向量 ID 或模型指纹');
END;

CREATE TRIGGER IF NOT EXISTS vector_generation_update AFTER UPDATE OF embedding ON vectors
WHEN OLD.embedding IS NOT NEW.embedding
BEGIN
    UPDATE library_generations SET generation=generation + 1
    WHERE library_id=(SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
                      WHERE c.id=NEW.clip_id);
    INSERT INTO vector_generations(library_id, fingerprint, generation, missing_vectors)
    SELECT a.library_id, NEW.fingerprint, 0,
           (SELECT count(*) FROM clips c2 JOIN assets a2 ON a2.id=c2.asset_id
            WHERE a2.library_id=a.library_id AND c2.kind='window'
              AND NOT EXISTS (SELECT 1 FROM vectors v2
                              WHERE v2.clip_id=c2.id AND v2.fingerprint=NEW.fingerprint))
    FROM clips c JOIN assets a ON a.id=c.asset_id
    WHERE c.id=NEW.clip_id AND c.kind='window'
      AND NOT EXISTS (SELECT 1 FROM vector_generations g
                      WHERE g.library_id=a.library_id
                        AND g.fingerprint=NEW.fingerprint);
    UPDATE vector_generations SET generation=generation + 1
    WHERE library_id=(SELECT a.library_id FROM clips c JOIN assets a ON a.id=c.asset_id
                      WHERE c.id=NEW.clip_id)
      AND fingerprint=NEW.fingerprint;
END;
"""
_GENERATION_TRIGGER_NAMES = (
    "index_revision_insert",
    "index_revision_update",
    "library_generation_insert",
    "library_generation_update",
    "library_generation_delete",
    "library_identity_guard",
    "asset_generation_insert",
    "asset_insert_guard",
    "asset_identity_guard",
    "asset_generation_update",
    "asset_delete_clips",
    "asset_generation_delete",
    "clip_generation_insert",
    "clip_insert_guard",
    "clip_update_guard",
    "clip_generation_delete_begin",
    "clip_generation_delete",
    "vector_insert_guard",
    "vector_generation_insert",
    "vector_generation_delete",
    "vector_identity_guard",
    "vector_generation_update",
)
_PROCESS_INCARNATION = uuid.uuid4().hex
_LIBRARY = """
SELECT l.id, l.name, l.path, l.status,
       (SELECT count(*) FROM assets a WHERE a.library_id = l.id) AS asset_count,
       (SELECT count(*) FROM assets a JOIN clips c ON a.id = c.asset_id
        WHERE a.library_id = l.id) AS clip_count
FROM libraries l
"""
_RESULT_FIELDS = """
SELECT c.id, a.library_id, a.id AS asset_id, a.revision, a.title,
       c.start_ms, c.end_ms, a.duration_ms, c.evidence, c.kind,
       l.path AS root, a.relpath, a.file_sig
"""
_RESULT = _RESULT_FIELDS + "FROM clips c JOIN assets a ON a.id = c.asset_id JOIN libraries l ON l.id = a.library_id "
_BROWSE = _RESULT_FIELDS + """
FROM assets a INDEXED BY asset_browse_order
CROSS JOIN libraries l ON l.id = a.library_id
CROSS JOIN clips c ON c.id = (
    SELECT w.id FROM clips w WHERE w.asset_id=a.id AND w.kind='window' AND w.start_ms=0
    ORDER BY w.end_ms, w.id LIMIT 1
)
WHERE a.library_id IN (SELECT id FROM scope)
"""
_LOCKS = weakref.WeakValueDictionary()
_LOCK_GUARD = threading.Lock()


class CatalogError(RuntimeError):
    """Media indexing could not complete. Previously published files are retained."""


class ModelError(CatalogError):
    """The requested encoder or its index could not supply a usable embedding."""


class _Superseded(CatalogError):
    pass


def _lock_for(*key):
    with _LOCK_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _id(*parts: str | int) -> str:
    payload = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _database_file_identity(path: Path) -> tuple[int, int]:
    info = os.stat(path)
    return info.st_dev, info.st_ino


def _database_incarnation(path: Path, identity: tuple[int, int]) -> str:
    return _id(
        "catalog-incarnation",
        _PROCESS_INCARNATION,
        os.getpid(),
        str(path),
        identity[0],
        identity[1],
    )


def _stat(path: Path, *, directory: bool = False):
    return inspect_path(path, directory=directory)


def _root_info(root: Path):
    try:
        return _stat(root, directory=True)
    except (OSError, RuntimeError):  # symlink loops also raise RuntimeError on Python 3.10
        return None


def _root_key(info) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _signature(info) -> str:
    return file_signature(info)


def _current_path(row) -> Path:
    rel = Path(row["relpath"])
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise FileNotFoundError("素材路径无效")
    source = Path(row["root"]) / rel
    try:
        info = _stat(source)
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError("源文件不可用") from exc
    if _signature(info) != row["file_sig"]:
        raise FileNotFoundError("源文件已更改，请重新扫描")
    return info.path


def _manual_range(start_ms, end_ms, duration_ms):
    if type(start_ms) is not int or type(end_ms) is not int:
        raise ValueError("入点和出点须为非负整数毫秒")
    if start_ms < 0 or end_ms < 0:
        raise ValueError("入点和出点不得为负数")
    if end_ms - start_ms < 1:
        raise ValueError("出点须晚于入点至少 1 毫秒")
    if end_ms > duration_ms:
        raise ValueError("出点超出原片时长")
    if end_ms - start_ms > _MANUAL_MAX_MS:
        raise ValueError("手动片段不得超过 120 秒")


def _media_hash(path: Path, expected: str) -> str:
    digest = hashlib.sha256()
    info = inspect_path(path)
    if file_signature(info) != expected:
        raise FileNotFoundError('素材在扫描期间发生变化')
    with info.path.open('rb') as stream:
        if file_signature(inspect_handle(stream)) != expected:
            raise FileNotFoundError('素材在扫描期间发生变化')
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        if file_signature(inspect_handle(stream)) != expected or file_signature(inspect_path(path)) != expected:
            raise FileNotFoundError('素材在扫描期间发生变化')
    return digest.hexdigest()


def _number(value):
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None


def _duration_ms(path: Path) -> int:
    fields = ("format=format_name,start_time,duration:stream=codec_type,start_pts,start_time,"
              "time_base,duration_ts,duration:stream_disposition=attached_pic")
    try:
        probe = subprocess.run(
            [executable("ffprobe"), "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", _DEMUXERS,
             "-show_entries", fields, "-of", "json", str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=True, timeout=90,
        )
        data = json.loads(probe.stdout)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise CatalogError(f"ffprobe 无法读取 {path.name}") from exc
    streams = [s for s in data.get("streams", []) if s.get("codec_type") in ("audio", "video")
               and not s.get("disposition", {}).get("attached_pic")]
    if not any(s["codec_type"] == "video" for s in streams):
        raise CatalogError(f"{path.name} 没有视频流")
    fmt = data.get("format", {})
    starts, ends = [], []
    for stream in streams:
        tick = _number(stream.get("time_base"))
        pts = _number(stream.get("start_pts"))
        ticks = _number(stream.get("duration_ts"))
        start = pts * tick if tick is not None and pts is not None else _number(stream.get("start_time"))
        duration = ticks * tick if tick is not None and ticks is not None else _number(stream.get("duration"))
        if start is not None:
            starts.append(start)
        if duration is not None and duration > 0:
            ends.append((start or 0) + duration)
    origin = _number(fmt.get("start_time"))
    stream_origin = min(starts, default=None)
    # The container start is rounded to microseconds. Recover the exact PTS when they agree.
    if stream_origin is not None and (origin is None or abs(stream_origin - origin) <= Fraction(1, 1_000_000)):
        origin = stream_origin
    if origin is None:
        origin = 0
    if len(ends) == len(streams):
        length = max(ends) - origin
    else:
        length = _number(fmt.get("duration"))
        # Segment duration in Matroska and pre-roll edits in MOV include the leading PTS gap.
        if length is not None and origin > 0 and {"matroska", "mov"}.intersection(fmt.get("format_name", "").split(",")):
            length -= origin
        if ends:
            length = max(length or 0, max(ends) - origin)
    if length is None or length <= 0:
        raise CatalogError(f"{path.name} 没有可用时长")
    return math.ceil(length * 1000)


def _windows(duration_ms: int):
    last = max(0, duration_ms - 16_000)
    for start in range(0, last, 8_000):
        yield start, start + 16_000
    yield last, duration_ms


_STAMP = r"(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}"
_TIMING = re.compile(rf"^({_STAMP})\s*-->\s*({_STAMP})(?:\s|$)")
_MARKUP = re.compile(r"</?[a-zA-Z][^>]*>|<\d[\d:.,]*>")


def _milliseconds(stamp: str) -> int:
    clock, fraction = re.split(r"[.,]", stamp)
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds * 1000 + int(fraction.ljust(3, "0"))


def _cue(block, duration_ms):
    if not block or block[0].split(maxsplit=1)[0] in {"WEBVTT", "NOTE", "STYLE", "REGION"}:
        return
    for index, line in enumerate(block[:2]):
        match = _TIMING.match(line)
        if match:
            start, end = (_milliseconds(stamp) for stamp in match.groups())
            end = min(end, duration_ms)
            text = html.unescape(_MARKUP.sub("", " ".join(block[index + 1:])))
            text = " ".join(text.split())
            if start < end and text:
                yield start, end, text
            return


def _cues(path: Path, duration_ms: int):
    with path.open("rb") as stream:
        sample = stream.read(8192)
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    else:
        try:
            codecs.getincrementaldecoder("utf-8")(errors="strict").decode(sample)
            encoding = "utf-8-sig"
        except UnicodeDecodeError:
            encoding = "gb18030"
    with path.open(encoding=encoding, errors="replace") as lines:
        block = []
        for line in lines:
            line = line.strip()
            if line:
                block.append(line)
            elif block:
                yield from _cue(block, duration_ms)
                block.clear()
        yield from _cue(block, duration_ms)


def _walk(root: Path):
    def fail(error):
        raise error

    for directory, dirs, names in os.walk(root, onerror=fail, followlinks=False):
        parent = Path(directory)
        _stat(parent, directory=True)
        dirs[:] = sorted(name for name in dirs if not (parent / name).is_symlink())
        media, sidecars = [], []
        for name in sorted(names):
            path = parent / name
            ext = path.suffix.casefold()
            if ext not in _VIDEO and ext not in _SUBTITLE:
                continue
            try:
                _stat(path)
            except FileNotFoundError:
                continue
            (media if ext in _VIDEO else sidecars).append(path)
        # An exact or language-suffixed sidecar belongs to the longest matching movie stem.
        attached = {path.stem.casefold(): [] for path in media}
        for sidecar in sidecars:
            stem = sidecar.stem.casefold()
            while stem and stem not in attached:
                stem = stem.rpartition(".")[0]
            if stem in attached:
                attached[stem].append(sidecar)
        for path in media:
            yield path, attached[path.stem.casefold()]


def _subtitle_signature(sidecars):
    return _id(*(sidecar.name + "\0" + _signature(_stat(sidecar)) for sidecar in sidecars))


def _clip_rows(asset_id, revision, duration_ms, sidecars, include_windows):
    if include_windows:
        for start, end in _windows(duration_ms):
            yield _id(asset_id, revision, "window", start, end), asset_id, "window", start, end, "视频时间窗口"
    for sidecar in sidecars:
        for start, end, text in _cues(sidecar, duration_ms):
            yield _id(asset_id, revision, "subtitle", start, end, text), asset_id, "subtitle", start, end, text


@contextmanager
def _publication(db, library_id, token, *, require_root=True):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT scan_token,path,root_key FROM libraries WHERE id=?", (library_id,)).fetchone()
        if row is None or row['scan_token'] != token:
            raise _Superseded("另一个进程已开始重新扫描此库")
        if require_root:
            root = _root_info(Path(row['path']))
            if root is None or _root_key(root) != row['root_key']:
                raise CatalogError('片库根目录已更换或离线。')
        yield


def _execute_script(db, script):
    """Execute a SQL script without ``executescript``'s implicit commit."""
    statement = []
    for line in script.splitlines(keepends=True):
        statement.append(line)
        candidate = "".join(statement)
        if sqlite3.complete_statement(candidate):
            db.execute(candidate)
            statement.clear()
    if "".join(statement).strip():
        raise CatalogError("目录数据库 schema 不是完整的 SQL")


def _migrate_generations(db):
    """Install the schema and generation triggers in one transaction."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version >= _GENERATION_SCHEMA_VERSION:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= _GENERATION_SCHEMA_VERSION:
            return
        for name in _GENERATION_TRIGGER_NAMES:
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
        _execute_script(db, _SCHEMA)
        db.execute("""INSERT OR IGNORE INTO library_generations(library_id, generation)
                      SELECT id, 1 FROM libraries""")
        db.execute("""INSERT OR IGNORE INTO vector_generations(
                          library_id, fingerprint, generation, missing_vectors)
                      SELECT a.library_id, v.fingerprint, 1,
                             (SELECT count(*)
                              FROM clips c2 JOIN assets a2 ON a2.id=c2.asset_id
                              WHERE a2.library_id=a.library_id AND c2.kind='window'
                                AND NOT EXISTS (SELECT 1 FROM vectors v2
                                                WHERE v2.clip_id=c2.id
                                                  AND v2.fingerprint=v.fingerprint))
                      FROM vectors v
                      JOIN clips c ON c.id=v.clip_id
                      JOIN assets a ON a.id=c.asset_id
                      WHERE c.kind='window'
                      GROUP BY a.library_id, v.fingerprint""")
        # Version 1 kept incremental counters that an INSERT OR REPLACE could
        # under-count. Reconstruct every known lane from the actual rows.
        db.execute("""
            UPDATE vector_generations
            SET missing_vectors=(
                SELECT count(*)
                FROM clips c JOIN assets a ON a.id=c.asset_id
                WHERE a.library_id=vector_generations.library_id
                  AND c.kind='window'
                  AND NOT EXISTS (
                      SELECT 1 FROM vectors v
                      WHERE v.clip_id=c.id
                        AND v.fingerprint=vector_generations.fingerprint
                  )
            )""")
        # A restored snapshot retains its revision. Any new write generates a
        # fresh revision, even when it produces the same numerical generation.
        db.execute("""INSERT OR IGNORE INTO library_index_revisions(library_id, revision)
                      SELECT library_id, hex(randomblob(16)) FROM library_generations""")
        db.execute(f"PRAGMA user_version={_GENERATION_SCHEMA_VERSION}")


def _ensure_vector_generation(db, library_id, fingerprint):
    """Initialize a model's missing-vector baseline before any vector is written."""
    row = db.execute("""SELECT 1 FROM vector_generations
                        WHERE library_id=? AND fingerprint=?""",
                     (library_id, fingerprint)).fetchone()
    if row is not None:
        return
    with db:
        db.execute("""INSERT OR IGNORE INTO vector_generations(
                          library_id, fingerprint, generation, missing_vectors)
                      SELECT ?, ?, 0,
                             (SELECT count(*)
                              FROM clips c JOIN assets a ON a.id=c.asset_id
                              WHERE a.library_id=? AND c.kind='window'
                                AND NOT EXISTS (SELECT 1 FROM vectors v
                                                WHERE v.clip_id=c.id
                                                  AND v.fingerprint=?))""",
                   (library_id, fingerprint, library_id, fingerprint))


def _index_file(db, library_id, token, root, source, sidecars):
    relpath = source.relative_to(root).as_posix()
    asset_id = _id(library_id, relpath)
    with db:
        db.execute("INSERT INTO seen(id) VALUES (?)", (asset_id,))
    old = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    file_sig = _signature(_stat(source))
    sub_sig = _subtitle_signature(sidecars)
    same_file = old is not None and old["file_sig"] == file_sig
    revision = old["revision"] if same_file else _media_hash(source, file_sig)
    new_revision = old is None or old["revision"] != revision
    if new_revision and _signature(_stat(source)) != file_sig:
        raise CatalogError("素材在扫描期间发生变化")
    duration_ms = _duration_ms(source) if new_revision else old["duration_ms"]
    if new_revision or sub_sig != old["subtitle_sig"]:
        # Only TEMP receives writes while reading subtitles or generating windows.
        with db:
            db.execute("DELETE FROM staged_clips")
            db.executemany("INSERT OR IGNORE INTO staged_clips VALUES (?,?,?,?,?,?)",
                           _clip_rows(asset_id, revision, duration_ms, sidecars, new_revision))
        if _subtitle_signature(sidecars) != sub_sig or _signature(_stat(source)) != file_sig:
            raise CatalogError("素材在扫描期间发生变化")
        with _publication(db, library_id, token):
            updated = db.execute("""UPDATE assets
                                    SET revision=?, file_sig=?, subtitle_sig=?, duration_ms=?
                                    WHERE id=?""",
                                 (revision, file_sig, sub_sig, duration_ms, asset_id)).rowcount
            if not updated:
                db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                           (asset_id, library_id, relpath, source.stem, revision,
                            file_sig, sub_sig, duration_ms))
            if new_revision:
                db.execute("DELETE FROM clips WHERE asset_id=?", (asset_id,))
            else:
                db.execute("DELETE FROM clips WHERE asset_id=? AND kind='subtitle'", (asset_id,))
            db.execute("INSERT INTO clips SELECT * FROM staged_clips")
    elif not same_file:
        if _signature(_stat(source)) != file_sig:
            raise CatalogError("素材在扫描期间发生变化")
        with _publication(db, library_id, token):
            db.execute("UPDATE assets SET file_sig=? WHERE id=?", (file_sig, asset_id))
    return asset_id, revision, file_sig, relpath


def _fingerprint(encoder) -> str:
    try:
        fingerprint = encoder.fingerprint
    except Exception as exc:
        raise ModelError("无法读取模型指纹") from exc
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise ModelError("模型指纹必须是非空字符串")
    return fingerprint


def _encode(encoder, method, *args, **kwargs):
    try:
        # Let the native runtime schedule queries and video windows. Other adapters still need a lock.
        schedules_inference = getattr(type(encoder), '_schedules_inference', False)
        with nullcontext() if schedules_inference else _lock_for(id(encoder)):
            raw = getattr(encoder, method)(*args, **kwargs)
            if isinstance(raw, (str, bytes, bytearray)):
                raise ValueError("向量须为数值序列")
            values = tuple(float(value) for value in raw)
        if not values or not all(math.isfinite(value) for value in values):
            raise ValueError("向量为空或含非有限数值")
        scale = max(abs(value) for value in values)
        if not scale:
            raise ValueError("零向量没有方向")
        scaled = tuple(value / scale for value in values)
        norm = math.sqrt(math.fsum(value * value for value in scaled))
        return tuple(value / norm for value in scaled)
    except Exception as exc:
        subject = "查询" if method == "encode_query" else "视频窗口"
        raise ModelError(f"模型编码{subject}失败：{exc}") from exc


def _encode_clip(encoder, source, start, end, file_sig):
    method = getattr(type(encoder), "_encode_clip_for_catalog", None)
    if (getattr(type(encoder), "_catalog_clip_protocol", None) == _CATALOG_CLIP_PROTOCOL
            and callable(method)):
        return _encode(encoder, "_encode_clip_for_catalog", source, start, end,
                       expected_file_sig=file_sig)
    return _encode(encoder, "encode_clip", source, start, end)


def _index_vectors(db, library_id, token, asset_id, revision, source, file_sig, encoder, *,
                   checkpoints, root_key, progress):
    fingerprint = _fingerprint(encoder)
    _ensure_vector_generation(db, library_id, fingerprint)
    # The pilot team's repair case found that a partially indexed film was re-encoding all windows.
    # Snapshot just the missing IDs into TEMP before inference and atomically publish this film's repair.
    with db:
        db.execute('DELETE FROM missing_windows')
        db.execute('''INSERT INTO missing_windows SELECT c.id,c.start_ms,c.end_ms FROM clips c
                      WHERE asset_id=? AND kind='window' AND NOT EXISTS (
                          SELECT 1 FROM vectors v WHERE v.clip_id=c.id AND v.fingerprint=?)
                      ORDER BY c.start_ms,c.id''', (asset_id, fingerprint))
    total = db.execute('SELECT count(*) FROM missing_windows').fetchone()[0]
    if not total:
        return
    model = db.execute("SELECT dimensions FROM models WHERE fingerprint=?", (fingerprint,)).fetchone()
    dimensions = model[0] if model else None
    checkpoint = checkpoints.open(library_id=library_id, root_key=root_key, asset_id=asset_id,
                                  media_revision=revision, file_signature=file_sig,
                                  model_fingerprint=fingerprint) if checkpoints is not None else None
    if progress is not None:
        progress(windows_done=0, windows_total=total)
    # Only the TEMP rows are eligible for atomic publication. The side database survives interruption.
    with db:
        db.execute("DELETE FROM staged_vectors")
        for count, (clip_id, start, end) in enumerate(db.execute(
                'SELECT clip_id,start_ms,end_ms FROM missing_windows ORDER BY start_ms,clip_id'), 1):
            if _signature(_stat(source)) != file_sig:
                raise CatalogError("素材在编码期间发生变化")
            data = checkpoint.get(start, end, dimensions=dimensions) if checkpoint is not None else None
            if data is None:
                unit = _encode_clip(encoder, source, start, end, file_sig)
                if dimensions is not None and len(unit) != dimensions:
                    raise ModelError("同一模型指纹产生了不同维数的向量")
                data = struct.pack(f"<{len(unit)}f", *unit)
                if _signature(_stat(source)) != file_sig:
                    raise CatalogError("素材在编码期间发生变化")
                if checkpoint is not None:
                    checkpoint.put(start, end, data)
            if dimensions is None:
                dimensions = len(data) // 4
            db.execute("INSERT INTO staged_vectors VALUES (?,?)", (clip_id, data))
            if progress is not None:
                progress(windows_done=count, windows_total=total)
    if _signature(_stat(source)) != file_sig:
        raise CatalogError("素材在编码期间发生变化")
    with _publication(db, library_id, token):
        db.execute("INSERT OR IGNORE INTO models VALUES (?,?)", (fingerprint, dimensions))
        actual = db.execute("SELECT dimensions FROM models WHERE fingerprint=?", (fingerprint,)).fetchone()
        if dimensions != actual[0]:
            raise ModelError("不同素材的模型向量维数不一致")
        db.execute("""
            INSERT INTO vectors(clip_id, fingerprint, embedding)
            SELECT staged.clip_id, ?, staged.embedding
            FROM staged_vectors AS staged
            WHERE NOT EXISTS (
                SELECT 1 FROM vectors current
                WHERE current.clip_id=staged.clip_id
                  AND current.fingerprint=?
            )""", (fingerprint, fingerprint))
    if checkpoint is not None:
        checkpoint.discard()


def _normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _lexical_scorer(query):
    phrase = _normalized(query)
    words = re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", phrase)
    terms = set()
    for word in words:
        if len(word) > 2 and "\u3400" <= word[0] <= "\u9fff":
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        else:
            terms.add(word)

    def score(text):
        text = _normalized(text)
        if phrase in text:
            return 1.0
        if not terms:
            return 0.0
        covered = sum(term in text for term in terms)
        return 0.75 * covered / len(terms)

    return score


def _add_semantic_hits(db, fingerprint, unit, candidates=None):
    model = db.execute("SELECT dimensions FROM models WHERE fingerprint=?", (fingerprint,)).fetchone()
    if model is None:
        return  # No indexed asset for this generation; lexical hits still have their own evidence.
    if len(unit) != model[0]:
        raise ModelError("查询向量与同指纹的片库向量维数不同")
    unpack = struct.Struct(f"<{len(unit)}f").unpack

    def cosine(blob):
        dot = math.fsum(q * v for q, v in zip(unit, unpack(blob)))
        return min(1.0, max(-1.0, dot))

    db.create_function("cosine", 1, cosine, deterministic=True)
    if candidates is None:
        sources = "assets a JOIN clips c ON c.asset_id=a.id JOIN vectors v ON v.clip_id=c.id"
    else:
        db.execute("CREATE TEMP TABLE candidate_windows (id INTEGER PRIMARY KEY)")
        db.executemany("INSERT OR IGNORE INTO candidate_windows VALUES (?)", ((key,) for key in candidates))
        # Rank lexical hits with the same semantic support, even if ANN omitted their windows.
        db.execute("""INSERT OR IGNORE INTO candidate_windows
                      SELECT c.rowid FROM hits h JOIN clips c ON c.id=h.clip_id WHERE h.kind='window'""")
        db.execute("""INSERT OR IGNORE INTO candidate_windows
                      SELECT w.rowid FROM hits cue JOIN clips w ON w.asset_id=cue.asset_id
                      WHERE cue.kind='subtitle' AND w.kind='window'
                        AND w.start_ms>cue.start_ms-16000 AND w.start_ms<cue.end_ms AND w.end_ms>cue.start_ms""")
        sources = """candidate_windows picked
                     CROSS JOIN clips c ON c.rowid=picked.id AND c.kind='window'
                     CROSS JOIN assets a ON a.id=c.asset_id
                     CROSS JOIN vectors v ON v.clip_id=c.id"""
    db.execute(f"""INSERT INTO hits(clip_id,asset_id,kind,start_ms,end_ms,similarity)
                   SELECT c.id,a.id,c.kind,c.start_ms,c.end_ms,cosine(v.embedding)
                   FROM {sources}
                   WHERE a.library_id IN (SELECT id FROM scope) AND v.fingerprint=?
                   ON CONFLICT(clip_id) DO UPDATE SET similarity=excluded.similarity""", (fingerprint,))
    db.execute("DELETE FROM hits WHERE lex=0 AND similarity<=0")
    # Add semantic support to the exact cue interval. The 16 s bound keeps each range probe local.
    db.execute("CREATE INDEX temp.hit_time ON hits(asset_id,kind,start_ms)")
    db.execute("""UPDATE hits AS cue SET similarity=(
                  SELECT max(w.similarity) FROM hits w WHERE w.asset_id=cue.asset_id AND w.kind='window'
                  AND w.start_ms>cue.start_ms-16000 AND w.start_ms<cue.end_ms AND w.end_ms>cue.start_ms
                  ) WHERE cue.kind='subtitle'""")


def _search_scope(db, library_ids):
    db.execute('CREATE TEMP TABLE scope (id TEXT PRIMARY KEY)')
    for library_id in dict.fromkeys(library_ids):
        lib = db.execute('SELECT path,status,root_key FROM libraries WHERE id=?', (library_id,)).fetchone()
        if lib is None:
            raise KeyError(library_id)
        root_info = _root_info(Path(lib['path']))
        if lib['status'] != 'offline' and root_info is not None and lib['root_key'] == _root_key(root_info):
            db.execute('INSERT INTO scope VALUES (?)', (library_id,))


def _ranked_rows(db, query, model_query, candidates=None):
    db.create_function("lexical", 1, _lexical_scorer(query), deterministic=True)
    db.execute("""CREATE TEMP TABLE hits (
               clip_id TEXT PRIMARY KEY, asset_id TEXT, kind TEXT, start_ms INTEGER, end_ms INTEGER,
               lex REAL NOT NULL DEFAULT 0, similarity REAL)""")
    db.execute("""INSERT INTO hits(clip_id,asset_id,kind,start_ms,end_ms,lex)
                  SELECT * FROM (
                    SELECT c.id,a.id,c.kind,c.start_ms,c.end_ms,
                           lexical(CASE WHEN c.kind='subtitle' THEN c.evidence ELSE a.title END) AS score
                    FROM assets a JOIN clips c ON c.asset_id=a.id
                    WHERE a.library_id IN (SELECT id FROM scope)
                      AND (c.kind='subtitle' OR (c.kind='window' AND c.start_ms=0))
                  ) WHERE score>0""")
    if model_query:
        _add_semantic_hits(db, *model_query, candidates=candidates)
    # Exact lexical hits outrank a lone visual match. Supporting windows add to the cue's rank.
    return db.execute("SELECT h.lex, h.similarity, clip.* FROM hits h JOIN (" + _RESULT + """
                      ) clip ON clip.id=h.clip_id
                      ORDER BY h.lex + 0.9 * CASE WHEN h.lex>0 THEN max(0,coalesce(h.similarity,0))
                                                 ELSE h.similarity END DESC,
                               h.lex DESC, clip.kind='subtitle' DESC, clip.title, clip.start_ms, clip.id""")


def _result(row):
    result = {key: row[key] for key in ("id", "library_id", "asset_id", "revision", "title", "start_ms",
                                        "end_ms", "duration_ms", "evidence", "kind")}
    if row["kind"] == _MANUAL_KIND:
        result["play_start_ms"] = row["start_ms"]
    else:
        result["play_start_ms"] = max(0, row["start_ms"] - 3000)
    return result


def _overlaps(start, end, selected):
    return any(2 * (min(end, right) - max(start, left)) >= min(end - start, right - left)
               for left, right in selected)


def _select_results(rows, query, limit):
    results, selected, valid = [], {}, {}
    for row in rows:
        asset_id = row['asset_id']
        if asset_id not in valid:
            try:
                _current_path(row)
                valid[asset_id] = True
            except FileNotFoundError:
                valid[asset_id] = False
        if not valid[asset_id] or _overlaps(row['start_ms'], row['end_ms'], selected.get(asset_id, ())):
            continue
        result = _result(row)
        if query and result['kind'] == 'window':
            if row['lex']:
                result.update(kind='title', evidence='片名命中「' + row['title'] + '」')
            else:
                result.update(kind='semantic', evidence=f"视频窗口与查询的余弦相似度 {row['similarity']:.3f}")
        results.append(result)
        selected.setdefault(asset_id, []).append((row['start_ms'], row['end_ms']))
        if len(results) == limit:
            break
    return results


class Catalog:
    def __init__(self, data_dir: Path):
        directory = Path(data_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self._database = directory / "catalog.sqlite3"
        with _lock_for(self._database), closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            _migrate_generations(db)
            db.execute('CREATE INDEX IF NOT EXISTS asset_browse_order ON assets(title, id, library_id)')
            db.execute('CREATE TABLE IF NOT EXISTS browse_cursor_key AS SELECT randomblob(32) AS secret')
            self._browse_secret = db.execute('SELECT secret FROM browse_cursor_key').fetchone()[0]

    def _connect(self):
        db = sqlite3.connect(self._database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=FILE")
        return db

    def add_library(self, path: str) -> dict:
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise ValueError("请输入有效的片库目录")
        info = _root_info(Path(os.path.abspath(os.path.expanduser(path))))
        if info is None:
            raise ValueError("片库必须是可访问且不含符号链接的目录")
        root = info.path
        try:
            with os.scandir(root):
                pass
        except OSError as exc:
            raise ValueError("片库目录不可读取") from exc
        library_id = _id("library", os.path.normcase(str(root)))
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO libraries(id,path,name,root_key) VALUES (?,?,?,?)",
                       (library_id, str(root), root.name or str(root), _root_key(info)))
            return dict(db.execute(_LIBRARY + " WHERE l.id=?", (library_id,)).fetchone())

    def libraries(self, *, details=True, library_ids=None, track_scans=True) -> list[dict]:
        with closing(self._connect()) as db:
            if not details:
                # Authorization only needs the registered scope. Search and resolve
                # each verify the selected library and files in their own snapshot.
                return [dict(row) for row in db.execute('SELECT id,path FROM libraries')]
            rows = [dict(row) for row in db.execute(_LIBRARY + " ORDER BY l.name,l.path")]
        if library_ids is not None:
            rows = [row for row in rows if row['id'] in library_ids]
        for row in rows:
            if _root_info(Path(row["path"])) is None:
                row["status"] = "offline"
            elif track_scans and _lock_for(self._database, row["id"]).locked():
                row["status"] = "scanning"
        return rows

    def generation(self, library_id: str, fingerprint: str) -> dict:
        """Return persisted epochs and a process-scoped external-index identity.

        The integer epochs survive a clean process restart and remain monotonic
        within one incarnation, but they are not a portable identity: the
        database file can be deleted and restored to an earlier snapshot with
        the same path-derived library ID and counters. ``incarnation`` combines
        a non-rollbackable per-process nonce, the current SQLite file identity
        and the database path. ``index_token`` hashes that incarnation together
        with the complete returned epoch state.

        External ANN caches MUST key reuse on ``index_token`` (or include both
        ``incarnation`` and all epoch fields) and MUST rebuild when it changes.
        The token is deliberately scoped to one process and file incarnation;
        do not persist it or treat it as an O(1) durable cross-process identity.
        If SQLite bytes are restored in place under the same file identity,
        restart the process before trusting an external index.

        ``model_fingerprint`` is the encoder's source-level fingerprint passed
        through unchanged. ``missing_vectors is None`` means no baseline exists;
        ``None`` or any nonzero count is not a complete exact index baseline.
        """
        if not isinstance(library_id, str) or not library_id:
            raise ValueError("片库 ID 无效")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("模型指纹必须是非空字符串")
        identity = _database_file_identity(self._database)
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT coalesce(lg.generation, 0) AS library_generation,
                       vg.generation AS generation, vg.missing_vectors
                FROM libraries l
                LEFT JOIN library_generations lg ON lg.library_id=l.id
                LEFT JOIN vector_generations vg
                       ON vg.library_id=l.id AND vg.fingerprint=?
                WHERE l.id=?""", (fingerprint, library_id)).fetchone()
        if _database_file_identity(self._database) != identity:
            raise CatalogError("目录数据库在读取代次时发生变化，请重试")
        if row is None:
            raise KeyError(library_id)
        missing = row["missing_vectors"]
        initialized = missing is not None
        library_generation = int(row["library_generation"])
        generation = int(row["generation"] or 0)
        missing_vectors = None if missing is None else int(missing)
        incarnation = _database_incarnation(self._database, identity)
        index_token = _id(
            "external-index-generation",
            _GENERATION_SCHEMA_VERSION,
            incarnation,
            library_id,
            fingerprint,
            library_generation,
            generation,
            missing_vectors,
            initialized,
        )
        return {
            "library_id": library_id,
            "model_fingerprint": fingerprint,
            "library_generation": library_generation,
            "generation": generation,
            "missing_vectors": missing_vectors,
            "initialized": initialized,
            "incarnation": incarnation,
            "index_token": index_token,
            "trust_scope": "process",
        }

    get_generation = generation

    def scan(self, library_id: str, encoder=None, *, checkpoints=None, progress=None, prune_missing=True) -> dict:
        if not isinstance(library_id, str):
            raise ValueError("片库 ID 无效")
        with _lock_for(self._database, library_id), closing(self._connect()) as db:
            row = db.execute("SELECT path,root_key FROM libraries WHERE id=?", (library_id,)).fetchone()
            if row is None:
                raise KeyError(library_id)
            root = Path(row["path"])
            token = uuid.uuid4().hex
            with db:
                db.execute("UPDATE libraries SET scan_token=? WHERE id=?", (token, library_id))
            db.executescript("""CREATE TEMP TABLE seen (id TEXT PRIMARY KEY, revision TEXT, file_sig TEXT, relpath TEXT);
                              CREATE TEMP TABLE staged_clips AS SELECT * FROM clips WHERE 0;
                              CREATE UNIQUE INDEX temp.staged_id ON staged_clips(id);
                              CREATE TEMP TABLE missing_windows (clip_id TEXT, start_ms INTEGER, end_ms INTEGER);
                              CREATE TEMP TABLE staged_vectors (clip_id TEXT PRIMARY KEY, embedding BLOB NOT NULL);""")
            initial = _root_info(root)
            error, error_count, complete = None, 0, False
            files_done = files_seen = 0
            phase = 'discovering'

            def report(**windows):
                if progress is not None:
                    progress({'phase': phase, 'files_seen': files_seen, 'files_done': files_done,
                              'files_failed': error_count, **windows})

            report()
            if initial is not None and row['root_key'] != _root_key(initial):
                # A replaced mount must never inherit the previous library's grants.
                initial = None
            if initial is not None:
                try:
                    for source, sidecars in _walk(root):
                        if _root_key(_stat(root, directory=True)) != _root_key(initial):
                            raise OSError("片库根目录在扫描期间发生变化")
                        files_seen += 1
                        report()
                        try:
                            identity = _index_file(db, library_id, token, root, source, sidecars)
                            if encoder is not None:
                                asset_id, revision, file_sig, relpath = identity
                                with db:
                                    db.execute('UPDATE seen SET revision=?,file_sig=?,relpath=? WHERE id=?',
                                               (revision, file_sig, relpath, asset_id))
                            files_done += 1
                        except _Superseded:
                            raise
                        except (OSError, CatalogError) as exc:
                            error = error or exc
                            error_count += 1
                        report()
                    complete = True
                except _Superseded:
                    raise
                except OSError as exc:
                    error = error or exc
                    error_count += 1
            if encoder is not None and initial is not None:
                # Publish metadata across the library first so titles and subtitles can be searched during inference.
                phase = 'embedding'
                files_done = 0
                report()
                for asset_id, revision, file_sig, relpath in db.execute(
                        'SELECT id,revision,file_sig,relpath FROM seen WHERE relpath IS NOT NULL ORDER BY rowid'):
                    current = _root_info(root)
                    if current is None or row['root_key'] != _root_key(current):
                        complete = False
                        error = error or CatalogError('片库根目录在编码期间发生变化')
                        error_count += 1
                        break
                    try:
                        source = root / relpath
                        if _signature(_stat(source)) != file_sig:
                            raise CatalogError('素材在等待编码时发生变化')
                        _index_vectors(db, library_id, token, asset_id, revision, source, file_sig, encoder,
                                       checkpoints=checkpoints, root_key=row['root_key'],
                                       progress=report if progress is not None else None)
                        files_done += 1
                    except _Superseded:
                        raise
                    except (OSError, CatalogError) as exc:
                        error = error or exc
                        error_count += 1
                    report()
            current = _root_info(root)
            online = initial and current and _root_key(current) == _root_key(initial)
            # A disconnected mount can leave an empty directory at the same pathname.
            if online and row["root_key"] != _root_key(current) and not db.execute("SELECT 1 FROM seen LIMIT 1").fetchone():
                if db.execute("SELECT 1 FROM assets WHERE library_id=? LIMIT 1", (library_id,)).fetchone():
                    online = False
            status = "offline" if not online else "error" if error else "ready"
            with _publication(db, library_id, token, require_root=bool(online)):
                if online and complete and prune_missing:
                    db.execute("DELETE FROM assets WHERE library_id=? AND id NOT IN (SELECT id FROM seen)", (library_id,))
                db.execute("UPDATE libraries SET status=?, scan_token=NULL, root_key=coalesce(?,root_key) WHERE id=?",
                           (status, _root_key(current) if online else None, library_id))
            if status == "error":
                failure_type = ModelError if isinstance(error, ModelError) else CatalogError
                raise failure_type(f"扫描有 {error_count} 项失败。{error}") from error
            return dict(db.execute(_LIBRARY + " WHERE l.id=?", (library_id,)).fetchone())

    def browse(self, library_ids: list[str], limit: int, cursor: str | None = None) -> tuple[list[dict], str | None]:
        """Return one available opening clip per film in the supplied, already authorized scope."""
        validate_options(library_ids, limit)
        position = cursor_position(self._browse_secret, library_ids, cursor)
        if not library_ids:
            return [], None
        after = ' AND (a.title, a.id) > (?, ?)' if position is not None else ''
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            _search_scope(db, library_ids)
            rows = db.execute(_BROWSE + after + ' ORDER BY a.title, a.id', position or ())
            results = []
            for row in rows:
                try:
                    _current_path(row)
                except FileNotFoundError:
                    continue
                # A live lookahead distinguishes a full final page from a page with a successor.
                if len(results) == limit:
                    return results, next_cursor(self._browse_secret, library_ids, results[-1])
                results.append(_result(row))
            return results, None

    def search(self, query: str, library_ids: list[str], limit: int, encoder=None,
               *, candidate_index=None) -> list[dict]:
        if not isinstance(query, str) or not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("查询须为文本，条数须为非负整数")
        if not isinstance(library_ids, (list, tuple)) or not all(isinstance(i, str) for i in library_ids):
            raise ValueError("请按 ID 列表指定片库")
        if not limit or not library_ids:
            return []
        query = query.strip()
        with closing(self._connect()) as db:
            # Hold one read snapshot across selecting scope, ranking and resolving candidate metadata.
            db.execute("BEGIN")
            _search_scope(db, library_ids)
            if not query:
                rows = db.execute(_RESULT + """ WHERE a.library_id IN (SELECT id FROM scope)
                                  AND c.kind='window' AND c.start_ms=0 ORDER BY a.title,a.id""")
                return _select_results(rows, query, limit)
            model_query = None
            if encoder is not None:
                fingerprint = _fingerprint(encoder)
                # Before the first film's vectors commit, lexical results are already available.
                # Probe the authorized libraries in this snapshot before waiting for inference.
                has_vector = db.execute('''SELECT 1 FROM scope s
                        CROSS JOIN vector_generations g ON g.library_id=s.id AND g.fingerprint=?
                        CROSS JOIN assets a ON a.library_id=s.id
                        CROSS JOIN clips c ON c.asset_id=a.id AND c.kind='window'
                        CROSS JOIN vectors v ON v.clip_id=c.id AND v.fingerprint=g.fingerprint
                        LIMIT 1''', (fingerprint,)).fetchone()
                if has_vector:
                    # Release the read snapshot while waiting for the shared model.
                    db.rollback()
                    model_query = fingerprint, _encode(encoder, 'encode_query', query)
                    db.execute('BEGIN')
                    _search_scope(db, library_ids)
            if model_query and candidate_index is not None:
                # The provider oversamples within each library and validates rowids against
                # this read snapshot before handing them to the exact ranker.
                try:
                    candidates = candidate_index.window_ids(db, *model_query, limit)
                except Exception:
                    candidates = None
                if candidates is not None:
                    with closing(_ranked_rows(db, query, model_query, candidates)) as rows:
                        results = _select_results(rows, query, limit)
                    if len(results) == limit:
                        return results
                    # Overlap removal or changed files can exhaust the candidate pool.
                    db.execute("DROP TABLE temp.hits")
            return _select_results(_ranked_rows(db, query, model_query), query, limit)

    def resolve(self, clip_id: str) -> dict:
        if not isinstance(clip_id, str):
            raise ValueError("片段 ID 无效")
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            row = db.execute(_RESULT + " WHERE c.id=?", (clip_id,)).fetchone()
            if row is None:
                raise KeyError(clip_id)
            library = db.execute('SELECT path,status,root_key FROM libraries WHERE id=?', (row['library_id'],)).fetchone()
            root_info = _root_info(Path(library['path'])) if library else None
            if not library or library['status'] == 'offline' or root_info is None or _root_key(root_info) != library['root_key']:
                raise FileNotFoundError('片库根目录已更换或离线。')
            result = _result(row)
            result["path"] = str(_current_path(row))
            result["file_sig"] = row["file_sig"]
            return result

    def create_manual_clip(self, source_clip_id: str, start_ms: int, end_ms: int) -> dict:
        """Persist an absolute source range without accepting client paths or revisions."""
        if not isinstance(source_clip_id, str) or not source_clip_id:
            raise ValueError("源片段 ID 无效")
        with closing(self._connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                source = db.execute(_RESULT + " WHERE c.id=?", (source_clip_id,)).fetchone()
                if source is None:
                    raise KeyError(source_clip_id)
                library = db.execute("SELECT status,root_key FROM libraries WHERE id=?",
                                     (source["library_id"],)).fetchone()
                if library is None:
                    raise KeyError(source["library_id"])
                _manual_range(start_ms, end_ms, source["duration_ms"])
                source_path = _verified_manual_source(source, library)
                clip_id = _id(source["asset_id"], source["revision"], _MANUAL_KIND, start_ms, end_ms)

                try:
                    stream = source_path.open("rb")
                except OSError as exc:
                    raise FileNotFoundError("源文件不可用") from exc
                with stream:
                    if file_signature(inspect_handle(stream)) != source["file_sig"]:
                        raise FileNotFoundError("素材版本已改变。")
                    existing = db.execute(_RESULT + " WHERE c.id=?", (clip_id,)).fetchone()
                    if existing is not None:
                        if not (
                            existing["asset_id"] == source["asset_id"]
                            and existing["library_id"] == source["library_id"]
                            and existing["revision"] == source["revision"]
                            and existing["kind"] == _MANUAL_KIND
                            and existing["start_ms"] == start_ms
                            and existing["end_ms"] == end_ms
                            and existing["evidence"] == _MANUAL_EVIDENCE
                        ):
                            raise ValueError("片段 ID 冲突")
                        _verified_manual_source(source, library)
                        if file_signature(inspect_handle(stream)) != source["file_sig"]:
                            raise FileNotFoundError("素材版本已改变。")
                        db.commit()
                        return _result(existing)

                    db.execute("""INSERT INTO clips(id,asset_id,kind,start_ms,end_ms,evidence)
                                  VALUES(?,?,?,?,?,?)""",
                               (clip_id, source["asset_id"], _MANUAL_KIND, start_ms, end_ms,
                                _MANUAL_EVIDENCE))
                    _verified_manual_source(source, library)
                    if file_signature(inspect_handle(stream)) != source["file_sig"]:
                        raise FileNotFoundError("素材版本已改变。")
                    row = db.execute(_RESULT + " WHERE c.id=?", (clip_id,)).fetchone()
                    result = _result(row)
                    db.commit()
                    return result
            except BaseException:
                db.rollback()
                raise


def _verified_manual_source(source, library):
    if library["status"] == "offline":
        raise FileNotFoundError("片库根目录已更换或离线。")
    root_info = _root_info(Path(source["root"]))
    if root_info is None or _root_key(root_info) != library["root_key"]:
        raise FileNotFoundError("片库根目录已更换或离线。")
    return _current_path(source)
