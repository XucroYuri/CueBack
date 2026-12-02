"""Score a real local EmbeddingGemma model against the committed storyboard clip.

This small fixture probes cross-modal alignment; it is not a retrieval benchmark.
"""
from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import subprocess
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
import re
import sys

from cueback.embedding import make_encoder
from cueback.media import executable


def temporal_contrast(folder: Path, source: Path, encoder):
    forward = folder / 'forward.mp4'
    backward = folder / 'backward.mp4'
    ffmpeg = [executable('ffmpeg'), '-nostdin', '-v', 'error']
    encode = ['-an', '-c:v', 'libx264', '-threads', '1', '-qp', '0', '-pix_fmt', 'yuv420p']
    subprocess.run([*ffmpeg, '-i', str(source), '-filter_complex',
                    '[0:v]trim=start=3:end=9.5,setpts=PTS-STARTPTS,fps=1,scale=384:216,split[f][r];[r]reverse[b]',
                    '-map', '[f]', *encode, str(forward), '-map', '[b]', *encode, str(backward)],
                   check=True, timeout=30)

    def frame_hashes(path):
        checksums = subprocess.check_output([*ffmpeg, '-i', str(path), '-f', 'framemd5', '-'],
                                            text=True, timeout=30)
        return [line.rsplit(',', 1)[1].strip() for line in checksums.splitlines() if line and not line.startswith('#')]

    frames = frame_hashes(forward)
    if len(frames) < 2 or frames != frame_hashes(backward)[::-1]:
        raise RuntimeError('正序与逆序素材应包含完全相同的帧')
    end = len(frames) * 1000
    vectors = [encoder.encode_clip(path, 0, end) for path in (forward, backward)]
    queries = ['男主与女主深情对视，慢慢靠近对方，脸越凑越近，即将吻在一起',
               '男人和女人本来脸贴得很近，然后各自向后退，距离越来越远']
    results = []
    for query in queries:
        q = encoder.encode_query(query)
        scores = [sum(a * b for a, b in zip(q, vector)) for vector in vectors]
        results.append({'query': query, 'forward': round(scores[0], 4), 'backward': round(scores[1], 4)})
    return {'identical_frames_in_reverse_order': len(frames), 'scores': results}


def phase_comparison(folder, media, encoder):
    descriptions = {
        'separated': ['两人的脸相隔一段距离，保持距离', '一对男女相距很远、面对面站着', '两个人保持距离，面对面相望'],
        'close': ['两张脸靠得很近，鼻尖快碰到一起', '男人女人面对面，脸离得很近，即将亲吻', '两个人几乎贴着脸'],
    }
    queries = {name: [encoder.encode_query(text) for text in group] for name, group in descriptions.items()}
    report = {}
    for key, title, ranges in (
        ('a', '站台微光', ((3000, 6000), (7000, 9500))),
        ('b', '雨夜窗边', ((2000, 4500), (6000, 8750))),
    ):
        payload = media[key]['clip']
        prefix, data = payload.split(',', 1)
        if prefix != 'data:video/mp4;base64':
            raise ValueError('播放样例媒体格式不受支持')
        clip = folder / f'phase-{key}.mp4'
        clip.write_bytes(base64.b64decode(data, validate=True))
        phases = {}
        for phase, (start, end) in zip(('early', 'late'), ranges):
            vector = encoder.encode_clip(clip, start, end)
            phases[phase] = {label: mean(sum(a * b for a, b in zip(query, vector)) for query in group)
                             for label, group in queries.items()}
        early, late = phases.values()
        direction = (late['close'] - late['separated']) - (early['close'] - early['separated'])
        report[title] = {'ranges_ms_in_preview': ranges, **phases, 'close_margin_change': direction}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--sample', type=Path, default=Path(__file__).resolve().parents[1] / 'CueBack-片段播放示例.html')
    parser.add_argument('--temporal', action='store_true', help='Compare reverse order and early/late state descriptions')
    args = parser.parse_args()
    html = args.sample.read_text(encoding='utf-8')
    found = re.search(r'<script type="application/json" id="media-library">(.*?)</script>', html, re.S)
    if not found:
        raise ValueError('播放样例缺少媒体数据')
    media = json.loads(found.group(1))
    payload = media['a']['clip']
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
            query_vectors = {}
            for query in queries:
                q = encoder.encode_query(query)
                query_vectors[query] = q
                scores[query] = round(sum(a*b for a, b in zip(q, vector)), 4)
            matching = [('原创站台分镜', scores[queries[0]])]
            for color in ('red', 'blue'):
                distractor = Path(folder) / f'{color}.mp4'
                subprocess.run([executable('ffmpeg'), '-nostdin', '-v', 'error', '-f', 'lavfi',
                                '-i', f'color={color}:s=320x180:r=24:d=2', '-c:v', 'libx264',
                                '-threads', '1', '-pix_fmt', 'yuv420p', str(distractor)], check=True)
                encoded = encoder.encode_clip(distractor, 0, 2000)
                matching.append((f'纯色干扰片段 {color}', round(sum(a*b for a, b in zip(query_vectors[queries[0]], encoded)), 4)))
            matching.sort(key=lambda row: row[1], reverse=True)
            report = {'fixture': '原创站台分镜，原片 5–11.5 秒', 'seconds': round(elapsed, 2),
                      'similarity': scores, 'query_ranked_clips': matching}
            if args.temporal:
                report['temporal_contrast'] = temporal_contrast(Path(folder), clip, encoder)
                report['phase_comparison'] = phase_comparison(Path(folder), media, encoder)
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            encoder.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
