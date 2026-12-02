#!/usr/bin/env python3
"""Deterministic, model-independent USearch POC benchmark for CueBack."""
from __future__ import annotations

import argparse
import heapq
import json
import math
import os
import platform
import sqlite3
import struct
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cueback.catalog import Catalog, _signature, _stat
from cueback.vector_index import VectorIndex


FINGERPRINT = "synthetic-model-independent-v1"


class MatrixEncoder:
    fingerprint = FINGERPRINT

    def __init__(self, queries):
        self.queries = queries

    def encode_query(self, text):
        return self.queries[int(text.rsplit("-", 1)[1])]


def build_catalog(base: Path, count: int, dimensions: int, seed: int, *, live: bool = False):
    rng = np.random.default_rng(seed)
    matrix = rng.normal(size=(count, dimensions)).astype(np.float32)
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)

    root = base / "root"
    root.mkdir()
    catalog = Catalog(base / "data")
    library_id = catalog.add_library(str(root))["id"]
    windows_per_asset = 128 if live else count
    stride = 16_000 if live else 0
    pack = struct.Struct(f'<{dimensions}f').pack
    with closing(sqlite3.connect(catalog._database)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('INSERT INTO models VALUES (?,?)', (FINGERPRINT, dimensions))
        for first in range(0, count, windows_per_asset):
            length = min(windows_per_asset, count - first)
            asset_id = f'asset-{first}'
            asset_path = root / f'{asset_id}.mp4'
            asset_path.write_bytes(b'synthetic benchmark file identity')
            db.execute('INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)',
                       (asset_id, library_id, asset_path.name, 'synthetic', 'revision-synthetic',
                        _signature(_stat(asset_path)), 'subtitle-synthetic', max(16_000, length * stride)))
            db.executemany('INSERT INTO clips VALUES (?,?,?,?,?,?)',
                           ((f'clip-{first + index:05d}', asset_id, 'window', index * stride,
                             (index + 1) * stride if live else 1_000, '视频时间窗口') for index in range(length)))
            db.executemany('INSERT INTO vectors VALUES (?,?,?)',
                           ((f'clip-{first + index:05d}', FINGERPRINT, pack(*matrix[first + index]))
                            for index in range(length)))
    return catalog, library_id, matrix


def exact_top(matrix: np.ndarray, query: np.ndarray, top: int) -> set[str]:
    scores = matrix @ query
    keys = np.argpartition(-scores, top - 1)[:top]
    return {f"clip-{int(key):05d}" for key in keys}


def catalog_style_semantic_scan(database: Path, library_id: str, fingerprint: str,
                                query: np.ndarray, top: int) -> set[str]:
    """Approximate CueBack's current exact semantic scan: SQLite + Python cosine."""

    unpack = struct.Struct(f"<{len(query)}f").unpack
    unit = tuple(float(value) for value in query)
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        rows = db.execute(
            """SELECT c.id, v.embedding
               FROM assets a
               JOIN clips c ON c.asset_id=a.id
               JOIN vectors v ON v.clip_id=c.id
               WHERE a.library_id=? AND v.fingerprint=? AND c.kind='window'""",
            (library_id, fingerprint),
        )
        scored = (
            (math.fsum(q * value for q, value in zip(unit, unpack(blob))), clip_id)
            for clip_id, blob in rows
        )
        return {clip_id for _, clip_id in heapq.nlargest(top, scored)}


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = max(0, math.ceil(len(ordered) * fraction) - 1)
    return ordered[position]


def compare_catalog_paths(catalog, library_id, encoder, args, backend):
    from cueback.vector_index import LiveCandidates

    index = LiveCandidates(catalog._database)

    class MeasuredCandidates:
        count = 0

        def window_ids(self, db, fingerprint, unit, limit):
            candidates = index.window_ids(db, fingerprint, unit, limit)
            if candidates is None:
                raise RuntimeError('Live index declined the benchmark dataset')
            self.count = len(candidates)
            return candidates

    measured = MeasuredCandidates()
    full_times, live_times, recalls = [], [], []
    try:
        for number in range(args.queries):
            query = f'query-{number}'
            started = time.perf_counter()
            exact = catalog.search(query, [library_id], args.top, encoder)
            full_times.append(time.perf_counter() - started)
            measured.count = 0
            started = time.perf_counter()
            live = catalog.search(query, [library_id], args.top, encoder, candidate_index=measured)
            live_times.append(time.perf_counter() - started)
            if len(exact) != args.top or len(live) != args.top or measured.count < args.top:
                raise RuntimeError('Insufficient results or ANN candidates for a valid top-k comparison')
            recalls.append(len({row['id'] for row in exact} & {row['id'] for row in live}) / args.top)
    finally:
        if close := getattr(index, 'close', None):
            close()
    return {
        'vectors': args.count,
        'dimensions': args.dimensions,
        'queries': args.queries,
        'top_k': args.top,
        'usearch': backend['version'],
        'recall_mean': sum(recalls) / len(recalls),
        'recall_min': min(recalls),
        'exact_p50_ms': percentile(full_times, .50) * 1000,
        'exact_p95_ms': percentile(full_times, .95) * 1000,
        'first_live_ms': live_times[0] * 1000,
        'warm_live_p50_ms': percentile(live_times[1:], .50) * 1000,
        'warm_live_p95_ms': percentile(live_times[1:], .95) * 1000,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=10_000)
    parser.add_argument("--dimensions", type=int, default=768)
    parser.add_argument("--queries", type=int, default=20)
    parser.add_argument("--top", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--json", action="store_true")
    parser.add_argument('--live', action='store_true', help='Compare the two full Catalog.search paths with precomputed query vectors')
    parser.add_argument("--cache", type=Path, help="optional persistent cache directory")
    args = parser.parse_args()
    if min(args.count, args.dimensions, args.queries, args.top) < 1:
        parser.error("count, dimensions, queries and top must be positive")
    if args.top > args.count or (args.live and args.queries < 2):
        parser.error('top must not exceed count, and --live requires at least two queries')

    temporary = None
    if args.cache is None:
        temporary = tempfile.TemporaryDirectory(prefix="cueback-vector-bench-")
        base = Path(temporary.name)
    else:
        base = args.cache.expanduser().resolve()
        base.mkdir(parents=True, exist_ok=True)

    try:
        catalog, library_id, matrix = build_catalog(base, args.count, args.dimensions, args.seed, live=args.live)
        query_matrix = np.random.default_rng(args.seed + 1).normal(
            size=(args.queries, args.dimensions),
        ).astype(np.float32)
        query_matrix /= np.linalg.norm(query_matrix, axis=1, keepdims=True)
        encoder = MatrixEncoder(query_matrix)
        index = VectorIndex(catalog._database, base / "index-cache")
        status = index.backend_status()
        if status["backend"] != "usearch":
            print(f"USearch unavailable: {status['reason']}", file=sys.stderr)
            print("The application fallback remains the catalog's exact retrieval path.")
            return 2
        if args.live:
            # Keep the fixture's matrix out of the timed product path.
            del matrix
            report = compare_catalog_paths(catalog, library_id, encoder, args, status)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        started = time.perf_counter()
        cold_info = index.refresh(
            [library_id], encoder, allowed_library_ids=[library_id], force=True,
        )[0]
        cold_build = time.perf_counter() - started

        started = time.perf_counter()
        hot_info = index.refresh(
            [library_id], encoder, allowed_library_ids=[library_id],
        )[0]
        hot_build = time.perf_counter() - started

        searches = []
        recalls = []
        exact_times = []
        catalog_times = []
        paired_numpy_times = []
        for number in range(args.queries):
            started = time.perf_counter()
            exact = exact_top(matrix, query_matrix[number], args.top)
            exact_times.append(time.perf_counter() - started)

            started = time.perf_counter()
            outcome = index.search(
                f"query-{number}", [library_id], args.top, encoder,
                allowed_library_ids=[library_id], fallback=False,
            )
            searches.append(time.perf_counter() - started)
            approximate = {candidate.clip_id for candidate in outcome.candidates}
            recalls.append(len(exact & approximate) / args.top)
            if number < min(args.queries, 3):
                paired_numpy_times.append(exact_times[-1])
                started = time.perf_counter()
                catalog_exact = catalog_style_semantic_scan(
                    catalog._database, library_id, FINGERPRINT,
                    query_matrix[number], args.top,
                )
                catalog_times.append(time.perf_counter() - started)
                if catalog_exact != exact:
                    raise RuntimeError('NumPy 和 SQLite 参考实现 top-k 不一致，不能直接比较。')

        cold_query = searches[0]
        warm_queries = searches[1:]
        report = {
            "environment": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "cpu_count": os.cpu_count(),
                "usearch": status["version"],
                "numpy": np.__version__,
            },
            "dataset": {
                "vectors": args.count,
                "dimensions": args.dimensions,
                "queries": args.queries,
                "recall_at": args.top,
                "seed": args.seed,
            },
            "recall": {
                "mean": sum(recalls) / len(recalls),
                "min": min(recalls),
                "max": max(recalls),
            },
            "seconds": {
                "cold_build": cold_build,
                "hot_build": hot_build,
                "cold_query": cold_query,
                "warm_query_mean": sum(warm_queries) / len(warm_queries) if warm_queries else 0.0,
                "warm_query_p50": percentile(warm_queries, 0.50),
                "warm_query_p95": percentile(warm_queries, 0.95),
                "exact_baseline_mean": sum(exact_times) / len(exact_times),
                "exact_baseline_p50": percentile(exact_times, 0.50),
                "catalog_style_exact_mean": (
                    sum(catalog_times) / len(catalog_times) if catalog_times else 0.0
                ),
                "catalog_style_exact_samples": len(catalog_times),
                "paired_numpy_exact_mean": sum(paired_numpy_times) / len(paired_numpy_times) if paired_numpy_times else 0.0,
            },
            "index": {
                "cold_cache_hit": cold_info.cache_hit,
                "hot_cache_hit": hot_info.cache_hit,
                "data_digest": cold_info.data_digest,
            },
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print("CueBack vector-index POC (candidate recall, not full catalog ranking)")
            print(
                f"{args.count} vectors x {args.dimensions} dims, {args.queries} queries, "
                f"recall@{args.top}: "
                f"{report['recall']['mean']:.4f} mean / {report['recall']['min']:.4f} min"
            )
            print(
                f"cold build {cold_build * 1000:.1f} ms; hot build/reuse {hot_build * 1000:.1f} ms"
            )
            print(
                f"cold query {cold_query * 1000:.1f} ms; warm query "
                f"{report['seconds']['warm_query_mean'] * 1000:.1f} ms mean "
                f"(p95 {report['seconds']['warm_query_p95'] * 1000:.1f} ms)"
            )
            print(
                "exact NumPy baseline "
                f"{report['seconds']['exact_baseline_mean'] * 1000:.1f} ms mean"
            )
            print(
                "catalog-style exact Python scan "
                f"{report['seconds']['catalog_style_exact_mean'] * 1000:.1f} ms mean "
                f"({len(catalog_times)} samples, semantic stage only)"
            )
            if paired_numpy_times:
                print(f"paired NumPy exact mean {report['seconds']['paired_numpy_exact_mean'] * 1000:.1f} ms "
                      f"on the same {len(catalog_times)} queries; exact top-k sets identical")
            print(
                f"USearch {status['version']}; cold cache hit={cold_info.cache_hit}; "
                f"hot cache hit={hot_info.cache_hit}"
            )
            print("This is a bounded POC, not a production-scale or end-to-end 100x claim.")
        return 0
    finally:
        if temporary is not None:
            temporary.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
