"""Score a real local EmbeddingGemma model against the committed storyboard clip.

This small fixture probes cross-modal alignment; it is not a retrieval benchmark.
"""
from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import re
import sys

from cueback.embedding import make_encoder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--sample', type=Path, default=Path(__file__).resolve().parents[1] / 'CueBack-片段播放示例.html')
    args = parser.parse_args()
    html = args.sample.read_text(encoding='utf-8')
    found = re.search(r'<script type="application/json" id="media-library">(.*?)</script>', html, re.S)
    if not found:
        raise ValueError('播放样例缺少媒体数据')
    payload = json.loads(found.group(1))['a']['clip']
    prefix, data = payload.split(',', 1)
    if prefix != 'data:video/mp4;base64':
        raise ValueError('播放样例媒体格式不受支持')
    queries = ['男人和女人深情对视，慢慢靠近，即将亲吻', '两个人站在车站互相看着',
               '两辆赛车在高速公路追逐', '一只白色猫睡在沙发上']
    with TemporaryDirectory(prefix='cueback-scene-eval-') as folder:
        clip = Path(folder) / 'scene.mp4'
        clip.write_bytes(base64.b64decode(data, validate=True))
        encoder = make_encoder(args.model)
        try:
            start = perf_counter()
            # Source preview starts at original 2s; this subrange corresponds to 5–11.5s.
            vector = encoder.encode_clip(clip, 3000, 9500)
            elapsed = perf_counter() - start
            scores = {}
            for query in queries:
                q = encoder.encode_query(query)
                scores[query] = round(sum(a*b for a, b in zip(q, vector)), 4)
            print(json.dumps({'fixture': '原创站台分镜，原片 5–11.5 秒', 'seconds': round(elapsed, 2),
                              'similarity': scores, 'caveat': '单个合成样本，分数不可作为命中率或生产阈值'},
                             ensure_ascii=False, indent=2))
        finally:
            encoder.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
