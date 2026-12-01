"""Exercise the actual local EmbeddingGemma 2 model on synthetic audiovisual clips."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from cueback.embedding import make_encoder
from cueback.media import executable


def fixtures(folder: Path) -> tuple[Path, Path]:
    movie, silent = folder / 'color-tones.mkv', folder / 'color-no-audio.mkv'
    ffmpeg = [executable('ffmpeg'), '-nostdin', '-v', 'error']
    subprocess.run(ffmpeg + [
        '-f', 'lavfi', '-i', 'color=red:s=256x144:r=6:d=2',
        '-f', 'lavfi', '-i', 'color=blue:s=256x144:r=6:d=2',
        '-f', 'lavfi', '-i', 'sine=f=440:r=16000:d=2',
        '-f', 'lavfi', '-i', 'sine=f=880:r=16000:d=2',
        '-filter_complex_threads', '1', '-filter_complex', '[0:v][2:a][1:v][3:a]concat=n=2:v=1:a=1[v][a]',
        '-map', '[v]', '-map', '[a]', '-threads:v', '1', '-c:v', 'mpeg4', '-c:a', 'pcm_s16le', str(movie),
    ], check=True, timeout=30)
    subprocess.run(ffmpeg + [
        '-i', str(movie), '-map', '0:v:0', '-c:v', 'copy', str(silent),
    ], check=True, timeout=30)
    return movie, silent


def dot(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    return math.fsum(x * y for x, y in zip(a, b))


def digest(vector: tuple[float, ...]) -> str:
    return hashlib.sha256(struct.pack(f'<{len(vector)}d', *vector)).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description='用合成有声和无声片段验证真实 CPU 嵌入。')
    parser.add_argument('--model', type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='cueback-model-check-') as directory:
        movie, silent = fixtures(Path(directory))
        started = perf_counter()
        encoder = make_encoder(args.model)
        timings = {'load': perf_counter() - started}
        try:
            vectors = {}
            operations = {
                'red_query': lambda: encoder.encode_query('红色画面'),
                'blue_query': lambda: encoder.encode_query('蓝色画面'),
                'red_clip': lambda: encoder.encode_clip(movie, 0, 2000),
                'blue_clip': lambda: encoder.encode_clip(movie, 2000, 4000),
                'red_silent': lambda: encoder.encode_clip(silent, 0, 2000),
                'red_query_repeat': lambda: encoder.encode_query('红色画面'),
                'red_clip_repeat': lambda: encoder.encode_clip(movie, 0, 2000),
            }
            for key, run in operations.items():
                started = perf_counter()
                vector = run()
                timings[key] = perf_counter() - started
                if len(vector) != 768 or not math.isclose(math.hypot(*vector), 1, abs_tol=1e-7):
                    raise RuntimeError(f'{key} 维数或模长无效。')
                vectors[key] = vector

            scores = {
                name: {color: dot(vectors[name], vectors[color + '_clip']) for color in ('red', 'blue')}
                for name in ('red_query', 'blue_query')
            }
            audio_cosine = dot(vectors['red_clip'], vectors['red_silent'])
            repeat_exact = all(vectors[key] == vectors[key + '_repeat'] for key in ('red_query', 'red_clip'))
            print(json.dumps({
                'dimension': 768, 'fingerprint': encoder.fingerprint, 'repeat_exact': repeat_exact,
                'cosine': scores, 'audio_control_cosine': audio_cosine,
                'vector_sha256_le_float64': {key: digest(value) for key, value in vectors.items()},
                'seconds': {key: round(value, 3) for key, value in timings.items()},
            }, ensure_ascii=False, indent=2))
            if (not repeat_exact or audio_cosine >= 0.999999
                    or scores['red_query']['red'] <= scores['red_query']['blue']
                    or scores['blue_query']['blue'] <= scores['blue_query']['red']):
                raise RuntimeError('合成样本的排序、音轨对照或重复验证失败。')
        finally:
            encoder.close()


if __name__ == '__main__':
    main()
