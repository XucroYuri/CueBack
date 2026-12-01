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
import stat
import struct
import subprocess
import threading
import unicodedata
import uuid
import weakref
from contextlib import closing, contextmanager
from fractions import Fraction
from pathlib import Path

from .media import executable


_VIDEO = frozenset(".mp4 .m4v .mov .mkv .webm .avi .mpg .mpeg .mpe .m2v .ts .mts .m2ts .wmv .asf .flv .3gp .3g2 .ogv .vob .mxf".split())
_SUBTITLE = {".srt", ".vtt"}
# Self-contained video demuxers. A file submitted as a movie cannot open a playlist's other paths.
_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,mpegvideo,asf,flv,ogg,mxf"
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
"""
_LIBRARY = """
SELECT l.id, l.name, l.path, l.status,
       (SELECT count(*) FROM assets a WHERE a.library_id = l.id) AS asset_count,
       (SELECT count(*) FROM assets a JOIN clips c ON a.id = c.asset_id
        WHERE a.library_id = l.id) AS clip_count
FROM libraries l
"""
_RESULT = """
SELECT c.id, a.library_id, a.id AS asset_id, a.revision, a.title,
       c.start_ms, c.end_ms, a.duration_ms, c.evidence, c.kind,
       l.path AS root, a.relpath, a.file_sig
FROM clips c JOIN assets a ON a.id = c.asset_id JOIN libraries l ON l.id = a.library_id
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


def _stat(path: Path, *, directory: bool = False):
    # Checking the leaf first also excludes dangling and cyclic symlinks during discovery.
    if path.is_symlink() or path.resolve(strict=True) != path:
        raise FileNotFoundError("路径含符号链接")
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise FileNotFoundError("目录或普通文件不可用")
    return info


def _root_info(root: Path):
    try:
        return _stat(root, directory=True)
    except (OSError, RuntimeError):  # symlink loops also raise RuntimeError on Python 3.10
        return None


def _root_key(info) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _signature(info) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _current_path(row) -> Path:
    rel = Path(row["relpath"])
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise FileNotFoundError("素材路径无效")
    source = Path(row["root"]) / rel
    try:
        current = _signature(_stat(source))
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError("源文件不可用") from exc
    if current != row["file_sig"]:
        raise FileNotFoundError("源文件已更改，请重新扫描")
    return source


def _media_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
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


def _index_file(db, library_id, token, root, source, sidecars, encoder):
    relpath = source.relative_to(root).as_posix()
    asset_id = _id(library_id, relpath)
    with db:
        db.execute("INSERT INTO seen VALUES (?)", (asset_id,))
    old = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    file_sig = _signature(_stat(source))
    sub_sig = _subtitle_signature(sidecars)
    same_file = old is not None and old["file_sig"] == file_sig
    revision = old["revision"] if same_file else _media_hash(source)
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
            db.execute("""INSERT INTO assets VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       revision=excluded.revision, file_sig=excluded.file_sig,
                       subtitle_sig=excluded.subtitle_sig, duration_ms=excluded.duration_ms""",
                       (asset_id, library_id, relpath, source.stem, revision, file_sig, sub_sig, duration_ms))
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
    if encoder is not None:
        _index_vectors(db, library_id, token, asset_id, revision, duration_ms, source, file_sig, encoder)


def _fingerprint(encoder) -> str:
    try:
        fingerprint = encoder.fingerprint
    except Exception as exc:
        raise ModelError("无法读取模型指纹") from exc
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise ModelError("模型指纹必须是非空字符串")
    return fingerprint


def _encode(encoder, method, *args):
    try:
        # A single runtime can serve background scans and interactive queries.
        with _lock_for(id(encoder)):
            raw = getattr(encoder, method)(*args)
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


def _index_vectors(db, library_id, token, asset_id, revision, duration_ms, source, file_sig, encoder):
    fingerprint = _fingerprint(encoder)
    missing = db.execute("""SELECT 1 FROM clips c WHERE asset_id=? AND kind='window'
                          AND NOT EXISTS (SELECT 1 FROM vectors v WHERE v.clip_id=c.id AND v.fingerprint=?)
                          LIMIT 1""", (asset_id, fingerprint)).fetchone()
    if not missing:
        return
    model = db.execute("SELECT dimensions FROM models WHERE fingerprint=?", (fingerprint,)).fetchone()
    dimensions = model[0] if model else None
    # The staging transaction writes only the connection's disk-backed TEMP database.
    # Neither slow inference nor a failure halfway through a film locks out another library.
    with db:
        db.execute("DELETE FROM staged_vectors")
        for start, end in _windows(duration_ms):
            if _signature(_stat(source)) != file_sig:
                raise CatalogError("素材在编码期间发生变化")
            unit = _encode(encoder, "encode_clip", source, start, end)
            if dimensions is None:
                dimensions = len(unit)
            if len(unit) != dimensions:
                raise ModelError("同一模型指纹产生了不同维数的向量")
            data = struct.pack(f"<{dimensions}f", *unit)
            clip_id = _id(asset_id, revision, "window", start, end)
            db.execute("INSERT INTO staged_vectors VALUES (?,?)", (clip_id, data))
    if _signature(_stat(source)) != file_sig:
        raise CatalogError("素材在编码期间发生变化")
    with _publication(db, library_id, token):
        db.execute("INSERT OR IGNORE INTO models VALUES (?,?)", (fingerprint, dimensions))
        actual = db.execute("SELECT dimensions FROM models WHERE fingerprint=?", (fingerprint,)).fetchone()
        if dimensions != actual[0]:
            raise ModelError("不同素材的模型向量维数不一致")
        db.execute("INSERT OR REPLACE INTO vectors SELECT clip_id, ?, embedding FROM staged_vectors", (fingerprint,))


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


def _add_semantic_hits(db, fingerprint, unit):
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
    db.execute("""INSERT INTO hits(clip_id,asset_id,kind,start_ms,end_ms,similarity)
                  SELECT c.id,a.id,c.kind,c.start_ms,c.end_ms,cosine(v.embedding)
                  FROM assets a JOIN clips c ON c.asset_id=a.id JOIN vectors v ON v.clip_id=c.id
                  WHERE a.library_id IN (SELECT id FROM scope) AND v.fingerprint=?
                  ON CONFLICT(clip_id) DO UPDATE SET similarity=excluded.similarity""", (fingerprint,))
    db.execute("DELETE FROM hits WHERE lex=0 AND similarity<=0")
    # Add semantic support to the exact cue interval. The 16 s bound keeps each range probe local.
    db.execute("CREATE INDEX temp.hit_time ON hits(asset_id,kind,start_ms)")
    db.execute("""UPDATE hits AS cue SET similarity=(
                  SELECT max(w.similarity) FROM hits w WHERE w.asset_id=cue.asset_id AND w.kind='window'
                  AND w.start_ms>cue.start_ms-16000 AND w.start_ms<cue.end_ms AND w.end_ms>cue.start_ms
                  ) WHERE cue.kind='subtitle'""")


def _ranked_rows(db, query, model_query):
    db.create_function("lexical", 1, _lexical_scorer(query), deterministic=True)
    db.execute("""CREATE TEMP TABLE hits (
               clip_id TEXT PRIMARY KEY, asset_id TEXT, kind TEXT, start_ms INTEGER, end_ms INTEGER,
               lex REAL NOT NULL DEFAULT 0, similarity REAL)""")
    db.execute("""INSERT INTO hits(clip_id,asset_id,kind,start_ms,end_ms,lex)
                  SELECT * FROM (
                    SELECT c.id,a.id,c.kind,c.start_ms,c.end_ms,
                           lexical(CASE WHEN c.kind='subtitle' THEN c.evidence ELSE a.title END) AS score
                    FROM assets a JOIN clips c ON c.asset_id=a.id
                    WHERE a.library_id IN (SELECT id FROM scope) AND (c.kind='subtitle' OR c.start_ms=0)
                  ) WHERE score>0""")
    if model_query:
        _add_semantic_hits(db, *model_query)
    # Exact lexical hits outrank a lone visual match. Supporting windows add to the cue's rank.
    return db.execute("SELECT h.lex, h.similarity, clip.* FROM hits h JOIN (" + _RESULT + """
                      ) clip ON clip.id=h.clip_id
                      ORDER BY h.lex + 0.9 * CASE WHEN h.lex>0 THEN max(0,coalesce(h.similarity,0))
                                                 ELSE h.similarity END DESC,
                               h.lex DESC, clip.kind='subtitle' DESC, clip.title, clip.start_ms, clip.id""")


def _result(row):
    result = {key: row[key] for key in ("id", "library_id", "asset_id", "revision", "title", "start_ms",
                                        "end_ms", "duration_ms", "evidence", "kind")}
    result["play_start_ms"] = max(0, row["start_ms"] - 3000)
    return result


def _overlaps(start, end, selected):
    return any(2 * (min(end, right) - max(start, left)) >= min(end - start, right - left)
               for left, right in selected)


class Catalog:
    def __init__(self, data_dir: Path):
        directory = Path(data_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self._database = directory / "catalog.sqlite3"
        with _lock_for(self._database), closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self._database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=FILE")
        return db

    def add_library(self, path: str) -> dict:
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise ValueError("请输入有效的片库目录")
        root = Path(os.path.abspath(os.path.expanduser(path)))
        info = _root_info(root)
        if info is None:
            raise ValueError("片库必须是可访问且不含符号链接的目录")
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

    def libraries(self) -> list[dict]:
        with closing(self._connect()) as db:
            rows = [dict(row) for row in db.execute(_LIBRARY + " ORDER BY l.name,l.path")]
        for row in rows:
            if _root_info(Path(row["path"])) is None:
                row["status"] = "offline"
            elif _lock_for(self._database, row["id"]).locked():
                row["status"] = "scanning"
        return rows

    def scan(self, library_id: str, encoder=None) -> dict:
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
            db.executescript("""CREATE TEMP TABLE seen (id TEXT PRIMARY KEY);
                              CREATE TEMP TABLE staged_clips AS SELECT * FROM clips WHERE 0;
                              CREATE UNIQUE INDEX temp.staged_id ON staged_clips(id);
                              CREATE TEMP TABLE staged_vectors (clip_id TEXT PRIMARY KEY, embedding BLOB NOT NULL);""")
            initial = _root_info(root)
            error, error_count, complete = None, 0, False
            if initial is not None and row['root_key'] != _root_key(initial):
                # A replaced mount must never inherit the previous library's grants.
                initial = None
            if initial is not None:
                try:
                    for source, sidecars in _walk(root):
                        if _root_key(_stat(root, directory=True)) != _root_key(initial):
                            raise OSError("片库根目录在扫描期间发生变化")
                        try:
                            _index_file(db, library_id, token, root, source, sidecars, encoder)
                        except _Superseded:
                            raise
                        except (OSError, CatalogError) as exc:
                            error = error or exc
                            error_count += 1
                    complete = True
                except _Superseded:
                    raise
                except OSError as exc:
                    error = error or exc
                    error_count += 1
            current = _root_info(root)
            online = initial and current and _root_key(current) == _root_key(initial)
            # A disconnected mount can leave an empty directory at the same pathname.
            if online and row["root_key"] != _root_key(current) and not db.execute("SELECT 1 FROM seen LIMIT 1").fetchone():
                if db.execute("SELECT 1 FROM assets WHERE library_id=? LIMIT 1", (library_id,)).fetchone():
                    online = False
            status = "offline" if not online else "error" if error else "ready"
            with _publication(db, library_id, token, require_root=bool(online)):
                if online and complete:
                    db.execute("DELETE FROM assets WHERE library_id=? AND id NOT IN (SELECT id FROM seen)", (library_id,))
                db.execute("UPDATE libraries SET status=?, scan_token=NULL, root_key=coalesce(?,root_key) WHERE id=?",
                           (status, _root_key(current) if online else None, library_id))
            if status == "error":
                failure_type = ModelError if isinstance(error, ModelError) else CatalogError
                raise failure_type(f"扫描有 {error_count} 项失败。{error}") from error
            return dict(db.execute(_LIBRARY + " WHERE l.id=?", (library_id,)).fetchone())

    def search(self, query: str, library_ids: list[str], limit: int, encoder=None) -> list[dict]:
        if not isinstance(query, str) or not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("查询须为文本，条数须为非负整数")
        if not isinstance(library_ids, (list, tuple)) or not all(isinstance(i, str) for i in library_ids):
            raise ValueError("请按 ID 列表指定片库")
        if not limit or not library_ids:
            return []
        query = query.strip()
        model_query = None
        if query and encoder is not None:
            model_query = _fingerprint(encoder), _encode(encoder, "encode_query", query)
        with closing(self._connect()) as db:
            # Hold one read snapshot across selecting scope, ranking and resolving candidate metadata.
            db.execute("BEGIN")
            db.execute("CREATE TEMP TABLE scope (id TEXT PRIMARY KEY)")
            for library_id in dict.fromkeys(library_ids):
                lib = db.execute("SELECT path,status FROM libraries WHERE id=?", (library_id,)).fetchone()
                if lib is None:
                    raise KeyError(library_id)
                root_info = _root_info(Path(lib['path']))
                if lib['status'] != 'offline' and root_info is not None:
                    stored = db.execute('SELECT root_key FROM libraries WHERE id=?', (library_id,)).fetchone()
                    if stored and stored['root_key'] == _root_key(root_info):
                        db.execute('INSERT INTO scope VALUES (?)', (library_id,))
            if query:
                rows = _ranked_rows(db, query, model_query)
            else:
                rows = db.execute(_RESULT + """ WHERE a.library_id IN (SELECT id FROM scope)
                                  AND c.kind='window' AND c.start_ms=0 ORDER BY a.title,a.id""")
            results, selected, valid = [], {}, {}
            for row in rows:
                aid = row["asset_id"]
                if aid not in valid:
                    try:
                        _current_path(row)
                        valid[aid] = True
                    except FileNotFoundError:
                        valid[aid] = False
                if not valid[aid] or _overlaps(row["start_ms"], row["end_ms"], selected.get(aid, ())):
                    continue
                result = _result(row)
                if query and result["kind"] == "window":
                    if row["lex"]:
                        result.update(kind="title", evidence="片名命中「" + row["title"] + "」")
                    else:
                        result.update(kind="semantic", evidence=f"视频窗口与查询的余弦相似度 {row['similarity']:.3f}")
                results.append(result)
                selected.setdefault(aid, []).append((row["start_ms"], row["end_ms"]))
                if len(results) == limit:
                    break
            return results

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
