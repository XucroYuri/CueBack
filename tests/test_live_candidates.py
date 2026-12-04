from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cueback.catalog as catalog_module
import cueback.vector_index as vector_index
from cueback.catalog import Catalog, _signature, _stat
from cueback.vector_index import LiveCandidates

try:
    import numpy as np
except ImportError:
    np = None


MODEL = "live-v1"
OTHER_MODEL = "live-v2"
RIGHT = (1.0, 0.0)
LEFT = (-1.0, 0.0)
UP = (0.0, 1.0)
DOWN = (0.0, -1.0)


class _CatalogFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.catalog = Catalog(self.base / "data")
        self.database = self.catalog._database
        self.provider = LiveCandidates(self.database)
        self.addCleanup(self.provider.close)

    def connect(self, database=None):
        db = sqlite3.connect(database or self.database, timeout=3)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def add_library(self, name, vectors, *, rowids=None):
        root = self.base / name
        root.mkdir()
        source = root / "asset.mp4"
        source.write_bytes(b"synthetic media")
        library = self.catalog.add_library(str(root))["id"]
        if rowids is None:
            rowids = [None] * len(vectors)
        keys = []
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
                       (name, library, source.name, name, "revision", _signature(_stat(source)), "subtitle", 16000))
            db.execute("INSERT OR IGNORE INTO models VALUES (?,2)", (MODEL,))
            for number, (rowid, vector) in enumerate(zip(rowids, vectors)):
                clip_id = f"{name}-{number}"
                cursor = db.execute("INSERT INTO clips(rowid,id,asset_id,kind,start_ms,end_ms,evidence) "
                                    "VALUES (?,?,?,'window',?,?,?)",
                                    (rowid, clip_id, name, number * 100, number * 100 + 100, "window"))
                keys.append(cursor.lastrowid)
                db.execute("INSERT INTO vectors VALUES (?,?,?)", (clip_id, MODEL, struct.pack("<2f", *vector)))
        return library, tuple(keys)

    def set_vectors(self, name, vectors, *, model=MODEL, database=None):
        with closing(self.connect(database)) as db, db:
            db.executemany("UPDATE vectors SET embedding=? WHERE clip_id=? AND fingerprint=?",
                           ((struct.pack("<2f", *vector), f"{name}-{number}", model)
                            for number, vector in enumerate(vectors)))

    @contextmanager
    def scope(self, *libraries):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            db.execute("CREATE TEMP TABLE scope (id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO scope VALUES (?)", ((library,) for library in libraries))
            # Pin main before the provider, as Catalog.search does while checking roots.
            db.execute("SELECT count(*) FROM main.libraries").fetchone()
            yield db

    def window_ids(self, *libraries, model=MODEL, limit=1, provider=None):
        with self.scope(*libraries) as db:
            return (provider or self.provider).window_ids(db, model, RIGHT, limit)

    def backup(self, source, destination):
        with closing(self.connect(source)) as src, closing(self.connect(destination)) as dst:
            src.backup(dst)

    def generations(self, database=None):
        with closing(self.connect(database)) as db:
            return db.execute("""
                SELECT lg.generation, vg.generation, vg.missing_vectors, r.revision
                FROM library_generations lg JOIN vector_generations vg USING (library_id)
                JOIN library_index_revisions r USING (library_id) WHERE vg.fingerprint=?
            """, (MODEL,)).fetchone()


class DependencyTests(_CatalogFixture):
    def test_missing_usearch_requests_exact_search(self):
        library, _ = self.add_library("library", [RIGHT])
        with patch.dict(sys.modules, {"usearch": None}):
            self.assertIsNone(self.window_ids(library))
        self.assertIsNone(self.provider._observer)


class _FakeIndex:
    def __init__(self, **settings):
        self.vectors = {}

    def __len__(self):
        return len(self.vectors)

    def add(self, keys, vectors, *, threads):
        self.vectors.update((int(key), vector.copy()) for key, vector in zip(keys, vectors))

    def search(self, query, *, count, threads):
        keys = sorted(self.vectors, key=lambda key: (-float(self.vectors[key] @ query), key))
        return SimpleNamespace(keys=np.asarray(keys[:count], dtype=np.uint64))


@unittest.skipIf(np is None, "numpy is needed for the fake USearch backend")
class LiveCandidateTests(_CatalogFixture):
    def setUp(self):
        super().setUp()
        backend = vector_index._Backend(_FakeIndex, np, "fake")
        dependency = patch.object(vector_index, "_load_backend", return_value=(backend, None))
        dependency.start()
        self.addCleanup(dependency.stop)

    def test_candidates_are_partitioned_by_library_and_fingerprint(self):
        allowed, allowed_ids = self.add_library("allowed", [RIGHT, UP] + [LEFT] * 70)
        private, private_ids = self.add_library("private", [RIGHT] * 72)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO models VALUES (?,2)", (OTHER_MODEL,))
            db.executemany("INSERT INTO vectors VALUES (?,?,?)",
                           ((f"allowed-{i}", OTHER_MODEL, struct.pack("<2f", *(RIGHT if i == 1 else LEFT)))
                            for i in range(len(allowed_ids))))
            db.execute("INSERT INTO clips VALUES ('subtitle','allowed','subtitle',0,100,'cue')")
            db.execute("INSERT INTO vectors VALUES ('subtitle',?,?)", (MODEL, struct.pack("<2f", *RIGHT)))

        only_allowed = self.window_ids(allowed)
        self.assertEqual(len(only_allowed), vector_index._LIVE_MIN_CANDIDATES)
        self.assertEqual(only_allowed[0], allowed_ids[0])
        self.assertTrue(all(type(key) is int for key in only_allowed))
        self.assertLessEqual(set(only_allowed), set(allowed_ids))
        both = self.window_ids(allowed, private)
        self.assertEqual(tuple(key for key in both if key in allowed_ids), only_allowed)
        self.assertTrue(set(both).intersection(private_ids))
        with patch.object(vector_index, "_build_live_index", side_effect=AssertionError("rebuilt warm index")):
            self.assertEqual(self.window_ids(allowed), only_allowed)
        self.assertEqual(self.window_ids(allowed, model=OTHER_MODEL)[0], allowed_ids[1])
        self.assertEqual(self.window_ids(), ())

    def test_nonunit_replacement_disables_live_candidates(self):
        library, keys = self.add_library('norms', [RIGHT, UP])
        self.assertEqual(self.window_ids(library), keys)
        for invalid in ((0.0, 0.0), (2.0, 0.0), (float('inf'), 0.0)):
            with self.subTest(vector=invalid):
                self.set_vectors('norms', [RIGHT, invalid])
                self.assertIsNone(self.window_ids(library))
        self.set_vectors('norms', [UP, RIGHT])
        self.assertEqual(self.window_ids(library), keys[::-1])

    def test_rejects_backend_keys_from_another_library(self):
        allowed, _ = self.add_library("allowed", [RIGHT])
        _, private_ids = self.add_library("private", [RIGHT])
        with patch.object(_FakeIndex, "search", return_value=SimpleNamespace(keys=private_ids)):
            self.assertIsNone(self.window_ids(allowed))

    def test_writes_leave_old_snapshot_on_exact_and_rebuild_for_current_snapshot(self):
        library, keys = self.add_library("library", [RIGHT, UP])
        with self.scope(library) as old:
            self.assertEqual(self.provider.window_ids(old, MODEL, RIGHT, 1), keys)
            self.set_vectors("library", [UP, RIGHT])
            self.assertIsNone(self.provider.window_ids(old, MODEL, RIGHT, 1))
        self.assertEqual(self.window_ids(library), keys[::-1])
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM vectors WHERE clip_id='library-1' AND fingerprint=?", (MODEL,))
        self.assertIsNone(self.window_ids(library))
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO vectors VALUES ('library-1',?,?)", (MODEL, struct.pack("<2f", *RIGHT)))
        self.assertEqual(self.window_ids(library), keys[::-1])

    def test_write_during_search_drops_result_even_with_unchanged_file_sample(self):
        library, keys = self.add_library("library", [RIGHT, UP])
        self.assertEqual(self.window_ids(library), keys)
        signature = vector_index._source_signature(self.database)
        original = _FakeIndex.search

        def write_and_search(index, query, *, count, threads):
            self.set_vectors("library", [UP, RIGHT])
            return original(index, query, count=count, threads=threads)

        with patch.object(vector_index, "_source_signature", return_value=signature):
            with patch.object(_FakeIndex, "search", new=write_and_search):
                self.assertIsNone(self.window_ids(library))
        self.assertEqual(self.window_ids(library), keys[::-1])

    def test_backup_restore_recalls_previously_omitted_key_with_same_path_inode_and_counters(self):
        base = [UP] * (vector_index._LIVE_MIN_CANDIDATES + 3)
        library, keys = self.add_library("library", base)
        backup = self.base / "backup.sqlite3"
        self.backup(self.database, backup)
        # Only an omitted window changes. Every previously returned rowid and vector is still valid.
        self.set_vectors("library", [*base[:-1], LEFT])
        self.set_vectors("library", [*base[:-1], RIGHT], database=backup)
        whole = self.generations()
        restored = self.generations(backup)
        self.assertEqual(whole[:3], restored[:3])
        self.assertNotEqual(whole[3], restored[3])
        identity = self.database.stat().st_ino
        with self.scope(library) as old:
            self.assertNotIn(keys[-1], self.provider.window_ids(old, MODEL, RIGHT, 1))
            self.backup(backup, self.database)
            self.assertIsNone(self.provider.window_ids(old, MODEL, RIGHT, 1))
        self.assertEqual(self.database.stat().st_ino, identity)
        self.assertEqual(self.window_ids(library)[0], keys[-1])
        restarted = LiveCandidates(self.database)
        self.addCleanup(restarted.close)
        self.assertEqual(self.window_ids(library, provider=restarted)[0], keys[-1])

    def test_in_place_restore_rechecks_file_signature_with_same_generation_metadata(self):
        library, keys = self.add_library("library", [UP, DOWN])
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=DELETE")
        backup = self.base / "backup.sqlite3"
        self.backup(self.database, backup)
        self.set_vectors("library", [RIGHT, LEFT])
        self.set_vectors("library", [LEFT, RIGHT], database=backup)
        # Emulate a restore from a tool that rewrote vectors and kept all metadata.
        with closing(self.connect(backup)) as db, db:
            db.execute("UPDATE library_index_revisions SET revision=?", (self.generations()[3],))
            with closing(self.connect()) as source:
                schema_version = source.execute("PRAGMA schema_version").fetchone()[0]
            db.execute(f"PRAGMA schema_version={schema_version}")
        self.assertEqual(self.generations(), self.generations(backup))
        self.assertEqual(self.window_ids(library), keys)
        identity = self.database.stat().st_ino
        endpoint = self.database.resolve(strict=True)
        shutil.copyfile(backup, endpoint)
        self.assertEqual(self.database.stat().st_ino, identity)
        self.assertEqual(self.window_ids(library), keys[::-1])

    @unittest.skipIf(os.name == "nt", "Windows prevents replacement while a reader holds the file")
    def test_atomic_database_replacement_reopens_observer_and_rejects_old_reader(self):
        library, keys = self.add_library("library", [UP, DOWN])
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=DELETE")
        backup = self.base / "replacement.sqlite3"
        self.backup(self.database, backup)
        self.set_vectors("library", [RIGHT, LEFT])
        self.set_vectors("library", [LEFT, RIGHT], database=backup)
        with self.scope(library) as old:
            self.assertEqual(self.provider.window_ids(old, MODEL, RIGHT, 1), keys)
            self.assertEqual(self.generations()[:3], self.generations(backup)[:3])
            self.assertEqual(self.database.resolve(), self.base.resolve() / "data" / "catalog.sqlite3")
            os.replace(backup, self.database)
            self.assertIsNone(self.provider.window_ids(old, MODEL, RIGHT, 1))
        self.assertEqual(self.window_ids(library), keys[::-1])

    def test_active_scan_and_invalid_or_missing_vectors_fall_back(self):
        library, keys = self.add_library("library", [RIGHT])
        self.assertEqual(self.window_ids(library), keys)
        with closing(self.connect()) as db, db:
            db.execute("UPDATE libraries SET scan_token='scan' WHERE id=?", (library,))
        self.assertIsNone(self.window_ids(library))
        with closing(self.connect()) as db, db:
            db.execute("UPDATE libraries SET scan_token=NULL WHERE id=?", (library,))
        self.assertEqual(self.window_ids(library), keys)
        for blob in (b"wrong shape", struct.pack("<2f", float("nan"), 0), struct.pack("<2f", 0, 0)):
            with self.subTest(blob=blob):
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE vectors SET embedding=?", (blob,))
                self.assertIsNone(self.window_ids(library))
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM vectors")
            db.execute("UPDATE vector_generations SET missing_vectors=0")
        self.assertIsNone(self.window_ids(library))

    def test_capacity_and_backend_errors_fall_back(self):
        library, _ = self.add_library("library", [RIGHT, UP])
        other, _ = self.add_library("other", [RIGHT])
        with patch.object(vector_index, "_LIVE_MAX_WINDOWS", 1):
            self.assertIsNone(self.window_ids(library))
        with patch.object(vector_index, "_LIVE_MAX_BYTES", 1):
            self.assertIsNone(self.window_ids(library))
        with patch.object(vector_index, "_LIVE_MAX_INDEXES", 1):
            self.assertIsNone(self.window_ids(library, other))
        with patch.object(_FakeIndex, "search", side_effect=RuntimeError("index failure")):
            self.assertIsNone(self.window_ids(library))
        self.assertIsNotNone(self.window_ids(library))

    def test_close_releases_observer(self):
        library, _ = self.add_library("library", [RIGHT])
        self.assertIsNotNone(self.window_ids(library))
        observer = self.provider._observer
        self.provider.close()
        self.provider.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            observer.execute("SELECT 1")
        self.assertIsNone(self.window_ids(library))


@unittest.skipUnless(np is not None and importlib.util.find_spec("usearch") is not None,
                     "native test needs USearch and numpy")
class NativeUSearchTests(_CatalogFixture):
    def test_native_returns_nearest_window_keys_from_authorized_graph(self):
        rowids = [-8, 21, *range(31, 31 + 96)]
        library, keys = self.add_library("library", [RIGHT, UP] + [LEFT] * 96, rowids=rowids)
        private, private_ids = self.add_library("private", [RIGHT] * 98)
        only_allowed = self.window_ids(library)
        self.assertEqual(only_allowed[0], -8)
        self.assertIn(21, only_allowed)
        self.assertEqual(len(only_allowed), vector_index._LIVE_MIN_CANDIDATES)
        self.assertLessEqual(set(only_allowed), set(keys))
        self.assertTrue(set(only_allowed).isdisjoint(private_ids))
        both = self.window_ids(library, private)
        self.assertEqual(tuple(key for key in both if key in keys), only_allowed)

        encoder = SimpleNamespace(fingerprint=MODEL, encode_query=lambda _: RIGHT)
        arguments = ("query", [library], 1, encoder)
        expected = self.catalog.search(*arguments)
        self.assertEqual([result["id"] for result in expected], ["library-0"])
        with patch.object(catalog_module, "_ranked_rows", wraps=catalog_module._ranked_rows) as rank:
            self.assertEqual(self.catalog.search(*arguments, candidate_index=self.provider), expected)
        self.assertEqual(rank.call_count, 1)
        self.assertEqual(rank.call_args.args[-1], only_allowed)
