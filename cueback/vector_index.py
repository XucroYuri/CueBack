"""Optional USearch candidate retrieval over the catalog's vector table.

The kernel is deliberately separate from :mod:`cueback.catalog`. It reads an
SQLite snapshot without writing to it, builds one approximate index per
library/model pair, and returns window candidates for the existing catalog
ranker. Any unsupported, stale, corrupt, or failed accelerated path can defer
to ``Catalog.search`` for the established exact behavior.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from .catalog import _current_path, _encode, _fingerprint, _root_info, _root_key


__all__ = [
    "INDEX_VERSION",
    "IndexInfo",
    "LiveCandidates",
    "SearchOutcome",
    "VectorCandidate",
    "VectorIndex",
    "VectorIndexError",
    "clear_process_cache",
    "default_cache_dir",
]


INDEX_VERSION = 1
_CACHE_FORMAT = 1
_METRIC = "cos"
_DTYPE = "f32"
_CONNECTIVITY = 64
_EXPANSION_ADD = 512
_EXPANSION_SEARCH = 512
_MAX_POINTER_BYTES = 64 * 1024
_MAX_MANIFEST_BYTES = 128 * 1024 * 1024
_CACHE_DIR_ENV = "CUEBACK_VECTOR_INDEX_DIR"
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_LOADED: dict[tuple[str, str, str, str], "_LoadedIndex"] = {}
_LOADED_GUARD = threading.Lock()


class VectorIndexError(RuntimeError):
    """The optional accelerator did not produce a safe, current candidate set."""


class _SourceChanged(VectorIndexError):
    pass


@dataclass(frozen=True)
class VectorCandidate:
    """One approximate window hit. Final ranking remains the catalog's job."""

    clip_id: str
    library_id: str
    asset_id: str
    revision: str
    start_ms: int
    end_ms: int
    similarity: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.clip_id,
            "library_id": self.library_id,
            "asset_id": self.asset_id,
            "revision": self.revision,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "similarity": self.similarity,
        }


@dataclass(frozen=True)
class SearchOutcome:
    """Accelerated candidates, or the exact catalog answer used as fallback."""

    backend: str
    candidates: tuple[VectorCandidate, ...] = ()
    catalog_results: tuple[dict[str, Any], ...] = ()
    fallback_reason: str | None = None

    @property
    def exact(self) -> bool:
        return self.backend == "catalog"


@dataclass(frozen=True)
class IndexInfo:
    library_id: str
    backend: str
    vector_count: int
    dimensions: int | None
    cache_hit: bool
    data_digest: str | None
    elapsed_ms: float
    reason: str | None = None


@dataclass(frozen=True)
class _Backend:
    Index: Any
    numpy: Any
    version: str


@dataclass(frozen=True)
class _Library:
    id: str
    path: str
    status: str
    root_key: str | None
    eligible: bool


@dataclass(frozen=True)
class _SourceRecord:
    clip_id: str
    asset_id: str
    revision: str
    file_sig: str
    title: str
    relpath: str
    subtitle_sig: str
    duration_ms: int
    start_ms: int
    end_ms: int
    evidence: str
    byte_length: int
    vector_sha256: str | None = None
    blob: bytes | None = None


@dataclass(frozen=True)
class _LibraryState:
    library: _Library
    dimensions: int | None
    records: tuple[_SourceRecord, ...]
    shape_digest: str


@dataclass(frozen=True)
class _CachedIndex:
    generation: str
    generation_dir: Path
    manifest_path: Path
    index_path: Path
    manifest: dict[str, Any]


@dataclass
class _LoadedIndex:
    index: Any
    lock: threading.Lock


def default_cache_dir() -> Path:
    """Return a user-cache location, never a repository-relative directory."""

    override = os.environ.get(_CACHE_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base).expanduser() / "CueBack" / "vector-index"
        return Path.home() / "AppData" / "Local" / "CueBack" / "vector-index"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "CueBack" / "vector-index"
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".cache") / "cueback" / "vector-index"


def _canonical(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _path_signature(path: Path) -> list[int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _source_signature(database: Path) -> dict[str, list[int] | None]:
    # Include WAL because catalog connections normally leave recent commits there.
    return {
        "database": _path_signature(database),
        "wal": _path_signature(Path(str(database) + "-wal")),
    }


def _index_parameters() -> dict[str, Any]:
    return {
        "metric": _METRIC,
        "dtype": _DTYPE,
        "connectivity": _CONNECTIVITY,
        "expansion_add": _EXPANSION_ADD,
        "expansion_search": _EXPANSION_SEARCH,
    }


def _read_json(path: Path, limit: int) -> Any:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise VectorIndexError("索引缓存文件无效")
    with path.open("rb") as stream:
        return json.loads(stream.read())


def _ensure_private_directory(path: Path) -> None:
    if path.is_symlink():
        raise VectorIndexError("向量索引缓存目录不能是符号链接")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _write_json_atomic(path: Path, payload: Any) -> None:
    _ensure_private_directory(path.parent)
    data = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _thread_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _file_lock(path: Path):
    """Serialize writers with an OS lock, plus a process-local thread lock."""

    _ensure_private_directory(path.parent)
    with _thread_lock(path):
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@contextmanager
def _read_snapshot(database: Path):
    """Open one consistent, query-only SQLite snapshot."""

    uri = database.resolve().as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise VectorIndexError(f"无法只读打开目录数据库：{exc}") from exc
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def _load_backend() -> tuple[_Backend | None, str | None]:
    try:
        import numpy
        import usearch
        from usearch.index import Index
    except Exception as exc:
        return None, f"USearch 不可用：{type(exc).__name__}: {exc}"
    version = str(getattr(usearch, "__version__", "unknown"))
    return _Backend(Index=Index, numpy=numpy, version=version), None


def _scope(requested: Iterable[str], allowed: Iterable[str]) -> tuple[tuple[str, ...], frozenset[str]]:
    if not isinstance(requested, (list, tuple)) or not all(isinstance(item, str) for item in requested):
        raise ValueError("请按 ID 列表指定片库")
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Iterable):
        raise ValueError("allowed_library_ids 必须是具体片库 ID 的集合")
    allowed_set = frozenset(allowed)
    if not all(isinstance(item, str) for item in allowed_set):
        raise ValueError("allowed_library_ids 只能包含字符串 ID")
    if not set(requested).issubset(allowed_set):
        raise PermissionError("请求的片库不在用户授权范围内")
    return tuple(dict.fromkeys(requested)), allowed_set


def _libraries(db: sqlite3.Connection, library_ids: Iterable[str]) -> tuple[_Library, ...]:
    result = []
    for library_id in library_ids:
        row = db.execute(
            "SELECT id,path,status,root_key FROM libraries WHERE id=?",
            (library_id,),
        ).fetchone()
        if row is None:
            raise KeyError(library_id)
        eligible = False
        if row["status"] != "offline":
            info = _root_info(Path(row["path"]))
            eligible = bool(info is not None and row["root_key"] == _root_key(info))
        result.append(_Library(row["id"], row["path"], row["status"], row["root_key"], eligible))
    return tuple(result)


def _library_payload(library: _Library) -> dict[str, Any]:
    return {
        "id": library.id,
        "path": library.path,
        "status": library.status,
        "root_key": library.root_key,
        "eligible": library.eligible,
    }


def _record_shape(record: _SourceRecord) -> list[Any]:
    return [
        record.clip_id,
        record.asset_id,
        record.revision,
        record.file_sig,
        record.title,
        record.relpath,
        record.subtitle_sig,
        record.duration_ms,
        record.start_ms,
        record.end_ms,
        record.evidence,
        record.byte_length,
    ]


def _shape_digest(library: _Library, fingerprint: str, dimensions: int | None,
                  records: tuple[_SourceRecord, ...]) -> str:
    return _digest({
        "cache_format": _CACHE_FORMAT,
        "index_version": INDEX_VERSION,
        "model_fingerprint": fingerprint,
        "library": _library_payload(library),
        "dimensions": dimensions,
        "records": [_record_shape(record) for record in records],
    })


def _read_library_state(db: sqlite3.Connection, library: _Library, fingerprint: str,
                        *, with_vectors: bool) -> _LibraryState:
    if not library.eligible:
        return _LibraryState(library, None, (), _shape_digest(library, fingerprint, None, ()))

    model = db.execute(
        "SELECT dimensions FROM models WHERE fingerprint=?",
        (fingerprint,),
    ).fetchone()
    dimensions = int(model["dimensions"]) if model is not None else None
    blob_column = "v.embedding" if with_vectors else "NULL AS embedding"
    rows = db.execute(
        f"""SELECT c.id AS clip_id, c.start_ms, c.end_ms, c.evidence,
                   a.id AS asset_id, a.revision, a.file_sig, a.title, a.relpath,
                   a.subtitle_sig, a.duration_ms, length(v.embedding) AS byte_length,
                   {blob_column}
            FROM assets a
            JOIN clips c ON c.asset_id=a.id
            JOIN vectors v ON v.clip_id=c.id
            WHERE a.library_id=? AND v.fingerprint=? AND c.kind='window'
            ORDER BY c.id""",
        (library.id, fingerprint),
    )
    records = []
    for row in rows:
        byte_length = int(row["byte_length"])
        if byte_length % 4:
            raise VectorIndexError("片库向量字节长度无效")
        record_dimensions = byte_length // 4
        if dimensions is None:
            dimensions = record_dimensions
        if record_dimensions != dimensions:
            raise VectorIndexError("同指纹向量维数不一致")
        blob = bytes(row["embedding"]) if with_vectors else None
        vector_digest = hashlib.sha256(blob).hexdigest() if blob is not None else None
        records.append(_SourceRecord(
            clip_id=row["clip_id"],
            asset_id=row["asset_id"],
            revision=row["revision"],
            file_sig=row["file_sig"],
            title=row["title"],
            relpath=row["relpath"],
            subtitle_sig=row["subtitle_sig"],
            duration_ms=int(row["duration_ms"]),
            start_ms=int(row["start_ms"]),
            end_ms=int(row["end_ms"]),
            evidence=row["evidence"],
            byte_length=byte_length,
            vector_sha256=vector_digest,
            blob=blob,
        ))
    frozen = tuple(records)
    return _LibraryState(
        library=library,
        dimensions=dimensions,
        records=frozen,
        shape_digest=_shape_digest(library, fingerprint, dimensions, frozen),
    )


def _cache_key(library_id: str, fingerprint: str) -> str:
    return hashlib.sha256(f"{library_id}\0{fingerprint}".encode("utf-8")).hexdigest()


def _generation_name(library_id: str, fingerprint: str, data_digest: str) -> str:
    return hashlib.sha256(f"{library_id}\0{fingerprint}\0{data_digest}".encode("utf-8")).hexdigest()


def _data_digest(state: _LibraryState) -> str:
    if any(record.vector_sha256 is None for record in state.records):
        raise VectorIndexError("构建索引时缺少向量内容")
    return _digest({
        "shape_digest": state.shape_digest,
        "vectors": [[record.clip_id, record.vector_sha256] for record in state.records],
    })


def _pointer_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / "current" / f"{key}.json"


def _manifest_for(cache_dir: Path, key: str, library: _Library, fingerprint: str,
                  backend_version: str) -> _CachedIndex | None:
    try:
        pointer = _read_json(_pointer_path(cache_dir, key), _MAX_POINTER_BYTES)
        if not isinstance(pointer, dict):
            return None
        if pointer.get("format") != _CACHE_FORMAT:
            return None
        if (pointer.get("library_id") != library.id
                or pointer.get("model_fingerprint") != fingerprint):
            return None
        generation = pointer.get("generation")
        if not isinstance(generation, str) or len(generation) != 64:
            return None
        if any(character not in "0123456789abcdef" for character in generation):
            return None
        generation_dir = cache_dir / "generations" / generation
        if generation_dir.is_symlink() or not generation_dir.is_dir():
            return None
        manifest_path = generation_dir / "manifest.json"
        manifest = _read_json(manifest_path, _MAX_MANIFEST_BYTES)
        if not isinstance(manifest, dict):
            return None
        count = manifest.get("count")
        dimensions = manifest.get("dimensions")
        records = manifest.get("records")
        if (manifest.get("cache_format") != _CACHE_FORMAT
                or manifest.get("index_version") != INDEX_VERSION
                or manifest.get("model_fingerprint") != fingerprint
                or manifest.get("library_id") != library.id
                or manifest.get("backend") != "usearch"
                or manifest.get("backend_version") != backend_version
                or manifest.get("parameters") != _index_parameters()
                or type(count) is not int or count < 1
                or type(dimensions) is not int or dimensions < 1
                or not isinstance(records, list) or len(records) != count
                or not isinstance(manifest.get("index_sha256"), str)
                or not isinstance(manifest.get("library"), dict)
                or not isinstance(manifest.get("source_signature"), dict)
                or manifest.get("shape_digest") != pointer.get("shape_digest")
                or manifest.get("data_digest") != pointer.get("data_digest")):
            return None
        index_name = manifest.get("index_file")
        if index_name != "index.usearch":
            return None
        index_path = generation_dir / index_name
        if index_path.is_symlink() or not index_path.is_file():
            return None
        return _CachedIndex(generation, generation_dir, manifest_path, index_path, manifest)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _publish(cache_dir: Path, key: str, library: _Library, fingerprint: str,
             state: _LibraryState, manifest: dict[str, Any], temporary: Path) -> _CachedIndex:
    generation = str(manifest["generation"])
    destination = cache_dir / "generations" / generation
    if destination.is_symlink():
        destination.unlink()
    if destination.exists():
        existing = _manifest_for(cache_dir, key, library, fingerprint, str(manifest["backend_version"]))
        if existing is not None and existing.manifest.get("data_digest") == manifest["data_digest"]:
            _remove_tree(temporary)
        else:
            _remove_tree(destination)
            os.rename(temporary, destination)
    else:
        os.rename(temporary, destination)
    _fsync_directory(destination.parent)
    manifest_path = destination / "manifest.json"
    _write_json_atomic(manifest_path, manifest)
    _fsync_directory(destination)
    pointer = {
        "format": _CACHE_FORMAT,
        "generation": generation,
        "shape_digest": state.shape_digest,
        "data_digest": manifest["data_digest"],
        "library_id": library.id,
        "model_fingerprint": fingerprint,
    }
    _write_json_atomic(_pointer_path(cache_dir, key), pointer)
    return _CachedIndex(generation, destination, manifest_path, destination / "index.usearch", manifest)


def _remove_tree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            _remove_tree(child)
        else:
            child.unlink()
    path.rmdir()


def _build_manifest(state: _LibraryState, fingerprint: str, backend: _Backend,
                    index_sha256: str, generation: str,
                    source_signature: dict[str, list[int] | None]) -> dict[str, Any]:
    if state.dimensions is None:
        raise VectorIndexError("没有可建索引的向量")
    data_digest = _data_digest(state)
    records = []
    for key, record in enumerate(state.records):
        records.append({
            "key": key,
            "clip_id": record.clip_id,
            "asset_id": record.asset_id,
            "revision": record.revision,
            "file_sig": record.file_sig,
            "start_ms": record.start_ms,
            "end_ms": record.end_ms,
            "vector_sha256": record.vector_sha256,
        })
    return {
        "cache_format": _CACHE_FORMAT,
        "index_version": INDEX_VERSION,
        "backend": "usearch",
        "backend_version": backend.version,
        "metric": _METRIC,
        "dtype": _DTYPE,
        "parameters": _index_parameters(),
        "library_id": state.library.id,
        "library": _library_payload(state.library),
        "model_fingerprint": fingerprint,
        "dimensions": state.dimensions,
        "count": len(records),
        "source_signature": source_signature,
        "shape_digest": state.shape_digest,
        "data_digest": data_digest,
        "generation": generation,
        "index_file": "index.usearch",
        "index_sha256": index_sha256,
        "records": records,
    }


def _write_index(database: Path, cache_dir: Path, library: _Library, fingerprint: str,
                 state: _LibraryState, backend: _Backend,
                 source_signature: dict[str, list[int] | None]) -> _CachedIndex:
    if state.dimensions is None or not state.records:
        raise VectorIndexError("没有可建索引的向量")
    data_digest = _data_digest(state)
    generation = _generation_name(library.id, fingerprint, data_digest)
    generations = cache_dir / "generations"
    _ensure_private_directory(generations)
    temporary = Path(tempfile.mkdtemp(prefix=".tmp-", dir=generations))
    try:
        if os.name != "nt":
            os.chmod(temporary, 0o700)
        index_path = temporary / "index.usearch"
        index = backend.Index(
            ndim=state.dimensions,
            metric=_METRIC,
            dtype=_DTYPE,
            connectivity=_CONNECTIVITY,
            expansion_add=_EXPANSION_ADD,
            expansion_search=_EXPANSION_SEARCH,
        )
        matrix = backend.numpy.empty((len(state.records), state.dimensions), dtype=backend.numpy.float32)
        for row, record in enumerate(state.records):
            if record.blob is None or len(record.blob) != state.dimensions * 4:
                raise VectorIndexError("向量快照不完整")
            vector = backend.numpy.frombuffer(record.blob, dtype="<f4")
            if not backend.numpy.all(backend.numpy.isfinite(vector)):
                raise VectorIndexError("向量含非有限数值")
            matrix[row] = vector
        keys = backend.numpy.arange(len(state.records), dtype=backend.numpy.uint64)
        index.add(keys, matrix, threads=0)
        if len(index) != len(state.records):
            raise VectorIndexError("USearch 写入数量不一致")
        index.save(index_path)
        with index_path.open("rb") as stream:
            os.fsync(stream.fileno())
        index_sha256 = _file_digest(index_path)
        manifest = _build_manifest(
            state, fingerprint, backend, index_sha256, generation, source_signature,
        )
        manifest["generation"] = generation
        _write_json_atomic(temporary / "manifest.json", manifest)
        if _source_signature(database) != source_signature:
            raise _SourceChanged("片库在建索引期间发生变化")
        return _publish(cache_dir, _cache_key(library.id, fingerprint), library, fingerprint,
                        state, manifest, temporary)
    finally:
        if temporary.exists():
            _remove_tree(temporary)


def _load_index(cached: _CachedIndex, backend: _Backend) -> _LoadedIndex:
    manifest = cached.manifest
    key = (
        str(cached.index_path.resolve()),
        str(manifest["index_sha256"]),
        backend.version,
        _digest(_index_parameters()),
    )
    with _LOADED_GUARD:
        loaded = _LOADED.get(key)
    if loaded is not None:
        return loaded
    if _file_digest(cached.index_path) != manifest["index_sha256"]:
        raise VectorIndexError("USearch 索引完整性校验失败")
    index = backend.Index.restore(
        cached.index_path,
        view=False,
        expansion_add=_EXPANSION_ADD,
        expansion_search=_EXPANSION_SEARCH,
    )
    if index is None or len(index) != int(manifest["count"]):
        raise VectorIndexError("USearch 索引载入失败")
    loaded = _LoadedIndex(index=index, lock=threading.Lock())
    with _LOADED_GUARD:
        loaded = _LOADED.setdefault(key, loaded)
    return loaded


def clear_process_cache() -> None:
    """Drop restored indexes from this process; useful for cold-load benchmarks."""

    with _LOADED_GUARD:
        _LOADED.clear()


class VectorIndex:
    """Small, optional acceleration boundary for the existing catalog search."""

    def __init__(self, database: str | Path, cache_dir: str | Path | None = None,
                 *, exact_search: Callable[[str, list[str], int, Any], list[dict[str, Any]]] | None = None):
        self._database = Path(database).expanduser().resolve()
        self._cache_dir = Path(cache_dir).expanduser().resolve() if cache_dir is not None else default_cache_dir()
        self._exact_search = exact_search

    @classmethod
    def from_catalog(cls, catalog: Any, cache_dir: str | Path | None = None) -> "VectorIndex":
        database = getattr(catalog, "database_path", None) or getattr(catalog, "_database", None)
        if database is None:
            raise TypeError("catalog 未暴露目录数据库路径")
        return cls(database, cache_dir, exact_search=catalog.search)

    def backend_status(self) -> dict[str, Any]:
        backend, reason = _load_backend()
        return {
            "backend": "usearch" if backend is not None else "catalog",
            "version": backend.version if backend is not None else None,
            "reason": reason,
        }

    def refresh(self, library_ids: Iterable[str], encoder: Any, *,
                allowed_library_ids: Iterable[str], force: bool = False) -> tuple[IndexInfo, ...]:
        scope, _ = _scope(library_ids, allowed_library_ids)
        if encoder is None:
            raise ValueError("refresh 需要编码器")
        backend, reason = _load_backend()
        if backend is None:
            return tuple(IndexInfo(item, "catalog", 0, None, False, None, 0.0, reason) for item in scope)
        fingerprint = _fingerprint(encoder)
        return tuple(self._refresh_one(library_id, fingerprint, backend, force) for library_id in scope)

    def _refresh_one(self, library_id: str, fingerprint: str, backend: _Backend,
                     force: bool) -> IndexInfo:
        started = time.perf_counter()
        key = _cache_key(library_id, fingerprint)
        lock_path = self._cache_dir / "locks" / f"{key}.lock"
        _ensure_private_directory(self._cache_dir)
        with _file_lock(lock_path):
            for attempt in range(2):
                signature = _source_signature(self._database)
                hot = None
                no_index = None
                with _read_snapshot(self._database) as db:
                    library, = _libraries(db, (library_id,))
                    cached = _manifest_for(self._cache_dir, key, library, fingerprint, backend.version)
                    if (not force and cached is not None
                            and cached.manifest.get("source_signature") == signature
                            and cached.manifest.get("library") == _library_payload(library)
                            and _file_digest(cached.index_path) == cached.manifest.get("index_sha256")):
                        hot = IndexInfo(
                            library_id, "usearch", int(cached.manifest["count"]),
                            int(cached.manifest["dimensions"]), True,
                            cached.manifest.get("data_digest"),
                            (time.perf_counter() - started) * 1000,
                        )
                    else:
                        state = _read_library_state(db, library, fingerprint, with_vectors=False)
                        if not library.eligible or not state.records:
                            no_index = IndexInfo(
                                library_id, "usearch", len(state.records), state.dimensions,
                                False, None, (time.perf_counter() - started) * 1000,
                                "片库离线或没有该模型指纹的窗口向量",
                            )
                        else:
                            with_vectors = _read_library_state(
                                db, library, fingerprint, with_vectors=True,
                            )
                if _source_signature(self._database) != signature:
                    continue
                if hot is not None:
                    return hot
                if no_index is not None:
                    try:
                        _pointer_path(self._cache_dir, key).unlink()
                    except FileNotFoundError:
                        pass
                    return no_index
                if with_vectors.shape_digest != state.shape_digest:
                    continue
                try:
                    cached = _write_index(
                        self._database, self._cache_dir, library, fingerprint,
                        with_vectors, backend, signature,
                    )
                except _SourceChanged:
                    if attempt == 0:
                        continue
                    raise
                return IndexInfo(
                    library_id, "usearch", len(with_vectors.records), with_vectors.dimensions,
                    False, cached.manifest.get("data_digest"),
                    (time.perf_counter() - started) * 1000,
                )
        raise VectorIndexError("片库在建索引期间持续变化")

    def search(self, query: str, library_ids: Iterable[str], limit: int, encoder: Any, *,
               allowed_library_ids: Iterable[str], fallback: bool = True) -> SearchOutcome:
        if not isinstance(query, str) or not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("查询须为文本，条数须为非负整数")
        scope, _ = _scope(library_ids, allowed_library_ids)
        if not limit or not scope:
            return SearchOutcome("catalog", catalog_results=())
        if not query.strip() or encoder is None:
            return self._exact(query, list(scope), limit, encoder, "非语义查询")

        try:
            fingerprint = _fingerprint(encoder)
            unit = _encode(encoder, "encode_query", query)
            candidates = self._search_accelerated(scope, fingerprint, unit, limit)
            return SearchOutcome("usearch", candidates=candidates)
        except Exception as exc:
            if not fallback:
                if isinstance(exc, (KeyError, PermissionError, ValueError)):
                    raise
                raise VectorIndexError(str(exc)) from exc
            return self._exact(query, list(scope), limit, encoder, f"{type(exc).__name__}: {exc}")

    def _exact(self, query: str, library_ids: list[str], limit: int, encoder: Any,
               reason: str) -> SearchOutcome:
        if self._exact_search is None:
            raise VectorIndexError(f"{reason}；未提供 catalog 精确检索回退")
        results = self._exact_search(query, library_ids, limit, encoder)
        return SearchOutcome(
            "catalog",
            catalog_results=tuple(dict(item) for item in results),
            fallback_reason=reason,
        )

    def _search_accelerated(self, library_ids: tuple[str, ...], fingerprint: str,
                            unit: tuple[float, ...], limit: int) -> tuple[VectorCandidate, ...]:
        backend, reason = _load_backend()
        if backend is None:
            raise VectorIndexError(reason or "USearch 不可用")

        for attempt in range(2):
            signature = _source_signature(self._database)
            cached: dict[str, _CachedIndex | None] = {}
            missing: list[str] = []
            with _read_snapshot(self._database) as db:
                libraries = _libraries(db, library_ids)
                for library in libraries:
                    if not library.eligible:
                        cached[library.id] = None
                        continue
                    manifest = _manifest_for(
                        self._cache_dir, _cache_key(library.id, fingerprint),
                        library, fingerprint, backend.version,
                    )
                    if (manifest is not None
                            and manifest.manifest.get("source_signature") == signature
                            and manifest.manifest.get("library") == _library_payload(library)):
                        cached[library.id] = manifest
                        continue
                    state = _read_library_state(db, library, fingerprint, with_vectors=False)
                    if state.records:
                        missing.append(library.id)
                    else:
                        cached[library.id] = None
            if missing:
                for library_id in missing:
                    self._refresh_one(library_id, fingerprint, backend, False)
                continue

            by_library: dict[str, list[VectorCandidate]] = {}
            for library_id, cached_index in cached.items():
                if cached_index is None:
                    by_library[library_id] = []
                    continue
                if len(unit) != int(cached_index.manifest["dimensions"]):
                    raise VectorIndexError("查询向量与索引维数不同")
                loaded = _load_index(cached_index, backend)
                query = backend.numpy.asarray(unit, dtype=backend.numpy.float32)
                count = min(limit, int(cached_index.manifest["count"]))
                with loaded.lock:
                    matches = loaded.index.search(query, count=count, threads=0)
                records = cached_index.manifest["records"]
                candidates = []
                for key, distance in zip(matches.keys, matches.distances):
                    key = int(key)
                    if key < 0 or key >= len(records):
                        raise VectorIndexError("USearch 返回了未知键")
                    record = records[key]
                    similarity = max(-1.0, min(1.0, 1.0 - float(distance)))
                    candidates.append(VectorCandidate(
                        clip_id=record["clip_id"],
                        library_id=library_id,
                        asset_id=record["asset_id"],
                        revision=record["revision"],
                        start_ms=int(record["start_ms"]),
                        end_ms=int(record["end_ms"]),
                        similarity=similarity,
                    ))
                by_library[library_id] = candidates

            merged = sorted(
                (candidate for candidates in by_library.values() for candidate in candidates),
                key=lambda candidate: (-candidate.similarity, candidate.library_id, candidate.clip_id),
            )[:limit]
            if _source_signature(self._database) != signature:
                raise VectorIndexError("查询期间片库数据发生变化")
            with _read_snapshot(self._database) as db:
                return self._validate_candidates(db, merged, cached, fingerprint)
        raise VectorIndexError("索引在建好前持续失效")

    def _validate_candidates(self, db: sqlite3.Connection, candidates: list[VectorCandidate],
                             cached: dict[str, _CachedIndex | None],
                             fingerprint: str) -> tuple[VectorCandidate, ...]:
        by_library: dict[str, list[VectorCandidate]] = {}
        for candidate in candidates:
            by_library.setdefault(candidate.library_id, []).append(candidate)
        valid_files: dict[tuple[str, str], bool] = {}
        accepted = []
        for library_id, items in by_library.items():
            cached_index = cached[library_id]
            if cached_index is None:
                raise VectorIndexError("候选来自未加载索引")
            records = {record["clip_id"]: record for record in cached_index.manifest["records"]}
            placeholders = ",".join("?" for _ in items)
            rows = db.execute(
                f"""SELECT c.id AS clip_id, c.start_ms, c.end_ms, c.kind,
                           a.id AS asset_id, a.revision, a.file_sig, a.relpath, l.path AS root,
                           v.embedding
                    FROM libraries l
                    JOIN assets a ON a.library_id=l.id
                    JOIN clips c ON c.asset_id=a.id
                    JOIN vectors v ON v.clip_id=c.id
                    WHERE a.library_id=? AND v.fingerprint=? AND c.kind='window'
                      AND c.id IN ({placeholders})""",
                (library_id, fingerprint, *(item.clip_id for item in items)),
            )
            current = {row["clip_id"]: row for row in rows}
            for item in items:
                row = current.get(item.clip_id)
                manifest_record = records.get(item.clip_id)
                if row is None or manifest_record is None:
                    raise VectorIndexError("候选片段已删除或不属于当前指纹")
                if (row["asset_id"] != item.asset_id or row["revision"] != item.revision
                        or int(row["start_ms"]) != item.start_ms or int(row["end_ms"]) != item.end_ms
                        or hashlib.sha256(bytes(row["embedding"])).hexdigest() != manifest_record["vector_sha256"]):
                    raise VectorIndexError("候选片段版本已变化")
                file_key = (library_id, row["asset_id"])
                if file_key not in valid_files:
                    try:
                        _current_path(row)
                    except FileNotFoundError as exc:
                        raise VectorIndexError("候选素材已不可用") from exc
                    valid_files[file_key] = True
                accepted.append(item)
        return tuple(accepted)


_LIVE_MAX_INDEXES = 8
_LIVE_MAX_WINDOWS = 50_000
_LIVE_MAX_DIMENSIONS = 4096
_LIVE_MAX_BYTES = 256 * 1024 * 1024
_LIVE_INDEX_OVERHEAD = 16 * 1024 * 1024
_LIVE_MIN_CANDIDATES = 64
_LIVE_MAX_CANDIDATES = 1024
_LIVE_OVERSAMPLE = 8
_LIVE_BATCH = 256
_LIVE_MAX_QUEUE = 32
_LIVE_MAX_REJECTED = 32


@dataclass(frozen=True)
class _LiveGeneration:
    library: str
    library_generation: int
    revision: str
    vector_generation: int
    dimensions: int
    schema_version: int


@dataclass(frozen=True)
class _LiveObservation:
    observer: sqlite3.Connection
    signature: dict[str, list[int] | None]
    data_version: int
    generations: tuple[_LiveGeneration, ...] | None


@dataclass(frozen=True)
class _LiveIndex:
    generation: _LiveGeneration
    index: Any
    memory_bytes: int


@dataclass(frozen=True)
class _LiveJob:
    key: tuple[str, str]
    scope: tuple[str, ...]
    observation: _LiveObservation | None


def _live_generations(db: sqlite3.Connection, libraries: tuple[str, ...],
                      fingerprint: str) -> tuple[_LiveGeneration, ...] | None:
    # VACUUM can reassign clip rowids without firing the generation triggers.
    schema_version = db.execute("PRAGMA main.schema_version").fetchone()[0]
    placeholders = ",".join("?" for _ in libraries)
    rows = db.execute(f"""
        SELECT l.id, lg.generation, r.revision, vg.generation, m.dimensions
        FROM main.libraries l
        JOIN main.library_generations lg ON lg.library_id=l.id
        JOIN main.library_index_revisions r ON r.library_id=l.id
        JOIN main.vector_generations vg ON vg.library_id=l.id AND vg.fingerprint=?
        JOIN main.models m ON m.fingerprint=vg.fingerprint
        WHERE l.id IN ({placeholders}) AND l.status<>'offline' AND l.scan_token IS NULL
          AND vg.missing_vectors=0 AND typeof(r.revision)='text' AND length(r.revision)=32
          AND typeof(m.dimensions)='integer' AND m.dimensions BETWEEN 1 AND ?
        ORDER BY l.id
    """, (fingerprint, *libraries, _LIVE_MAX_DIMENSIONS))
    snapshots = tuple(_LiveGeneration(*row, schema_version) for row in rows)
    return snapshots if tuple(item.library for item in snapshots) == libraries else None


def _open_live_reader(database: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    return sqlite3.connect(
        database.as_uri() + "?mode=ro&cache=private", uri=True,
        isolation_level=None, timeout=0.1, check_same_thread=check_same_thread,
    )


def _live_index_size(db: sqlite3.Connection, generation: _LiveGeneration) -> tuple[int, int]:
    size = db.execute("""
        SELECT count(*) FROM (
            SELECT 1 FROM main.assets a CROSS JOIN main.clips c
            ON c.asset_id=a.id AND c.kind='window'
            WHERE a.library_id=? LIMIT ?
        )
    """, (generation.library, _LIVE_MAX_WINDOWS + 1)).fetchone()[0]
    if size == 0 or size > _LIVE_MAX_WINDOWS:
        raise VectorIndexError("Invalid live index size")
    # Allow for vector bytes, HNSW links and USearch's native allocation blocks.
    return size, _LIVE_INDEX_OVERHEAD + size * (generation.dimensions * 4 + 1024)


def _build_live_index(db: sqlite3.Connection, library: str, fingerprint: str, dimensions: int,
                      size: int, backend: _Backend, *, stopped: threading.Event | None = None,
                      check_memory: Callable[[int], None] | None = None) -> Any:
    np = backend.numpy
    index = backend.Index(ndim=dimensions, metric=_METRIC, dtype=_DTYPE, connectivity=32,
                          expansion_add=128, expansion_search=128, enable_key_lookups=False)
    # Start with scoped assets and read only window vectors for this fingerprint.
    with closing(db.execute("""
        SELECT c.rowid, CASE WHEN typeof(v.embedding)='blob' AND length(v.embedding)=?
                             THEN v.embedding END
        FROM main.assets a
        CROSS JOIN main.clips c ON c.asset_id=a.id AND c.kind='window'
        LEFT JOIN main.vectors v ON v.clip_id=c.id AND v.fingerprint=?
        WHERE a.library_id=?
    """, (dimensions * 4, fingerprint, library))) as cursor:
        while rows := cursor.fetchmany(_LIVE_BATCH):
            if stopped is not None and stopped.is_set():
                raise VectorIndexError("Live index build was stopped")
            keys = np.empty(len(rows), dtype=np.int64)
            matrix = np.empty((len(rows), dimensions), dtype=np.float32)
            for number, (key, blob) in enumerate(rows):
                if blob is None or key == -1:  # USearch reserves the unsigned representation of -1.
                    raise VectorIndexError("Unusable window vector or rowid")
                keys[number] = key
                matrix[number] = np.frombuffer(blob, dtype="<f4")
            lengths = np.einsum("ij,ij->i", matrix, matrix)
            if not np.allclose(lengths, 1.0, rtol=1e-3, atol=0):
                raise VectorIndexError("Invalid window vector norm")
            index.add(keys.view(np.uint64), matrix, threads=1)
            if check_memory is not None:
                check_memory(int(getattr(index, "memory_usage", 0)))
    if len(index) != size:
        raise VectorIndexError("USearch did not index every window")
    return index


def _live_window_ids(db: sqlite3.Connection, library: str, fingerprint: str, index: Any,
                     query: Any, count: int, backend: _Backend) -> tuple[int, ...]:
    count = min(count, len(index))
    matches = index.search(query, count=count, threads=1)
    unsigned_keys = backend.numpy.asarray(matches.keys, dtype=backend.numpy.uint64)
    keys = tuple(int(key) for key in unsigned_keys.view(backend.numpy.int64))
    if len(keys) != count or len(set(keys)) != count:
        raise VectorIndexError("USearch returned an incomplete candidate set")
    for start in range(0, count, _LIVE_BATCH):
        batch = keys[start:start + _LIVE_BATCH]
        placeholders = ",".join("?" for _ in batch)
        valid = db.execute(f"""
            SELECT c.rowid FROM main.clips c
            CROSS JOIN main.assets a ON a.id=c.asset_id
            CROSS JOIN main.vectors v ON v.clip_id=c.id AND v.fingerprint=?
            WHERE c.rowid IN ({placeholders}) AND a.library_id=? AND c.kind='window'
        """, (fingerprint, *batch, library))
        if {row[0] for row in valid} != set(batch):
            raise VectorIndexError("USearch returned a key outside this library and model")
    return keys


class LiveCandidates:
    """Process-local USearch window candidates for an authorized catalog snapshot."""

    def __init__(self, database: Path | str, *, background: bool = False):
        self._database = Path(database).expanduser().resolve()
        self._lock = threading.Lock()
        self._observer: sqlite3.Connection | None = None
        self._signature: dict[str, list[int] | None] | None = None
        self._data_version: int | None = None
        self._indexes: OrderedDict[tuple[str, str], _LiveIndex] = OrderedDict()
        self._closed = threading.Event()
        self._executor = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="cueback-vector")
                          if background else None)
        self._jobs: OrderedDict[tuple[str, str], _LiveJob] = OrderedDict()
        self._active: _LiveJob | None = None
        self._draining = False
        self._backend_result: tuple[_Backend | None, str | None] | None = None
        self._rejected: OrderedDict[tuple[tuple[str, str], tuple[str, ...] | None], None] = OrderedDict()

    def close(self) -> None:
        with self._lock:
            self._closed.set()
            self._jobs.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            self._reset_observer()
            self._backend_result = None
            self._draining = False

    def _clear_indexes(self) -> None:
        self._indexes.clear()
        self._rejected.clear()

    def _reset_observer(self) -> None:
        self._clear_indexes()
        self._signature = None
        self._data_version = None
        if self._observer is not None:
            self._observer.close()
            self._observer = None

    def _observe(self, libraries: tuple[str, ...], fingerprint: str) -> _LiveObservation:
        signature = _source_signature(self._database)
        if signature != self._signature:
            # Discard SQLite's page cache as well as the graph after an out-of-band restore.
            self._reset_observer()
        if signature["database"] is None:
            raise VectorIndexError("Catalog database is unavailable")
        opening = self._observer is None
        if opening:
            self._observer = _open_live_reader(self._database, check_same_thread=False)
        observer = self._observer
        version = observer.execute("PRAGMA main.data_version").fetchone()[0]
        if opening and signature["wal"] is None:
            # A reader can create an empty WAL when opening an idle catalog.
            initialized = _source_signature(self._database)
            wal = initialized["wal"]
            if wal is not None and wal[2] == 0 and initialized["database"] == signature["database"]:
                signature = initialized
        if version != self._data_version:
            self._clear_indexes()
        observer.execute("BEGIN")
        try:
            generations = _live_generations(observer, libraries, fingerprint)
        finally:
            observer.execute("ROLLBACK")
        if (observer.execute("PRAGMA main.data_version").fetchone()[0] != version
                or _source_signature(self._database) != signature):
            raise _SourceChanged("Catalog changed while checking index freshness")
        self._signature = signature
        self._data_version = version
        return _LiveObservation(observer, signature, version, generations)

    def _make_room(self, scoped_keys: set[tuple[str, str]], pending: dict[tuple[str, str], _LiveIndex],
                   memory_bytes: int) -> bool:
        pinned = [entry for key, entry in self._indexes.items() if key in scoped_keys]
        used = sum(entry.memory_bytes for entry in pending.values())
        if (len(pinned) + len(pending) >= _LIVE_MAX_INDEXES
                or used + sum(entry.memory_bytes for entry in pinned) + memory_bytes > _LIVE_MAX_BYTES):
            return False
        used += sum(entry.memory_bytes for entry in self._indexes.values())
        while (len(self._indexes) + len(pending) >= _LIVE_MAX_INDEXES
               or used + memory_bytes > _LIVE_MAX_BYTES):
            evict = next(key for key in self._indexes if key not in scoped_keys)
            used -= self._indexes.pop(evict).memory_bytes
        return True

    def _observation_matches(self, observation: _LiveObservation) -> bool:
        return (self._observer is observation.observer and self._signature == observation.signature
                and self._data_version == observation.data_version)

    def _is_rejected(self, job: _LiveJob) -> bool:
        return (job.key, None) in self._rejected or (job.key, job.scope) in self._rejected

    def _reject(self, key: tuple[str, str], scope: tuple[str, ...] | None = None) -> None:
        self._rejected[key, scope] = None
        if len(self._rejected) > _LIVE_MAX_REJECTED:
            self._rejected.popitem(last=False)

    def _schedule(self, job: _LiveJob) -> None:
        key = job.key
        if key in self._indexes or self._is_rejected(job):
            return
        prior = self._jobs.get(key)
        if prior is None and self._active is not None and self._active.key == key:
            prior = self._active
        if prior is not None:
            if prior.observation is None or prior.observation == job.observation:
                return
            if job.observation is None and self._observation_matches(prior.observation):
                return
        if key not in self._jobs and len(self._jobs) >= _LIVE_MAX_QUEUE:
            return
        self._jobs[key] = job
        if not self._draining:
            try:
                self._executor.submit(self._drain)
                self._draining = True
            except RuntimeError:
                self._jobs.pop(key, None)

    def enqueue(self, library_id: str, fingerprint: str) -> None:
        """Request optional prewarming for a server-selected library and model."""
        if self._executor is None:
            return
        with self._lock:
            if self._closed.is_set() or (self._backend_result is not None and self._backend_result[0] is None):
                return
            if self._observer is not None:
                try:
                    # A scan may have changed a cached library since the last search.
                    if (_source_signature(self._database) != self._signature
                            or self._observer.execute("PRAGMA main.data_version").fetchone()[0] != self._data_version):
                        self._reset_observer()
                except (OSError, sqlite3.Error):
                    self._reset_observer()
            self._schedule(_LiveJob((library_id, fingerprint), (library_id,), None))

    def _drain(self) -> None:
        if self._backend_result is None:
            try:
                backend_result = _load_backend()
            except Exception as exc:
                backend_result = None, str(exc)
            with self._lock:
                self._backend_result = backend_result
        backend, _ = self._backend_result
        while True:
            with self._lock:
                self._active = None
                if backend is None or self._closed.is_set():
                    self._jobs.clear()
                if not self._jobs:
                    self._draining = False
                    return
                _, job = self._jobs.popitem(last=False)
                self._active = job
            try:
                self._build_job(job, backend)
            except Exception:
                # A failed read can be retried on a later request.
                continue

    def _build_job(self, job: _LiveJob, backend: _Backend) -> None:
        library, fingerprint = job.key
        with self._lock:
            if self._closed.is_set():
                return
            before = self._observe((library,), fingerprint)
            if (job.key in self._indexes or self._is_rejected(job)
                    or (job.observation is not None and before != job.observation)):
                return
            if before.generations is None:
                self._reject(job.key)
                return
            self._active = replace(job, observation=before)
        generation, = before.generations
        scoped_keys = {(scoped_library, fingerprint) for scoped_library in job.scope}

        def reserve(memory_bytes: int) -> bool:
            # The caller holds the lock. A single worker owns all graph allocations.
            if self._closed.is_set() or self._observe((library,), fingerprint) != before:
                return False
            if self._make_room(scoped_keys, {}, memory_bytes):
                return True
            self._reject(job.key, job.scope)
            return False

        try:
            with closing(_open_live_reader(self._database)) as db:
                db.execute("BEGIN")
                if _live_generations(db, (library,), fingerprint) != before.generations:
                    return
                size, estimate = _live_index_size(db, generation)
                with self._lock:
                    if not reserve(estimate):
                        return
                # Check for native growth beyond the estimate between batches.
                def check_memory(memory_bytes: int) -> None:
                    nonlocal estimate
                    if memory_bytes > estimate:
                        with self._lock:
                            if not reserve(memory_bytes):
                                raise _SourceChanged("Live index reservation cannot be extended")
                            estimate = memory_bytes

                index = _build_live_index(db, library, fingerprint, generation.dimensions,
                                          size, backend, stopped=self._closed, check_memory=check_memory)
            memory_bytes = max(estimate, int(getattr(index, "memory_usage", estimate)))
            with self._lock:
                if reserve(memory_bytes):
                    self._indexes[job.key] = _LiveIndex(generation, index, memory_bytes)
        except (OSError, sqlite3.Error, _SourceChanged):
            raise
        except Exception:
            with self._lock:
                if not self._closed.is_set() and self._observation_matches(before):
                    self._reject(job.key)

    def window_ids(self, db: sqlite3.Connection, fingerprint: str, unit: Iterable[float],
                   limit: int) -> tuple[int, ...] | None:
        """Oversample each scoped library, or return None so the caller can rank exactly."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            return None
        if limit == 0:
            return ()
        count = max(_LIVE_MIN_CANDIDATES, limit * _LIVE_OVERSAMPLE)
        if count > _LIVE_MAX_CANDIDATES or not self._lock.acquire(blocking=False):
            return None
        try:
            if self._closed.is_set() or not db.in_transaction:
                return None
            database = db.execute("PRAGMA database_list").fetchone()[2]
            if not database or Path(database).resolve() != self._database:
                return None
            libraries = tuple(row[0] for row in db.execute(
                "SELECT id FROM temp.scope ORDER BY id LIMIT ?", (_LIVE_MAX_INDEXES + 1,),
            ))
            if not libraries:
                return ()
            if len(libraries) > _LIVE_MAX_INDEXES:
                return None
            backend_result = _load_backend() if self._executor is None else self._backend_result
            backend = backend_result[0] if backend_result is not None else None
            if backend_result is not None and backend is None:
                return None
            snapshot = _live_generations(db, libraries, fingerprint)
            before = self._observe(libraries, fingerprint)
            if snapshot is None or before.generations != snapshot:
                return None

            missing = []
            for generation in snapshot:
                key = generation.library, fingerprint
                entry = self._indexes.get(key)
                if entry is not None and entry.generation != generation:
                    del self._indexes[key]
                if key not in self._indexes:
                    missing.append(generation)
            if missing and self._executor is not None:
                for generation in missing:
                    observed = replace(before, generations=(generation,))
                    self._schedule(_LiveJob((generation.library, fingerprint), libraries, observed))
                return None
            if backend is None:
                return None
            query = backend.numpy.asarray(unit, dtype=backend.numpy.float32)
            if (query.shape != (snapshot[0].dimensions,) or not backend.numpy.isfinite(query).all()
                    or not query.any()):
                return None

            scoped_keys = {(library, fingerprint) for library in libraries}
            pending: dict[tuple[str, str], _LiveIndex] = {}
            candidates = []
            for generation in snapshot:
                key = generation.library, fingerprint
                entry = self._indexes.get(key)
                if entry is None:
                    size, estimate = _live_index_size(db, generation)
                    if not self._make_room(scoped_keys, pending, estimate):
                        return None
                    index = _build_live_index(db, generation.library, fingerprint, generation.dimensions,
                                              size, backend)
                    memory_bytes = max(estimate, int(getattr(index, "memory_usage", estimate)))
                    if not self._make_room(scoped_keys, pending, memory_bytes):
                        return None
                    entry = pending[key] = _LiveIndex(generation, index, memory_bytes)
                try:
                    candidates.extend(_live_window_ids(db, generation.library, fingerprint, entry.index,
                                                       query, count, backend))
                except VectorIndexError:
                    if self._executor is None:
                        raise
                    del self._indexes[key]
                    self._reject(key)
                    return None

            # Publish only after the fresh catalog still agrees with the ranking snapshot.
            if self._observe(libraries, fingerprint) != before:
                return None
            self._indexes.update(pending)
            for library in libraries:
                self._indexes.move_to_end((library, fingerprint))
            return tuple(candidates)
        except Exception:
            self._reset_observer()
            return None
        finally:
            self._lock.release()
