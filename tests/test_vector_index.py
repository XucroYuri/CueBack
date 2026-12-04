"""Run with python -m unittest discover -s tests -p test_vector_index.py."""
from __future__ import annotations

import importlib.util
import json
import os
import pickle
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

try:
    import numpy as np
except ImportError:
    np = None

import cueback.catalog as catalog_module
import cueback.vector_index as vector_index
from cueback.catalog import Catalog, _signature, _stat


FINGERPRINT = "vector-test-v1"


class Encoder:
    def __init__(self, fingerprint=FINGERPRINT, query=(1.0, 0.0, 0.0, 0.0)):
        self.fingerprint = fingerprint
        self.query = np.asarray(query, dtype=np.float32)

    def encode_query(self, text):
        return self.query


class FakeMatches:
    def __init__(self, keys, distances):
        self.keys = np.asarray(keys, dtype=np.uint64)
        self.distances = np.asarray(distances, dtype=np.float32)


class FakeIndex:
    """Small exact stand-in for USearch's persistence/search surface."""

    add_count = 0

    def __init__(self, *, ndim=0, metric=None, dtype=None, connectivity=None,
                 expansion_add=None, expansion_search=None, multi=False,
                 path=None, view=False, enable_key_lookups=True):
        self.ndim = ndim
        self.vectors = {}

    def add(self, keys, vectors, *, copy=True, threads=0, **kwargs):
        FakeIndex.add_count += 1
        for key, vector in zip(keys, vectors):
            self.vectors[int(key)] = np.asarray(vector, dtype=np.float32).copy()
        return len(keys)

    def save(self, path, progress=None):
        Path(path).write_bytes(pickle.dumps((self.ndim, self.vectors)))

    @classmethod
    def restore(cls, path, view=False, **kwargs):
        ndim, vectors = pickle.loads(Path(path).read_bytes())
        index = cls(ndim=ndim)
        index.vectors = vectors
        return index

    def search(self, vectors, count=10, radius=float("inf"), *, threads=0, exact=False, **kwargs):
        query = np.asarray(vectors, dtype=np.float32)
        norm = float(np.linalg.norm(query))
        if norm:
            query = query / norm
        ranked = []
        for key, vector in self.vectors.items():
            value = np.asarray(vector, dtype=np.float32)
            denominator = float(np.linalg.norm(value))
            similarity = float(np.dot(query, value) / denominator) if denominator else 0.0
            ranked.append((1.0 - similarity, key))
        ranked.sort()
        selected = ranked[:min(count, len(ranked))]
        return FakeMatches([key for _, key in selected], [distance for distance, _ in selected])

    def __len__(self):
        return len(self.vectors)


def _backend():
    return vector_index._Backend(Index=FakeIndex, numpy=np, version="fake-usearch-1")


class _TestCatalog(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "root"
        self.root.mkdir()
        self.catalog = Catalog(self.base / "data")
        self.library_id = self.catalog.add_library(str(self.root))["id"]
        self.cache = self.base / "cache"
        self.encoder = Encoder()

    def add_asset(self, relpath="movie.mp4", content=b"video", *, library=None):
        root, library_id = library or (self.root, self.library_id)
        path = root / relpath
        path.write_bytes(content)
        asset_id = "asset-" + relpath.replace("/", "-")
        with closing(sqlite3.connect(self.catalog._database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                (asset_id, library_id, relpath, path.stem, "revision-1",
                 _signature(_stat(path)), "subtitle-1", 16000),
            )
        return asset_id

    def add_vectors(self, asset_id, vectors, *, fingerprint=FINGERPRINT, prefix="clip"):
        vectors = [tuple(float(value) for value in vector) for vector in vectors]
        dimensions = len(vectors[0])
        with closing(sqlite3.connect(self.catalog._database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT OR IGNORE INTO models VALUES (?,?)", (fingerprint, dimensions))
            for index, vector in enumerate(vectors):
                clip_id = f"{prefix}-{index}"
                db.execute(
                    "INSERT INTO clips VALUES (?,?,?,?,?,?)",
                    (clip_id, asset_id, "window", index * 1000, index * 1000 + 1000, "视频时间窗口"),
                )
                db.execute(
                    "INSERT INTO vectors VALUES (?,?,?)",
                    (clip_id, fingerprint, struct.pack(f"<{dimensions}f", *vector)),
                )
        return [f"{prefix}-{index}" for index in range(len(vectors))]


@unittest.skipIf(np is None, "numpy is needed by the optional USearch backend")
class VectorIndexTests(_TestCatalog):
    def test_missing_usearch_returns_exact_catalog_results(self):
        calls = []

        def exact(query, library_ids, limit, encoder):
            calls.append((query, library_ids, limit, encoder))
            return [{"id": "exact-result"}]

        index = vector_index.VectorIndex(
            self.catalog._database, self.cache, exact_search=exact,
        )
        with patch.object(vector_index, "_load_backend", return_value=(None, "missing dependency")):
            info, = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
            self.assertEqual(info.backend, "catalog")
            self.assertEqual(info.vector_count, 0)
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertTrue(outcome.exact)
        self.assertEqual(outcome.catalog_results, ({"id": "exact-result"},))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], [self.library_id])

    def test_from_catalog_uses_real_exact_search_without_usearch(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex.from_catalog(self.catalog, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(None, "missing dependency")):
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertTrue(outcome.exact)
        self.assertTrue(outcome.catalog_results)
        self.assertTrue(all(item["library_id"] == self.library_id for item in outcome.catalog_results))

    def test_acl_scope_is_rejected_before_any_fallback(self):
        other_root = self.base / "other"
        other_root.mkdir()
        other_id = self.catalog.add_library(str(other_root))["id"]
        calls = []

        def exact(*args):
            calls.append(args)
            return [{"id": "must-not-leak"}]

        index = vector_index.VectorIndex(self.catalog._database, self.cache, exact_search=exact)
        with self.assertRaises(PermissionError):
            index.search(
                "query", [other_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        with self.assertRaises(PermissionError):
            index.refresh(
                [self.library_id, other_id], self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertEqual(calls, [])

    def test_indexes_remain_partitioned_by_library(self):
        other_root = self.base / "other"
        other_root.mkdir()
        other_id = self.catalog.add_library(str(other_root))["id"]
        asset_a = self.add_asset()
        self.add_vectors(asset_a, [[1, 0, 0, 0], [0, 1, 0, 0]])
        other_path = other_root / "other.mp4"
        other_path.write_bytes(b"other")
        with closing(sqlite3.connect(self.catalog._database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                ("asset-other", other_id, "other.mp4", "other", "revision-other",
                 _signature(_stat(other_path)), "subtitle-other", 16000),
            )
            db.execute("INSERT OR IGNORE INTO models VALUES (?,?)", (FINGERPRINT, 4))
            db.execute(
                "INSERT INTO clips VALUES (?,?,?,?,?,?)",
                ("clip-other", "asset-other", "window", 0, 1000, "视频时间窗口"),
            )
            db.execute(
                "INSERT INTO vectors VALUES (?,?,?)",
                ("clip-other", FINGERPRINT, struct.pack("<4f", 1, 0, 0, 0)),
            )
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            only_a = index.search(
                "query", [self.library_id], 100, self.encoder,
                allowed_library_ids=[self.library_id, other_id],
            )
            both = index.search(
                "query", [self.library_id, other_id], 100, self.encoder,
                allowed_library_ids=[self.library_id, other_id],
            )
        self.assertEqual({item.library_id for item in only_a.candidates}, {self.library_id})
        self.assertEqual({item.library_id for item in both.candidates}, {self.library_id, other_id})
        self.assertTrue(all(item.library_id in {self.library_id, other_id} for item in both.candidates))

    def test_model_fingerprint_partitions_indexes_and_invalidates(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0]], prefix="old")
        self.add_vectors(asset_id, [[0, 1, 0, 0]], fingerprint="vector-test-v2", prefix="new")
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            old = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
            fresh_encoder = Encoder(fingerprint="vector-test-v2", query=(0, 1, 0, 0))
            new = index.search(
                "query", [self.library_id], 10, fresh_encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertEqual([item.clip_id for item in old.candidates], ["old-0"])
        self.assertEqual([item.clip_id for item in new.candidates], ["new-0"])
        self.assertNotEqual(
            vector_index._cache_key(self.library_id, FINGERPRINT),
            vector_index._cache_key(self.library_id, "vector-test-v2"),
        )

    def test_unsynced_deletion_is_detected_and_rebuilt(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            first = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
            self.assertEqual(len(first.candidates), 3)
            with closing(sqlite3.connect(self.catalog._database)) as db, db:
                db.execute("DELETE FROM vectors WHERE clip_id='clip-2'")
            second = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertNotIn("clip-2", {item.clip_id for item in second.candidates})
        self.assertEqual(len(second.candidates), 2)

    def test_asset_revision_change_is_detected(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            first = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
            with closing(sqlite3.connect(self.catalog._database)) as db, db:
                db.execute("UPDATE assets SET revision='revision-2' WHERE id=?", (asset_id,))
            second = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertEqual({item.revision for item in first.candidates}, {"revision-1"})
        self.assertEqual({item.revision for item in second.candidates}, {"revision-2"})

    def test_index_version_mismatch_rebuilds(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
            manifest_path = next((self.cache / "generations").glob("*/manifest.json"))
            manifest = vector_index._read_json(manifest_path, vector_index._MAX_MANIFEST_BYTES)
            manifest["index_version"] = vector_index.INDEX_VERSION + 1
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id], fallback=False,
            )
            rebuilt = vector_index._read_json(
                next((self.cache / "generations").glob("*/manifest.json")),
                vector_index._MAX_MANIFEST_BYTES,
            )
        self.assertEqual(outcome.backend, "usearch")
        self.assertEqual(len(outcome.candidates), 2)
        self.assertEqual(rebuilt["index_version"], vector_index.INDEX_VERSION)

    def test_stale_index_is_not_used_when_rebuild_fails(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        calls = []

        def exact(query, library_ids, limit, encoder):
            calls.append((query, library_ids))
            return [{"id": "catalog-exact"}]

        index = vector_index.VectorIndex(self.catalog._database, self.cache, exact_search=exact)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
            pointer = next((self.cache / "current").glob("*.json"))
            pointer_before = pointer.read_bytes()
            with closing(sqlite3.connect(self.catalog._database)) as db, db:
                db.execute("DELETE FROM vectors WHERE clip_id='clip-0'")
            with patch.object(vector_index, "_write_index", side_effect=OSError("disk full")):
                outcome = index.search(
                    "query", [self.library_id], 10, self.encoder,
                    allowed_library_ids=[self.library_id],
                )
            self.assertEqual(pointer.read_bytes(), pointer_before)
        self.assertTrue(outcome.exact)
        self.assertEqual(outcome.catalog_results, ({"id": "catalog-exact"},))
        self.assertEqual(calls, [("query", [self.library_id])])

    def test_corrupt_index_falls_back_to_exact(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(
            self.catalog._database, self.cache,
            exact_search=lambda *args: [{"id": "safe-exact"}],
        )
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
            index_file = next((self.cache / "generations").glob("*/index.usearch"))
            index_file.write_bytes(b"corrupt")
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertTrue(outcome.exact)
        self.assertEqual(outcome.catalog_results, ({"id": "safe-exact"},))

    def test_cache_reuse_and_read_only_snapshot(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        with closing(sqlite3.connect(self.catalog._database)) as db, db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (self.catalog._database.parent / "catalog.sqlite3-wal").unlink(missing_ok=True)
        (self.catalog._database.parent / "catalog.sqlite3-shm").unlink(missing_ok=True)
        os.chmod(self.catalog._database, 0o444)
        self.addCleanup(os.chmod, self.catalog._database, 0o644)
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            first = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])[0]
            second = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])[0]
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.data_digest, second.data_digest)
        self.assertFalse(outcome.exact)

    def test_os_lock_serializes_critical_sections(self):
        lock_path = self.base / "locks" / "test.lock"
        entered = threading.Event()
        release = threading.Event()
        order = []

        def first():
            with vector_index._file_lock(lock_path):
                order.append("first-enter")
                entered.set()
                self.assertTrue(release.wait(5))
                order.append("first-exit")

        def second():
            self.assertTrue(entered.wait(5))
            with vector_index._file_lock(lock_path):
                order.append("second-enter")

        thread_a = threading.Thread(target=first)
        thread_b = threading.Thread(target=second)
        thread_a.start()
        thread_b.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(order, ["first-enter"])
        finally:
            release.set()
        thread_a.join(5)
        thread_b.join(5)
        self.assertEqual(order, ["first-enter", "first-exit", "second-enter"])

    def test_os_lock_serializes_across_processes(self):
        lock_path = self.base / "locks" / "process.lock"
        started = self.base / "started"
        acquired = self.base / "acquired"
        code = """
import sys
from pathlib import Path
from cueback.vector_index import _file_lock

started = Path(sys.argv[2])
acquired = Path(sys.argv[3])
started.write_text("started", encoding="utf-8")
with _file_lock(Path(sys.argv[1])):
    acquired.write_text("acquired", encoding="utf-8")
"""
        with vector_index._file_lock(lock_path):
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", code, str(lock_path), str(started), str(acquired)],
            )
            def cleanup_child():
                if child.poll() is None:
                    child.kill()
                child.wait(5)

            self.addCleanup(cleanup_child)
            deadline = time.monotonic() + 5
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(started.exists())
            time.sleep(0.1)
            self.assertFalse(acquired.exists())
        self.assertEqual(child.wait(5), 0)
        self.assertTrue(acquired.exists())


@unittest.skipIf(np is None, "numpy is needed by the optional USearch backend")
class BackgroundCandidateTests(_TestCatalog):
    def setUp(self):
        super().setUp()
        self.backend = patch.object(vector_index, "_load_backend", return_value=(_backend(), None))
        self.backend.start()
        self.addCleanup(self.backend.stop)
        self.provider = vector_index.LiveCandidates(self.catalog._database, background=True)
        self.drained = threading.Event()
        drain = self.provider._drain

        def signal_drain():
            try:
                drain()
            finally:
                self.drained.set()

        worker = patch.object(self.provider, "_drain", side_effect=signal_drain)
        worker.start()
        self.addCleanup(worker.stop)
        self.addCleanup(self.provider.close)

    def ranked(self, *libraries):
        with patch.object(catalog_module, "_ranked_rows", wraps=catalog_module._ranked_rows) as rank:
            results = self.catalog.search("query", list(libraries or (self.library_id,)), 1, self.encoder,
                                          candidate_index=self.provider)
        candidates = [call.args[3:] for call in rank.call_args_list]
        self.assertEqual(len(candidates), 1)
        return [result["id"] for result in results], candidates[0]

    def add_private_library(self):
        root = self.base / "private"
        root.mkdir()
        library = self.catalog.add_library(str(root))["id"]
        self.add_vectors(self.add_asset("private.mp4", library=(root, library)), [[1, 0, 0, 0]], prefix="private")
        return library

    def wait_drained(self):
        self.assertTrue(self.drained.wait(5), "worker did not finish")
        self.drained.clear()

    def test_first_request_uses_exact_scope_and_queues_one_background_build(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0], [0, 1, 0, 0]])
        private = self.add_private_library()
        entered, release = threading.Event(), threading.Event()
        query_thread = threading.current_thread()
        build = vector_index._build_live_index

        def blocked_build(db, library, *args, **kwargs):
            entered.set()
            self.assertIsNot(threading.current_thread(), query_thread)
            self.assertEqual(library, self.library_id)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM main.models")
            self.assertTrue(release.wait(5))
            return build(db, library, *args, **kwargs)

        with patch.object(vector_index, "_build_live_index", side_effect=blocked_build) as build_mock:
            try:
                self.assertEqual(self.ranked(), (["clip-0"], ()))
                self.assertTrue(entered.wait(5))
                for _ in range(3):
                    self.assertEqual(self.ranked(), (["clip-0"], ()))
                    self.provider.enqueue(self.library_id, FINGERPRINT)
            finally:
                release.set()
            self.wait_drained()
            self.assertEqual(build_mock.call_count, 1)
        self.assertNotIn((private, FINGERPRINT), self.provider._indexes)
        self.assertEqual(self.ranked(), (["clip-0"], ((1, 2),)))

    def test_prewarm_replaces_a_build_from_a_stale_snapshot(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0], [0, 1, 0, 0]])
        entered, release = threading.Event(), threading.Event()
        old_build = vector_index._build_live_index

        def blocked_build(*args, **kwargs):
            index = old_build(*args, **kwargs)
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(5))
            return index

        with patch.object(vector_index, "_build_live_index", side_effect=blocked_build) as build_mock:
            try:
                self.provider.enqueue(self.library_id, FINGERPRINT)
                self.assertTrue(entered.wait(5))
                with closing(self.catalog._connect()) as old:
                    old.execute("BEGIN")
                    catalog_module._search_scope(old, [self.library_id])
                    with closing(self.catalog._connect()) as writer, writer:
                        writer.executemany("UPDATE vectors SET embedding=? WHERE clip_id=?", (
                            (struct.pack("<4f", 0, 1, 0, 0), "clip-0"),
                            (struct.pack("<4f", 1, 0, 0, 0), "clip-1"),
                        ))
                    self.assertIsNone(self.provider.window_ids(old, FINGERPRINT, self.encoder.query, 1))
                    self.provider.enqueue(self.library_id, FINGERPRINT)
                    self.assertEqual(self.ranked(), (["clip-1"], ()))
            finally:
                release.set()
            self.wait_drained()
            self.assertEqual(build_mock.call_count, 2)
        self.assertEqual(self.ranked(), (["clip-1"], ((2, 1),)))

    def test_native_memory_over_budget_falls_back_without_requeueing(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0]] * (vector_index._LIVE_BATCH + 1))
        with patch.object(FakeIndex, "memory_usage", vector_index._LIVE_MAX_BYTES + 1, create=True):
            with patch.object(FakeIndex, "add", autospec=True, side_effect=FakeIndex.add) as add:
                self.assertEqual(self.ranked(), (["clip-0"], ()))
                self.wait_drained()
                self.assertEqual(add.call_count, 1)
            self.assertFalse(self.provider._indexes)
            with patch.object(self.provider, "_build_job", wraps=self.provider._build_job) as build:
                self.assertEqual(self.ranked(), (["clip-0"], ()))
                self.provider.enqueue(self.library_id, FINGERPRINT)
                self.assertFalse(self.provider._draining)
                build.assert_not_called()
        with closing(self.catalog._connect()) as db, db:
            db.execute("UPDATE assets SET revision='revision-2'")
        self.provider.enqueue(self.library_id, FINGERPRINT)
        self.wait_drained()
        hits, (keys,) = self.ranked()
        self.assertEqual(hits, ["clip-0"])
        self.assertEqual(keys, tuple(range(1, vector_index._LIVE_MIN_CANDIDATES + 1)))

    def test_multi_library_budget_keeps_warm_graph_and_falls_back_for_entire_scope(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        private = self.add_private_library()
        self.provider.enqueue(self.library_id, FINGERPRINT)
        self.wait_drained()
        with patch.object(vector_index, "_LIVE_MAX_BYTES", vector_index._LIVE_INDEX_OVERHEAD * 2):
            self.assertEqual(self.ranked(self.library_id, private), (["clip-0"], ()))
            self.wait_drained()
            self.assertEqual(self.ranked(self.library_id, private), (["clip-0"], ()))
            self.assertFalse(self.provider._draining)
            self.assertEqual(self.ranked(), (["clip-0"], ((1,),)))
            # The smaller scope fits once the other graph can be evicted.
            self.provider.enqueue(private, FINGERPRINT)
            self.wait_drained()
            self.assertEqual(self.ranked(private), (["private-0"], ((2,),)))
            self.assertNotIn((self.library_id, FINGERPRINT), self.provider._indexes)

    def test_worker_failure_preserves_other_libraries_and_recovers_after_a_write(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        private = self.add_private_library()
        with closing(self.catalog._connect()) as db, db:
            db.execute("UPDATE vectors SET embedding=? WHERE clip_id='private-0'", (b"bad",))
        self.provider.enqueue(private, FINGERPRINT)
        self.provider.enqueue(self.library_id, FINGERPRINT)
        self.wait_drained()
        self.assertNotIn((private, FINGERPRINT), self.provider._indexes)
        self.assertEqual(self.ranked(), (["clip-0"], ((1,),)))
        with closing(self.catalog._connect()) as db, db:
            db.execute("UPDATE vectors SET embedding=? WHERE clip_id='private-0'", (struct.pack("<4f", 1, 0, 0, 0),))
        self.provider.enqueue(private, FINGERPRINT)
        self.wait_drained()
        with patch.object(FakeIndex, "search", return_value=FakeMatches([1], [0])):
            self.assertEqual(self.ranked(private), (["private-0"], ()))
        self.assertNotIn((private, FINGERPRINT), self.provider._indexes)
        self.assertEqual(self.ranked(private), (["private-0"], ()))
        self.assertFalse(self.provider._draining)

    def test_missing_backend_loads_once_in_the_worker_and_leaves_queries_exact(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        threads = []

        def unavailable():
            threads.append(threading.current_thread())
            return None, "not installed"

        with patch.object(vector_index, "_load_backend", side_effect=unavailable) as load:
            self.assertEqual(self.ranked(), (["clip-0"], ()))
            self.wait_drained()
            self.assertEqual(self.ranked(), (["clip-0"], ()))
            self.provider.enqueue(self.library_id, FINGERPRINT)
            self.assertFalse(self.provider._draining)
            load.assert_called_once_with()
        self.assertIsNot(threads[0], threading.current_thread())

    def test_close_cancels_waiting_jobs_and_discards_an_active_build(self):
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        private = self.add_private_library()
        entered, release, closed = (threading.Event() for _ in range(3))
        build = vector_index._build_live_index

        def blocked_build(*args, **kwargs):
            index = build(*args, **kwargs)
            entered.set()
            self.assertTrue(release.wait(5))
            return index

        def close():
            self.provider.close()
            closed.set()

        with patch.object(vector_index, "_build_live_index", side_effect=blocked_build) as build_mock:
            try:
                self.provider.enqueue(self.library_id, FINGERPRINT)
                self.assertTrue(entered.wait(5))
                observer = self.provider._observer
                self.provider.enqueue(private, FINGERPRINT)
                thread = threading.Thread(target=close, daemon=True)
                thread.start()
                self.addCleanup(thread.join, 5)
                self.assertTrue(self.provider._closed.wait(5))
                self.assertFalse(closed.is_set())
                self.assertEqual(self.ranked(), (["clip-0"], ()))
            finally:
                release.set()
            self.assertTrue(closed.wait(5))
            self.assertEqual(build_mock.call_count, 1)
        self.assertFalse(self.provider._indexes)
        with self.assertRaises(sqlite3.ProgrammingError):
            observer.execute("SELECT 1")

    @unittest.skipUnless(importlib.util.find_spec("usearch"), "requires native USearch")
    def test_native_prewarm_serves_current_window_candidates(self):
        self.backend.stop()
        self.add_vectors(self.add_asset(), [[1, 0, 0, 0], [0, 1, 0, 0]] + [[-1, 0, 0, 0]] * 70)
        private = self.add_private_library()
        self.provider.enqueue(private, FINGERPRINT)
        self.provider.enqueue(self.library_id, FINGERPRINT)
        self.wait_drained()
        hits, (keys,) = self.ranked()
        self.assertEqual(hits, ["clip-0"])
        self.assertEqual(len(keys), vector_index._LIVE_MIN_CANDIDATES)
        self.assertLessEqual(set(keys), set(range(1, 73)))


@unittest.skipUnless(
    os.environ.get("CUEBACK_TEST_USEARCH")
    and np is not None
    and importlib.util.find_spec("usearch") is not None,
    "set CUEBACK_TEST_USEARCH=1 with USearch installed",
)
class USearchRecallTests(unittest.TestCase):
    def test_deterministic_10k_recall_at_100(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        root = base / "root"
        root.mkdir()
        catalog = Catalog(base / "data")
        library_id = catalog.add_library(str(root))["id"]
        asset_path = root / "synthetic.mp4"
        asset_path.write_bytes(b"synthetic")
        count, dimensions, queries, top = 10_000, 64, 8, 100
        rng = np.random.default_rng(20261202)
        matrix = rng.normal(size=(count, dimensions)).astype(np.float32)
        matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
        query_matrix = rng.normal(size=(queries, dimensions)).astype(np.float32)
        query_matrix /= np.linalg.norm(query_matrix, axis=1, keepdims=True)
        with closing(sqlite3.connect(catalog._database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                ("asset-synthetic", library_id, "synthetic.mp4", "synthetic", "revision-synthetic",
                 _signature(_stat(asset_path)), "subtitle-synthetic", 16000),
            )
            db.execute("INSERT INTO models VALUES (?,?)", (FINGERPRINT, dimensions))
            db.executemany(
                "INSERT INTO clips VALUES (?,?,?,?,?,?)",
                ((f"clip-{index:05d}", "asset-synthetic", "window", 0, 1000, "视频时间窗口")
                 for index in range(count)),
            )
            db.executemany(
                "INSERT INTO vectors VALUES (?,?,?)",
                ((f"clip-{index:05d}", FINGERPRINT, struct.pack(f"<{dimensions}f", *vector))
                 for index, vector in enumerate(matrix)),
            )

        class MatrixEncoder:
            fingerprint = FINGERPRINT

            def __init__(self):
                self.current = None

            def encode_query(self, text):
                return query_matrix[int(text.rsplit("-", 1)[1])]

        index = vector_index.VectorIndex(catalog._database, base / "cache")
        encoder = MatrixEncoder()
        index.refresh([library_id], encoder, allowed_library_ids=[library_id])
        recall = []
        for number in range(queries):
            scores = matrix @ query_matrix[number]
            exact_keys = np.argpartition(-scores, top - 1)[:top]
            exact = {f"clip-{int(key):05d}" for key in exact_keys}
            outcome = index.search(
                f"query-{number}", [library_id], top, encoder,
                allowed_library_ids=[library_id], fallback=False,
            )
            approximate = {candidate.clip_id for candidate in outcome.candidates}
            recall.append(len(exact & approximate) / top)
        self.assertGreaterEqual(sum(recall) / len(recall), 0.9)


if __name__ == "__main__":
    unittest.main()
