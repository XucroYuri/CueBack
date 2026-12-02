"""Evaluate a CueBack catalog against locally annotated clip intervals."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from statistics import median
from time import perf_counter

from cueback.catalog import Catalog, _current_path, _root_info, _root_key


@dataclass(frozen=True)
class Reference:
    asset_id: str
    revision: str
    start_ms: int
    end_ms: int
    relevance: int

    def overlap(self, hit):
        if (hit['asset_id'], hit['revision']) != (self.asset_id, self.revision):
            return 0.0
        start, end = hit['start_ms'], hit['end_ms']
        intersection = max(0, min(self.end_ms, end) - max(self.start_ms, start))
        union = max(self.end_ms, end) - min(self.start_ms, start)
        return intersection / union


@dataclass
class Metrics:
    positives: int = 0
    positives_hit: int = 0
    negatives: int = 0
    negatives_with_results: int = 0
    ndcg: list[float] = field(default_factory=list)
    errors: list[tuple[int, int]] = field(default_factory=list)
    seconds: list[float] = field(default_factory=list)

    def add(self, references: list[Reference], results, elapsed, limit):
        self.seconds.append(elapsed)
        if not references:
            self.negatives += 1
            self.negatives_with_results += bool(results)
            return
        self.positives += 1
        remaining = list(references)
        gain = 0.0
        first_match = None
        for rank, hit in enumerate(results, start=1):
            matches = [(ref.relevance, ref.overlap(hit), index) for index, ref in enumerate(remaining)]
            match = max((item for item in matches if item[1] >= .5), default=None)
            if match is None:
                continue
            relevance, _, index = match
            ref = remaining.pop(index)
            gain += (2**relevance - 1) / math.log2(rank + 1)
            if first_match is None:
                first_match = abs(ref.start_ms - hit['start_ms']), abs(ref.end_ms - hit['end_ms'])
        ideal = sorted((ref.relevance for ref in references), reverse=True)[:limit]
        ideal_gain = sum((2**grade - 1) / math.log2(rank + 2) for rank, grade in enumerate(ideal))
        self.ndcg.append(gain / ideal_gain)
        if first_match is not None:
            self.positives_hit += 1
            self.errors.append(first_match)

    def report(self):
        ordered = sorted(self.seconds)
        return {
            'positive_queries': self.positives,
            'queries_with_hit': self.positives_hit,
            'hit_rate': self.positives_hit / self.positives if self.positives else None,
            'ndcg_mean': sum(self.ndcg) / len(self.ndcg) if self.ndcg else None,
            'negative_queries': self.negatives,
            'negative_queries_with_results': self.negatives_with_results,
            'negative_result_rate': self.negatives_with_results / self.negatives if self.negatives else None,
            'start_error_median_ms': median(pair[0] for pair in self.errors) if self.errors else None,
            'end_error_median_ms': median(pair[1] for pair in self.errors) if self.errors else None,
            'catalog_p50_ms': median(ordered) * 1000,
            'catalog_p95_ms': ordered[math.ceil(.95 * len(ordered)) - 1] * 1000,
        }


def load_cases(catalog, path):
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, list) or not raw:
        raise ValueError('标注文件须是非空 JSON 数组。')
    cases = []
    with closing(catalog._connect()) as db:
        db.execute('BEGIN')
        known = set()
        for library_id, root, root_key in db.execute("SELECT id,path,root_key FROM libraries WHERE status='ready'"):
            info = _root_info(Path(root))
            if info is not None and _root_key(info) == root_key:
                known.add(library_id)
        for number, case in enumerate(raw, 1):
            try:
                query, category, scope, references = (case[key] for key in ('query', 'category', 'libraries', 'references'))
                if not all(isinstance(value, str) and value.strip() for value in (query, category)):
                    raise ValueError('query 和 category 须为非空文本。')
                if not isinstance(scope, list) or not scope or any(key not in known for key in scope):
                    raise ValueError('libraries 须为已完成扫描的片库 ID。')
                if not isinstance(references, list):
                    raise ValueError('references 须为数组。')
                refs = []
                for reference in references:
                    lib = reference['library_id']
                    if lib not in scope:
                        raise ValueError('标注片源须属于查询范围。')
                    row = db.execute('''SELECT a.id, a.revision, a.duration_ms, a.relpath, a.file_sig, l.path AS root
                                        FROM assets a JOIN libraries l ON l.id=a.library_id
                                        WHERE a.library_id=? AND a.relpath=?''',
                                     (lib, reference['relpath'])).fetchone()
                    if row is None or row['revision'] != reference['revision']:
                        raise ValueError('找不到标注对应的素材版本。')
                    _current_path(row)
                    start, end, grade = (reference[key] for key in ('start_ms', 'end_ms', 'relevance'))
                    if any(type(value) is not int for value in (start, end, grade)) or not (
                            0 <= start < end <= row['duration_ms'] and grade in (1, 2)):
                        raise ValueError('时间范围或相关度无效。')
                    refs.append(Reference(row['id'], row['revision'], start, end, grade))
                cases.append((query, category, list(dict.fromkeys(scope)), list(dict.fromkeys(refs))))
            except (KeyError, OSError, TypeError, ValueError) as exc:
                raise ValueError(f'第 {number} 条评测记录无效。{exc}') from exc
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--labels', type=Path, required=True)
    parser.add_argument('--model', type=Path)
    parser.add_argument('--vector-index', choices=('exact', 'usearch'), default='exact')
    parser.add_argument('--top', type=int, default=10)
    args = parser.parse_args()
    if args.top < 1:
        parser.error('--top 必须为正整数。')
    if args.vector_index == 'usearch' and args.model is None:
        parser.error('试用 USearch 需要 --model。')
    if not (args.data_dir.expanduser() / 'catalog.sqlite3').is_file():
        parser.error('--data-dir 中缺少已扫描的 catalog.sqlite3。')

    catalog = Catalog(args.data_dir)
    try:
        cases = load_cases(catalog, args.labels)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    groups = defaultdict(Metrics)
    total = Metrics()
    with ExitStack() as stack:
        encoder = None
        index = None
        if args.model:
            from cueback.embedding import make_encoder
            encoder = make_encoder(args.model)
            stack.callback(encoder.close)
            libraries = {library for _, _, scope, _ in cases for library in scope}
            for library in sorted(libraries):
                generation = catalog.generation(library, encoder.fingerprint)
                if generation['missing_vectors'] != 0:
                    parser.error(f'片库 {library} 尚未用该模型完成入库。')
        if args.vector_index == 'usearch':
            from cueback.vector_index import LiveCandidates
            index = LiveCandidates(catalog._database)
            stack.callback(index.close)
        for query, category, scope, refs in cases:
            start = perf_counter()
            results = catalog.search(query, scope, args.top, encoder, candidate_index=index)
            elapsed = perf_counter() - start
            total.add(refs, results, elapsed, args.top)
            groups[category].add(refs, results, elapsed, args.top)
    print(json.dumps({
        'top_k': args.top,
        'minimum_tiou': .5,
        'model_fingerprint': encoder.fingerprint if encoder else None,
        'requested_index': args.vector_index,
        'all': total.report(),
        'by_category': {category: metrics.report() for category, metrics in sorted(groups.items())},
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
