"""Run with python -m unittest discover -s tests -p test_vector_index.py."""
from __future__ import annotations

import hashlib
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
from dataclasses import fields, replace
from itertools import product
from pathlib import Path
from unittest.mock import patch

try:
    import numpy as np
except ImportError:
    np = None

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
    def restore(cls, source, view=False, **kwargs):
        data = source if isinstance(source, bytes) else Path(source).read_bytes()
        ndim, vectors = pickle.loads(data)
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


class VectorShapeContractTests(unittest.TestCase):
    def test_shape_and_content_are_stable_and_independently_sensitive(self):
        record = vector_index._SourceRecord('片段', '素材', '版本', '签名', '标题', 'relative.mp4', '字幕',
                                             12000, 1000, 2000, '窗边', 'a' * 64, bytes(range(16)))
        expected = ['片段', '素材', '版本', '签名', '标题', 'relative.mp4', '字幕', 12000, 1000, 2000, '窗边', 16]
        self.assertEqual(vector_index._canonical(vector_index._record_shape(record)), vector_index._canonical(expected))
        library = vector_index._Library('library', '/media', 'ready', 'root-key', True)
        shape = vector_index._shape_digest(library, 'model', 4, (record,))
        state = vector_index._LibraryState(library, 4, (record,), shape)
        for item in fields(record)[:-2]:
            value = getattr(record, item.name)
            changed = value + 1 if isinstance(value, int) else value + '-changed'
            with self.subTest(field=item.name):
                self.assertNotEqual(vector_index._shape_digest(library, 'model', 4,
                                    (replace(record, **{item.name: changed}),)), shape)
        self.assertNotEqual(vector_index._shape_digest(library, 'model', 4, (replace(record, blob=b'longer'),)), shape)
        altered = replace(record, vector_sha256='b' * 64, blob=b'\xff' * 16)
        self.assertEqual(vector_index._shape_digest(library, 'model', 4, (altered,)), shape)
        self.assertNotEqual(vector_index._data_digest(state),
                            vector_index._data_digest(replace(state, records=(altered,))))


class VectorCacheDocumentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()

    def test_bounded_json_read_rejects_growth_and_truncation(self):
        path = self.base / 'volatile.json'
        initial = b'{"value":1}'
        original_open, original_stat = Path.open, os.fstat
        for limit, after in product((len(initial), len(initial) + 37),
                                    (b'', initial[:-1], initial + b' ', initial + b'x' * (3 * 1024 * 1024))):
            with self.subTest(limit=limit, size=len(after)):
                path.write_bytes(initial)
                amounts = []

                def open_changed(file, *args, **kwargs):
                    if file != path or args != ('rb',):
                        return original_open(file, *args, **kwargs)
                    stream = original_open(file, *args, **kwargs)
                    read = stream.read

                    def bounded(amount=-1):
                        amounts.append(amount)
                        return read(amount)

                    stream.read = bounded
                    return stream

                def change_size(descriptor):
                    info = original_stat(descriptor)
                    path.write_bytes(after)
                    return info

                with patch.object(Path, 'open', open_changed), patch.object(os, 'fstat', change_size), \
                     self.assertRaises(vector_index.VectorIndexError):
                    vector_index._read_json(path, limit)
                self.assertEqual(amounts, [len(initial) + 1])

        replacement = path.with_name('replacement.json')
        for reuse, value in product((False, True), ({}, {'value': 2}, {'value': 'a longer value'})):
            path.write_bytes(initial)
            replacement.write_text(json.dumps(value, separators=(',', ':')), encoding='utf-8')

            def replace_before_open(file, *args, **kwargs):
                if file == path and args == ('rb',):
                    replacement.replace(file)
                return original_open(file, *args, **kwargs)

            with patch.object(Path, 'open', replace_before_open):
                self.assertEqual(vector_index._read_json(path, 64, reuse_manifest=reuse), value)
        path.write_bytes(initial)
        self.assertEqual(vector_index._read_json(path, len(initial)), {'value': 1})
        with self.assertRaises(vector_index.VectorIndexError):
            vector_index._read_json(path, len(initial) - 1)

    def test_atomic_cache_json_roundtrip_limits_and_cleanup(self):
        path = self.base / 'publication' / 'document.json'
        initial = {'value': 'original'}
        vector_index._write_json_atomic(path, initial, 128)
        original = path.read_bytes()
        for value in ('', '片段', 'a' * 100):
            payload = {'value': value}
            size = len(vector_index._canonical(payload))
            for limit in (size - 1, size, size + 1):
                with self.subTest(value=value, limit=limit):
                    path.write_bytes(original)
                    if limit < size:
                        with self.assertRaises(vector_index.VectorIndexError):
                            vector_index._write_json_atomic(path, payload, limit)
                        self.assertEqual(path.read_bytes(), original)
                    else:
                        vector_index._write_json_atomic(path, payload, limit)
                        self.assertEqual(vector_index._read_json(path, limit), payload)
                    self.assertEqual(list(path.parent.iterdir()), [path])
        path.write_bytes(original)
        for step in ('fsync', 'replace'):
            with self.subTest(failure=step), patch.object(vector_index.os, step, side_effect=OSError(step)):
                with self.assertRaisesRegex(OSError, step):
                    vector_index._write_json_atomic(path, {'changed': True}, 128)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

def _backend():
    return vector_index._Backend(Index=FakeIndex, numpy=np, version="fake-usearch-1")


@unittest.skipIf(np is None, "numpy is needed by the optional USearch backend")
class VectorIndexTests(unittest.TestCase):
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

    def add_asset(self, relpath="movie.mp4", content=b"video"):
        path = self.root / relpath
        path.write_bytes(content)
        asset_id = "asset-" + relpath.replace("/", "-")
        with closing(sqlite3.connect(self.catalog._database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                (asset_id, self.library_id, relpath, path.stem, "revision-1",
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

    def current_generation(self):
        key = vector_index._cache_key(self.library_id, FINGERPRINT)
        pointer = vector_index._pointer_path(self.cache, key)
        generation = json.loads(pointer.read_bytes())['generation']
        return self.cache / 'generations' / generation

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
                ("clip-other", FINGERPRINT, struct.pack("<4f", 3, 4, 0, 0)),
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
        self.assertEqual([item.clip_id for item in both.candidates], ['clip-0', 'clip-other', 'clip-1'])
        for query in ((1, 0, 0, 0), (0, 1, 0, 0), (1, 1, 0, 0), (-1, 0, 0, 0)):
            for limit in (1, 2, 3):
                with self.subTest(query=query, limit=limit), \
                     patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
                    result = index.search('query', [self.library_id, other_id], limit, Encoder(query=query),
                                          allowed_library_ids=[self.library_id, other_id], fallback=False)
                ordered = sorted(result.candidates, key=lambda item: (-item.similarity, item.library_id, item.clip_id))
                self.assertEqual(list(result.candidates), ordered)
                self.assertEqual(len(result.candidates), limit)

    def test_final_validation_rejects_changed_root_and_offline_status(self):
        asset = self.add_asset()
        clip, = self.add_vectors(asset, [[1, 0, 0, 0]])
        spare = self.base / 'spare'
        spare.mkdir()
        try:
            os.link(self.root / 'movie.mp4', spare / 'movie.mp4')
        except OSError as exc:
            self.skipTest(f'hard links unavailable: {exc}')
        # Linking changes the original file's ctime; the catalog must bind the new signature.
        with closing(self.catalog._connect()) as db, db:
            db.execute('UPDATE assets SET file_sig=? WHERE id=?', (_signature(_stat(self.root / 'movie.mp4')), asset))
        original = self.base / 'parked'
        index = vector_index.VectorIndex.from_catalog(self.catalog, self.cache)
        scope = [self.library_id]
        validate = index._validate_candidates
        signature = _signature(_stat(self.root / 'movie.mp4'))
        for change, fallback in product(('replace', 'missing', 'offline'), (False, True)):
            with self.subTest(change=change, fallback=fallback), \
                 patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
                expected = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False)
                self.assertEqual([item.clip_id for item in expected.candidates], [clip])
                fired = []

                def change_before_validation(*args):
                    fired.append(True)
                    if change == 'offline':
                        with closing(self.catalog._connect()) as writer, writer:
                            writer.execute("UPDATE libraries SET status='offline' WHERE id=?", (self.library_id,))
                    else:
                        self.assertEqual(self.root.resolve(strict=True), self.base / 'root')
                        self.assertFalse(original.exists())
                        self.root.rename(original)
                        if change == 'replace':
                            spare.rename(self.root)
                            self.assertEqual(_signature(_stat(self.root / 'movie.mp4')), signature)
                    return validate(*args)

                try:
                    with patch.object(index, '_validate_candidates', side_effect=change_before_validation):
                        if fallback:
                            result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope)
                            self.assertTrue(result.exact)
                            self.assertEqual(result.catalog_results, ())
                            self.assertIn('片库', result.fallback_reason)
                        else:
                            with self.assertRaisesRegex(vector_index.VectorIndexError, '候选片库'):
                                index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False)
                    self.assertEqual(fired, [True])
                finally:
                    if change == 'offline':
                        with closing(self.catalog._connect()) as writer, writer:
                            writer.execute("UPDATE libraries SET status='new' WHERE id=?", (self.library_id,))
                    elif original.exists():
                        if change == 'replace' and self.root.exists():
                            self.root.rename(spare)
                        original.rename(self.root)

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

    def test_hot_manifest_is_decoded_once_and_same_size_changes_are_detected(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache, exact_search=lambda *args: [])
        vector_index.clear_process_cache()
        self.addCleanup(vector_index.clear_process_cache)

        def search():
            return index.search('query', scope, 1, self.encoder, allowed_library_ids=scope)

        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            manifest = self.current_generation() / 'manifest.json'
            original = manifest.read_bytes()
            info = manifest.stat()
            digest = json.loads(original)['records'][0]['vector_sha256'].encode('ascii')
            wrong = (b'0' if digest[:1] != b'0' else b'1') + digest[1:]
            modified = original.replace(digest, wrong, 1)
            self.assertEqual(len(modified), len(original))
            with patch.object(vector_index.json, 'loads', wraps=json.loads) as decode:
                first = search()
                self.assertEqual([candidate.clip_id for candidate in first.candidates], [clip])
                self.assertEqual(search(), first)
                self.assertEqual(sum(call.args == (original,) for call in decode.call_args_list), 1)
                manifest.write_bytes(modified)
                os.utime(manifest, ns=(info.st_atime_ns, info.st_mtime_ns))
                self.assertEqual(manifest.stat().st_mtime_ns, info.st_mtime_ns)
                after = search()
                self.assertTrue(after.exact)
                self.assertIn('候选片段版本已变化', after.fallback_reason)
                self.assertTrue(any(call.args == (modified,) for call in decode.call_args_list))

    def test_manifest_parse_cache_evicts_and_skips_large_payloads(self):
        vector_index.clear_process_cache()
        self.addCleanup(vector_index.clear_process_cache)
        path = self.base / 'manifest.json'

        def read(data):
            path.write_bytes(data)
            return vector_index._read_json(path, 64, reuse_manifest=True)

        with patch.object(vector_index, '_MAX_REUSED_MANIFEST_BYTES', 8):
            for value in (b'{"n":0}', b'{"n":1}', b'{"n":2}', b'{"n":0}'):
                self.assertEqual(read(value), json.loads(value))
            self.assertEqual(read(b'{"n":0}'), {'n': 0})
            prior = vector_index._decoded_manifest.cache_info()
            self.assertEqual((prior.currsize, prior.hits, prior.misses), (2, 1, 4))
            for _ in range(2):
                self.assertEqual(read(b'{"long":10}'), {'long': 10})
            self.assertEqual(vector_index._decoded_manifest.cache_info(), prior)
        vector_index.clear_process_cache()
        self.assertEqual(vector_index._decoded_manifest.cache_info().currsize, 0)

    def test_invalid_cache_documents_rebuild_instead_of_blocking_refresh(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        scope = [self.library_id]
        backend = _backend()
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        key = vector_index._cache_key(self.library_id, self.encoder.fingerprint)
        pointer = vector_index._pointer_path(self.cache, key)
        with patch.object(vector_index, '_load_backend', return_value=(backend, None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            for target, invalid in product(('pointer', 'manifest'),
                                           ('oversized', 'malformed', 'recursive', 'symlink', 'directory')):
                with self.subTest(target=target, invalid=invalid):
                    generation = self.current_generation()
                    cache_file = pointer if target == 'pointer' else generation / 'manifest.json'
                    limit = vector_index._MAX_POINTER_BYTES if target == 'pointer' else vector_index._MAX_MANIFEST_BYTES
                    other = self.base / f'{target}-{invalid}.json'
                    if invalid == 'oversized':
                        with cache_file.open('wb') as stream:
                            stream.truncate(limit + 1)
                    elif invalid == 'malformed':
                        cache_file.write_bytes(b'{invalid')
                    elif invalid == 'recursive':
                        cache_file.write_bytes(b'[' * 1200 + b']' * 1200)
                    elif invalid == 'symlink':
                        cache_file.unlink()
                        other.write_text('{}', encoding='utf-8')
                        try:
                            cache_file.symlink_to(other)
                        except (OSError, NotImplementedError):
                            self.skipTest('symlinks unavailable')
                    else:
                        cache_file.unlink()
                        cache_file.mkdir()
                    if invalid == 'directory' and target == 'pointer':
                        with self.assertRaises(OSError):
                            index.refresh(scope, self.encoder, allowed_library_ids=scope)
                        self.assertTrue(cache_file.is_dir())
                        cache_file.rmdir()
                        index.refresh(scope, self.encoder, allowed_library_ids=scope)
                        continue
                    result, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
                    self.assertFalse(result.cache_hit)
                    self.assertEqual(result.vector_count, 1)
                    self.assertNotEqual(self.current_generation(), generation)
                    self.assertEqual(index.search('query', scope, 1, self.encoder, allowed_library_ids=scope,
                                                  fallback=False).candidates[0].clip_id, clip)

    def test_failed_cache_publication_keeps_previous_pointer(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        key = vector_index._cache_key(self.library_id, self.encoder.fingerprint)
        pointer = vector_index._pointer_path(self.cache, key)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            for field in ('_MAX_POINTER_BYTES', '_MAX_MANIFEST_BYTES'):
                with self.subTest(limit=field):
                    original = pointer.read_bytes()
                    generation = self.current_generation()
                    graph_before = (generation / 'index.usearch').read_bytes()
                    manifest_before = (generation / 'manifest.json').read_bytes()
                    with patch.object(vector_index, field, 16), self.assertRaises(vector_index.VectorIndexError):
                        index.refresh(scope, self.encoder, allowed_library_ids=scope, force=True)
                    self.assertEqual(pointer.read_bytes(), original)
                    self.assertEqual((generation / 'index.usearch').read_bytes(), graph_before)
                    self.assertEqual((generation / 'manifest.json').read_bytes(), manifest_before)
                    self.assertEqual(list((self.cache / 'generations').glob('.tmp-*')), [])
                    result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False)
                    self.assertEqual([item.clip_id for item in result.candidates], [clip])

    def test_unchanged_and_empty_refresh_retain_result_and_pointer_semantics(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        key = vector_index._cache_key(self.library_id, self.encoder.fingerprint)
        pointer = vector_index._pointer_path(self.cache, key)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            first, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
            initial_pointer = pointer.read_bytes()
            with patch.object(vector_index, '_read_library_state', wraps=vector_index._read_library_state) as read:
                second, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
            read.assert_not_called()
            self.assertTrue(second.cache_hit)
            self.assertEqual(second.data_digest, first.data_digest)
            self.assertEqual(pointer.read_bytes(), initial_pointer)
            with closing(sqlite3.connect(self.catalog._database)) as db, db:
                db.execute('DELETE FROM vectors WHERE clip_id=?', (clip,))
            empty, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
            self.assertEqual((empty.vector_count, empty.dimensions, empty.cache_hit, empty.data_digest), (0, 4, False, None))
            self.assertIsNotNone(empty.reason)
            self.assertFalse(pointer.exists())
            self.assertEqual(index.search('query', scope, 1, self.encoder, allowed_library_ids=scope,
                                          fallback=False).candidates, ())

    def test_index_version_mismatch_rebuilds(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)):
            index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
            manifest_path = self.current_generation() / "manifest.json"
            manifest = vector_index._read_json(manifest_path, vector_index._MAX_MANIFEST_BYTES)
            manifest["index_version"] = vector_index.INDEX_VERSION + 1
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id], fallback=False,
            )
            rebuilt = vector_index._read_json(
                self.current_generation() / "manifest.json",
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

    def test_same_data_refresh_updates_the_source_signature(self):
        asset = self.add_asset()
        self.add_vectors(asset, [[1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            first, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
            signature_before = vector_index._source_signature(self.catalog._database)
            other = self.base / 'other'
            other.mkdir()
            self.catalog.add_library(str(other))
            self.assertNotEqual(vector_index._source_signature(self.catalog._database), signature_before)

            result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False)
            reused, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
        self.assertEqual([candidate.clip_id for candidate in result.candidates], ['clip-0'])
        self.assertTrue(reused.cache_hit)
        self.assertEqual(reused.data_digest, first.data_digest)

    def test_rebuild_histories_preserve_every_published_generation(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        stages = (None, 'manifest', 'rename', 'pointer')
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)), \
             patch.dict(vector_index._LOADED):
            for vary, history in product((False, True), product(stages, repeat=3)):
                with self.subTest(vary_serialization=vary, history=history), \
                     tempfile.TemporaryDirectory(dir=self.base) as temporary:
                    self.assert_rebuild_history(Path(temporary), history, clip, vary_serialization=vary)

    def assert_rebuild_history(self, cache, history, clip, *, vary_serialization):
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, cache)
        key = vector_index._cache_key(self.library_id, self.encoder.fingerprint)
        pointer = vector_index._pointer_path(cache, key)
        generations = cache / 'generations'
        first, = index.refresh(scope, self.encoder, allowed_library_ids=scope)
        expected = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False).candidates
        self.assertEqual([candidate.clip_id for candidate in expected], [clip])
        published = {}

        def read_files(name):
            folder = generations / name
            return (folder / 'index.usearch').read_bytes(), (folder / 'manifest.json').read_bytes()

        def ready_generation(payload):
            pending = json.loads(payload)
            name = pending['generation']
            graph, manifest_bytes = read_files(name)
            manifest = json.loads(manifest_bytes)
            for field in ('generation', 'data_digest', 'shape_digest'):
                self.assertEqual(manifest[field], pending[field])
            self.assertEqual(pending['data_digest'], first.data_digest)
            self.assertEqual(manifest['index_sha256'], hashlib.sha256(graph).hexdigest())
            return name, (graph, manifest_bytes)

        def assert_published_files_unchanged():
            for name, previous in published.items():
                self.assertEqual(read_files(name), previous, f'published generation {name} was modified')

        save, rename, replace = FakeIndex.save, os.rename, os.replace

        def save_variant(graph, path, progress=None):
            save(graph, path, progress)
            if vary_serialization:
                # The catalog data stays identical even when the graph bytes change.
                with Path(path).open('ab') as stream:
                    stream.write(bytes([attempt]) * (16 * attempt))

        def rename_directory(source, destination):
            if stage == 'rename' and Path(destination).parent == generations:
                raise OSError('injected rename failure')
            return rename(source, destination)

        def replace_file(source, destination):
            destination = Path(destination)
            if stage == 'manifest' and destination.name == 'manifest.json':
                raise OSError('injected manifest failure')
            if destination == pointer:
                self.assertEqual(pointer.read_bytes(), current)
                assert_published_files_unchanged()
                name, _ = ready_generation(Path(source).read_bytes())
                self.assertNotIn(name, published)
                if stage == 'pointer':
                    raise OSError('injected pointer failure')
            return replace(source, destination)

        current = pointer.read_bytes()
        selected, contents = ready_generation(current)
        published[selected] = contents
        for attempt, stage in enumerate(history, start=1):
            with patch.object(FakeIndex, 'save', save_variant), patch.object(os, 'rename', rename_directory), \
                 patch.object(os, 'replace', replace_file):
                if stage is None:
                    index.refresh(scope, self.encoder, allowed_library_ids=scope, force=True)
                    current = pointer.read_bytes()
                    selected, contents = ready_generation(current)
                    self.assertNotIn(selected, published)
                    published[selected] = contents
                else:
                    with self.assertRaisesRegex(OSError, f'injected {stage} failure'):
                        index.refresh(scope, self.encoder, allowed_library_ids=scope, force=True)
            self.assertEqual(pointer.read_bytes(), current)
            assert_published_files_unchanged()
            self.assertEqual(list(generations.glob('.tmp-*')), [])
            self.assertEqual(list(pointer.parent.iterdir()), [pointer])
            result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope, fallback=False)
            self.assertEqual(result.candidates, expected)
            loaded_paths = [entry.identity[0] for slot, entry in vector_index._LOADED.items()
                            if slot[0] == generations]
            self.assertEqual(loaded_paths, [generations / selected / 'index.usearch'])

    def test_force_rebuild_replaces_corrupt_index_with_same_data_digest(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            first = index.refresh(
                [self.library_id], self.encoder, allowed_library_ids=[self.library_id],
            )[0]
            self.assertFalse(first.cache_hit)
            damaged = self.current_generation() / 'index.usearch'
            digest_before = vector_index._file_digest(damaged)
            damaged.write_bytes(b'corrupted-bytes')
            second = index.refresh(
                [self.library_id], self.encoder, allowed_library_ids=[self.library_id], force=True,
            )[0]
            outcome = index.search(
                'query', [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id], fallback=False,
            )
        repaired = self.current_generation() / 'index.usearch'
        self.assertNotEqual(repaired, damaged)
        self.assertEqual(vector_index._file_digest(repaired), digest_before)
        self.assertEqual(damaged.read_bytes(), b'corrupted-bytes')
        self.assertEqual(second.data_digest, first.data_digest)
        self.assertFalse(second.cache_hit)
        self.assertEqual(outcome.backend, 'usearch')
        self.assertEqual(len(outcome.candidates), 2)

    def test_corrupt_index_falls_back_to_exact(self):
        asset_id = self.add_asset()
        self.add_vectors(asset_id, [[1, 0, 0, 0], [0, 1, 0, 0]])
        index = vector_index.VectorIndex(
            self.catalog._database, self.cache,
            exact_search=lambda *args: [{"id": "safe-exact"}],
        )
        scope = [self.library_id]

        def search():
            return index.search('query', scope, 10, self.encoder, allowed_library_ids=scope)

        self.addCleanup(vector_index.clear_process_cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            graph = self.current_generation() / 'index.usearch'
            original = graph.read_bytes()
            expected = search()
            self.assertEqual(expected.backend, 'usearch')
            for damage in (b'', b'corrupt', original + b'extra bytes'):
                with self.subTest(damage_length=len(damage)):
                    graph.write_bytes(damage)
                    warmed = search()
                    vector_index.clear_process_cache()
                    self.assertEqual(search(), warmed)
                    self.assertTrue(warmed.exact)
                    self.assertEqual(warmed.catalog_results, ({'id': 'safe-exact'},))
                    graph.write_bytes(original)
                    self.assertEqual(search(), expected)

    def test_graph_restore_uses_the_checked_snapshot(self):
        clip, = self.add_vectors(self.add_asset(), [[1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache, exact_search=lambda *args: [])
        self.addCleanup(vector_index.clear_process_cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            graph = self.current_generation() / 'index.usearch'
            original = graph.read_bytes()
            restore = FakeIndex.restore
            for buffered, scenario in product((False, True), ('stable', 'changed', 'restore failed')):
                with self.subTest(buffered=buffered, scenario=scenario):
                    vector_index.clear_process_cache()
                    graph.write_bytes(original)
                    snapshots = []

                    def read_snapshot(source, **options):
                        snapshots.append(source)
                        if scenario == 'changed':
                            graph.write_bytes(b'fixture graph changed during restore')
                        self.assertIsInstance(source, bytes if buffered else Path)
                        data = source if buffered else source.read_bytes()
                        self.assertEqual(data, original)
                        if scenario == 'restore failed':
                            raise RuntimeError('fixture restore failure')
                        return restore(source, **options)

                    limit = len(original) if buffered else len(original) - 1
                    with patch.object(vector_index, '_BUFFERED_GRAPH_BYTES', limit), \
                         patch.object(FakeIndex, 'restore', side_effect=read_snapshot):
                        result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope)
                    self.assertEqual(len(snapshots), 1)
                    if not buffered:
                        self.assertFalse(snapshots[0].parent.exists())
                    if scenario == 'stable':
                        self.assertEqual([candidate.clip_id for candidate in result.candidates], [clip])
                    else:
                        self.assertTrue(result.exact)
                        reason = ('索引文件在载入期间已变化' if scenario == 'changed' else 'fixture restore failure')
                        self.assertIn(reason, result.fallback_reason)
                        self.assertFalse(vector_index._LOADED)

    def test_hot_search_checks_only_the_selected_manifest_record(self):
        clip, *_ = self.add_vectors(self.add_asset(), [[1, 0, 0, 0], [0, 1, 0, 0], [-1, 0, 0, 0]])
        scope = [self.library_id]
        index = vector_index.VectorIndex(self.catalog._database, self.cache, exact_search=lambda *args: [])
        manifest_for = vector_index._manifest_for
        visited = []

        class Records(list):
            def __getitem__(self, key):
                visited.append(key)
                return super().__getitem__(key)

            def __iter__(self):
                visited.append('full scan')
                return super().__iter__()

        def observe(*args):
            cached = manifest_for(*args)
            records = cached.manifest['records'].copy()
            if changed:
                records[0] = dict(records[0], vector_sha256=records[1]['vector_sha256'])
            return replace(cached, manifest=dict(cached.manifest, records=Records(records)))

        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh(scope, self.encoder, allowed_library_ids=scope)
            with patch.object(vector_index, '_manifest_for', side_effect=observe):
                for changed in (False, True):
                    with self.subTest(changed=changed):
                        visited.clear()
                        result = index.search('query', scope, 1, self.encoder, allowed_library_ids=scope)
                        self.assertEqual(visited, [0])
                        if changed:
                            self.assertTrue(result.exact)
                            self.assertIn('候选片段版本已变化', result.fallback_reason)
                        else:
                            self.assertEqual([item.clip_id for item in result.candidates], [clip])

    def test_refresh_retries_after_a_commit_against_its_read_snapshot(self):
        asset = self.add_asset()
        clip, = self.add_vectors(asset, [[1, 0, 0, 0]])
        original = struct.pack('<4f', 1, 0, 0, 0)
        replacement = struct.pack('<4f', 0, 1, 0, 0)
        observed = []
        read_state = vector_index._read_library_state

        def read_then_commit(db, *args, **kwargs):
            state = read_state(db, *args, **kwargs)
            observed.append(state.records[0].blob)
            if len(observed) == 1:
                with closing(sqlite3.connect(self.catalog._database)) as writer, writer:
                    writer.execute('UPDATE vectors SET embedding=? WHERE clip_id=?', (replacement, clip))
                self.assertEqual(db.execute('SELECT embedding FROM vectors WHERE clip_id=?', (clip,)).fetchone()[0], original)
            return state

        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)), \
             patch.object(vector_index, '_read_library_state', side_effect=read_then_commit):
            index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
        self.assertEqual(observed, [original, replacement])
        manifest, = (self.cache / 'generations').glob('*/manifest.json')
        record, = json.loads(manifest.read_text())['records']
        self.assertEqual(record['vector_sha256'], hashlib.sha256(replacement).hexdigest())

    def test_malformed_vector_does_not_replace_current_manifest(self):
        asset = self.add_asset()
        clip, = self.add_vectors(asset, [[1, 0, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
            pointer, = (self.cache / 'current').glob('*.json')
            before = pointer.read_bytes()
            for blob in (b'too short', b'12345678', 'a' * 16, struct.pack('<4f', float('nan'), 0, 0, 0)):
                with self.subTest(blob=blob):
                    with closing(sqlite3.connect(self.catalog._database)) as db, db:
                        db.execute('UPDATE vectors SET embedding=? WHERE clip_id=?', (blob, clip))
                    with self.assertRaises(vector_index.VectorIndexError):
                        index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id], force=True)
                    self.assertEqual(pointer.read_bytes(), before)

    def test_offline_refresh_accepts_finite_nonnormalized_legacy_vectors(self):
        asset = self.add_asset()
        self.add_vectors(asset, [[2, 0, 0, 0], [0, 3, 0, 0]])
        index = vector_index.VectorIndex(self.catalog._database, self.cache)
        with patch.object(vector_index, '_load_backend', return_value=(_backend(), None)):
            refreshed, = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])
        self.assertEqual(refreshed.backend, 'usearch')
        self.assertEqual(refreshed.vector_count, 2)

    def test_unpack_preserves_generated_float32_bit_patterns(self):
        rng = np.random.default_rng(675)
        for rows, dimensions in ((1, 1), (4, 3), (257, 32), (9, 768)):
            with self.subTest(rows=rows, dimensions=dimensions):
                bits = rng.integers(0, 2**32, size=(rows, dimensions), dtype=np.uint32)
                bits[0, 0] = 0x80000000  # Negative zero must keep its sign bit.
                blobs = (row.astype('<u4', copy=False).tobytes() for row in bits)
                matrix = vector_index._unpack_vector_rows(np, blobs, dimensions)
                self.assertEqual(matrix.dtype, np.float32)
                self.assertTrue(matrix.flags.c_contiguous)
                np.testing.assert_array_equal(matrix.view(np.uint32), bits)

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
        with patch.object(vector_index, "_load_backend", return_value=(_backend(), None)), \
             patch.object(vector_index, "_read_library_state", wraps=vector_index._read_library_state) as snapshots:
            first = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])[0]
            second = index.refresh([self.library_id], self.encoder, allowed_library_ids=[self.library_id])[0]
            outcome = index.search(
                "query", [self.library_id], 10, self.encoder,
                allowed_library_ids=[self.library_id],
            )
        readers = [call.args[0] for call in snapshots.call_args_list]
        self.assertTrue(readers)
        self.assertEqual(len(readers), len(set(readers)))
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
