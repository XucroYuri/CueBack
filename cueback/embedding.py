"""Offline EmbeddingGemma 2 queries and timestamped audiovisual clips."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as ReaderTimeout
import hashlib
import io
import json
import math
import os
from importlib.metadata import version
from pathlib import Path
import re
import selectors
import stat
import subprocess
from threading import Lock
from time import monotonic
from types import ModuleType
from typing import TYPE_CHECKING, BinaryIO, Sequence
import wave

from .media import (WINDOWS_FD_INPUT, _MAX_PROBE_ALLOC, _MAX_PROBE_STREAMS, _PLATFORM, _ffprobe_command, _input_args,
                    _pinned_signature, _rewind_source, _select_tracks, _take_tracks, executable,
                    file_signature, inspect_path, pin_source)

if TYPE_CHECKING:
    import litert_lm


_DIMENSION = 768
_QUERY_PREFIX = 'task: search result | query: '
_MAX_QUERY_BYTES = 1536
_MAX_CLIP_MS = 16_000
_MAX_FRAMES = 16
_FRAME_INTERVAL_US = 1_000_000
_FRAME_SIZE = 384
_AUDIO_RATE = 16_000
_VISION_TOKENS = 70
_CONTEXT_TOKENS = 2048
_CPU_THREADS = 2
_MEDIA_TIMEOUT_SECONDS = 60
_MAX_ALLOC = _MAX_PROBE_ALLOC
_MAX_STREAMS = _MAX_PROBE_STREAMS
_MAX_DECODE_PIXELS = '33554432'
_FRAME_BYTES = _FRAME_SIZE * _FRAME_SIZE * 3
_PPM_HEADER = f'P6\n{_FRAME_SIZE} {_FRAME_SIZE}\n255\n'.encode('ascii')
_AUDIO_FILTER = f'aresample={_AUDIO_RATE}:async=1:first_pts=0'
# Use the source display aspect ratio, including non-square source pixels.
_SCALE_WIDTH = f'if(gte(dar,1),{_FRAME_SIZE},max(2,trunc({_FRAME_SIZE}*dar/2)*2))'
_SCALE_HEIGHT = f'if(gte(dar,1),max(2,trunc({_FRAME_SIZE}/dar/2)*2),{_FRAME_SIZE})'
_VIDEO_FILTER = (
    'settb=1/1000000,trim=start_pts=0:end_pts={end_us},'
    f'select=isnan(prev_selected_pts)+gte(pts-prev_selected_pts\\,{_FRAME_INTERVAL_US}),'
    f"scale=w='{_SCALE_WIDTH}':h='{_SCALE_HEIGHT}',"
    f'setsar=1,pad={_FRAME_SIZE}:{_FRAME_SIZE}:(ow-iw)/2:(oh-ih)/2,'
    'format=rgb24,showinfo=checksum=0'
)
_FRAME_PTS = re.compile(rb'\[Parsed_showinfo[^\n]*?\]\s+n:\s*\d+\s+pts:\s*(-?\d+)\s')


class EmbeddingError(RuntimeError):
    """A local model, media tool, or inference failure."""


class _PipeLimitError(Exception):
    pass


def _threaded_pipes(process, output_limit: int, deadline: float) -> tuple[bytes, bytes, int]:
    # Windows selectors do not accept anonymous pipes.
    def read(pipe: BinaryIO, limit: int) -> bytes:
        data = pipe.read(limit + 1)
        if len(data) > limit:
            process.kill()
        return data

    try:
        pool = ThreadPoolExecutor(2)
    except BaseException:
        process.kill()
        raise
    with pool as readers:
        try:
            stdout = readers.submit(read, process.stdout, output_limit)
            stderr = readers.submit(read, process.stderr, 256 * 1024)
            data = stdout.result(timeout=max(0, deadline - monotonic()))
            diagnostics = stderr.result(timeout=max(0, deadline - monotonic()))
            code = process.wait(timeout=max(0, deadline - monotonic()))
        except BaseException:
            process.kill()
            raise
    return data, diagnostics, code


def _selected_pipes(process, output_limit: int, deadline: float) -> tuple[bytes, bytes]:
    # The caller closes both readers after this deadline, even if a descendant holds a write end.
    data, diagnostics = io.BytesIO(), io.BytesIO()
    with selectors.DefaultSelector() as ready:
        for pipe, buffer, limit in ((process.stdout, data, output_limit), (process.stderr, diagnostics, 256 * 1024)):
            os.set_blocking(pipe.fileno(), False)
            ready.register(pipe, selectors.EVENT_READ, (buffer, limit))
        while ready.get_map():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, _MEDIA_TIMEOUT_SECONDS)
            try:
                events = ready.select(remaining)
            except InterruptedError:
                continue
            for key, _ in events:
                buffer, limit = key.data
                try:
                    chunk = os.read(key.fd, min(64 * 1024, limit + 1 - buffer.tell()))
                except (BlockingIOError, InterruptedError):
                    continue
                if not chunk:
                    ready.unregister(key.fileobj)
                else:
                    buffer.write(chunk)
                    if buffer.tell() > limit:
                        raise _PipeLimitError
    return data.getvalue(), diagnostics.getvalue()


def _run(command: list[str], action: str, output_limit: int,
         **process_options) -> tuple[bytes, bytes]:
    try:
        options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.PIPE,
                   'stderr': subprocess.PIPE}
        options.update(process_options)
        with subprocess.Popen(command, **options) as process:
            assert process.stdout is not None and process.stderr is not None
            deadline = monotonic() + _MEDIA_TIMEOUT_SECONDS
            if _PLATFORM == 'posix':
                try:
                    data, diagnostics = _selected_pipes(process, output_limit, deadline)
                    code = process.wait(timeout=max(0, deadline - monotonic()))
                except BaseException:
                    process.kill()
                    raise
            else:
                data, diagnostics, code = _threaded_pipes(process, output_limit, deadline)
    except _PipeLimitError as exc:
        raise EmbeddingError(f'{action}超过输出上限。') from exc
    except (subprocess.TimeoutExpired, ReaderTimeout) as exc:
        raise EmbeddingError(f'{action}超时。') from exc
    except OSError as exc:
        raise EmbeddingError(f'{action}失败。{exc}') from exc
    if len(data) > output_limit or len(diagnostics) > 256 * 1024:
        raise EmbeddingError(f'{action}超过输出上限。')
    if code:
        detail = diagnostics[-1500:].decode('utf-8', errors='replace').strip()
        raise EmbeddingError(f'{action}失败（退出码 {code}）。{detail}')
    return data, diagnostics


def _streams(ffprobe: str, source: Path | str, **process_options) -> tuple[int, int | None]:
    _rewind_source(process_options)
    command = _ffprobe_command(ffprobe, source, 'stream=index,codec_type:stream_disposition=attached_pic',
                               '-max_alloc', _MAX_ALLOC, '-max_streams', _MAX_STREAMS)
    data, diagnostics = _run(command, '探测媒体轨道', 64 * 1024, **process_options)
    if diagnostics.strip():
        raise EmbeddingError(f'媒体探测报告错误。{diagnostics[-1500:].decode(errors="replace").strip()}')
    try:
        video, audio = _select_tracks(json.loads(data)['streams'])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise EmbeddingError('无法解析媒体轨道。') from exc
    if video is None:
        raise EmbeddingError('媒体没有可编码的视频轨道。')
    return video, audio


def _seconds(ms: int) -> str:
    whole, remainder = divmod(ms, 1000)
    return f'{whole}.{remainder:03d}'


def _frames(command: list[str], stream: int, duration_ms: int,
            **process_options) -> list[tuple[str, bytes]]:
    end_us = duration_ms * 1000
    _rewind_source(process_options)
    data, diagnostics = _run(command + [
        '-map', f'0:{stream}', '-vf', _VIDEO_FILTER.format(end_us=end_us),
        '-frames:v', str(_MAX_FRAMES), '-c:v', 'rawvideo', '-threads:v', '1',
        '-fps_mode', 'passthrough', '-f', 'rawvideo', 'pipe:1',
    ], '解码片段画面', _MAX_FRAMES * _FRAME_BYTES, **process_options)
    if not data:
        raise EmbeddingError('指定时间范围内没有解码到视频帧。')
    timestamps = [int(pts) for pts in _FRAME_PTS.findall(diagnostics)]
    if (len(data) != len(timestamps) * _FRAME_BYTES or timestamps != sorted(set(timestamps))
            or timestamps[0] < 0 or timestamps[-1] >= end_us):
        raise EmbeddingError('视频帧与时间戳不匹配。')
    frames = []
    pixels = memoryview(data)
    for index, pts in enumerate(timestamps):
        minutes, seconds = divmod(pts // _FRAME_INTERVAL_US, 60)
        start = index * _FRAME_BYTES
        frames.append((f'{minutes:02d}:{seconds:02d} ', _PPM_HEADER + pixels[start:start + _FRAME_BYTES]))
    return frames


def _audio(command: list[str], stream: int, duration_ms: int,
           **process_options) -> bytes:
    _rewind_source(process_options)
    pcm, diagnostics = _run(command + [
        '-map', f'0:{stream}', '-t', _seconds(duration_ms), '-af', _AUDIO_FILTER,
        '-ac', '1', '-ar', str(_AUDIO_RATE), '-c:a', 'pcm_s16le', '-f', 's16le', 'pipe:1',
    ], '解码片段音频', duration_ms * _AUDIO_RATE * 2 // 1000, **process_options)
    if diagnostics.strip():
        raise EmbeddingError(f'音轨解码报告错误。{diagnostics[-1500:].decode(errors="replace").strip()}')
    if not pcm or len(pcm) % 2:
        raise EmbeddingError('媒体声明了音轨，但指定时间范围内没有有效的音频样本。')
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setparams((1, 2, _AUDIO_RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(pcm)
    return buffer.getvalue()


class _Encoder:
    _catalog_clip_protocol = 1

    def __init__(self, native: litert_lm.EmbeddingEngine, api: ModuleType, fingerprint: str,
                 ffmpeg: str, ffprobe: str):
        self._native: litert_lm.EmbeddingEngine | None = native
        self._api = api
        self._lock = Lock()
        self._fingerprint = fingerprint
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self._options = api.EmbeddingOptions(
            normalize=False, insert_special_tokens=True, output_size=_DIMENSION,
            input_overflow_strategy=api.InputOverflowStrategy.ERROR,
            vision_tokens_per_image=_VISION_TOKENS,
        )

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def close(self) -> None:
        with self._lock:
            if self._native is not None:
                self._native.close()
                self._native = None

    def _engine(self) -> litert_lm.EmbeddingEngine:
        if self._native is None:
            raise EmbeddingError('EmbeddingGemma 2 编码器已关闭。')
        return self._native

    def _encode(self, contents: str | Sequence[str | litert_lm.Content]) -> tuple[float, ...]:
        engine = self._engine()
        try:
            vector = engine.compute_embedding(contents=contents, options=self._options).embedding
        except RuntimeError as exc:
            raise EmbeddingError(f'EmbeddingGemma 2 推理失败。{exc}') from exc
        if len(vector) != _DIMENSION:
            raise EmbeddingError(f'模型返回了 {len(vector)} 维向量，期望 {_DIMENSION} 维。')
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            raise EmbeddingError('模型返回了无效向量。')
        return tuple(value / norm for value in vector)

    def encode_query(self, text: str) -> tuple[float, ...]:
        if not isinstance(text, str):
            raise TypeError('查询必须为字符串。')
        if len(text) > _MAX_QUERY_BYTES or len(text.encode('utf-8')) > _MAX_QUERY_BYTES:
            raise ValueError(f'查询的 UTF-8 长度最多为 {_MAX_QUERY_BYTES} 字节。')
        text = text.strip()
        if not text or '\0' in text:
            raise ValueError('请输入非空且不含空字节的查询。')
        with self._lock:
            return self._encode(_QUERY_PREFIX + text)

    def encode_clip(self, path: Path, start_ms: int, end_ms: int) -> tuple[float, ...]:
        return self._encode_clip(path, start_ms, end_ms, None)

    def _encode_clip_for_catalog(self, path: Path, start_ms: int, end_ms: int, *,
                                 expected_file_sig: str) -> tuple[float, ...]:
        if not isinstance(expected_file_sig, str) or not expected_file_sig:
            raise ValueError('catalog 必须提供非空的素材签名。')
        return self._encode_clip(path, start_ms, end_ms, expected_file_sig)

    def _encode_clip(self, path: Path, start_ms: int, end_ms: int,
                     expected_file_sig: str | None) -> tuple[float, ...]:
        if (type(start_ms) is not int or type(end_ms) is not int
                or not 0 <= start_ms < end_ms <= (2**63 - 1) // 1000
                or end_ms - start_ms > _MAX_CLIP_MS):
            raise ValueError(f'片段需使用非负整数毫秒，且时长在 1–{_MAX_CLIP_MS} 毫秒内。')
        path = _local_file(path)
        duration_ms = end_ms - start_ms
        clip = {'path': str(path)}
        if expected_file_sig is not None:
            clip['file_sig'] = expected_file_sig
        with self._lock:
            self._engine()
            try:
                with pin_source(clip) as (pinned, process_options):
                    source_signature = _pinned_signature(process_options)
                    if expected_file_sig is not None and source_signature != expected_file_sig:
                        raise FileNotFoundError('素材版本已改变。')
                    tracks = (_take_tracks(path, source_signature, self._ffprobe)
                              if expected_file_sig is not None else None)
                    video, audio = tracks if tracks is not None else _streams(
                        self._ffprobe, pinned['path'], **process_options)
                    decode_args = [
                        '-nostdin', '-hide_banner', '-nostats', '-xerror',
                        '-max_alloc', _MAX_ALLOC, '-filter_threads', '1',
                        '-max_streams', _MAX_STREAMS, '-threads', '1',
                        '-max_pixels', _MAX_DECODE_PIXELS, '-err_detect', 'explode',
                        *_input_args(pinned['path'], '-ss', _seconds(start_ms)),
                    ]
                    frames = _frames(
                        [self._ffmpeg, '-v', 'info', *decode_args], video, duration_ms,
                        **process_options)
                    wav = None
                    if audio is not None:
                        wav = _audio(
                            [self._ffmpeg, '-v', 'error', *decode_args], audio, duration_ms,
                            **process_options)
                    if (_pinned_signature(process_options) != source_signature
                            or file_signature(inspect_path(path)) != source_signature):
                        raise FileNotFoundError('素材在处理期间已改变。')
                    parts: list[str | litert_lm.Content] = []
                    for timestamp, image in frames:
                        parts.extend((timestamp, self._api.Content.ImageBytes(image)))
                    if wav is not None:
                        parts.append(self._api.Content.AudioBytes(wav))
                    return self._encode(parts)
            except (FileNotFoundError, PermissionError) as exc:
                raise EmbeddingError(f'素材在解码期间发生变化。{exc}') from exc


def _local_file(path: str | Path) -> Path:
    path = Path(path).expanduser().resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f'需要本地普通文件。{path}')
    return path


def _file_state(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _model_digest(path: Path) -> str:
    with path.open('rb') as file:
        signature = file.read(8)
        if signature != b'LITERTLM':
            raise EmbeddingError('权重没有有效的 LiteRT-LM 文件头。')
        digest = hashlib.sha256(signature)
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def make_encoder(model_path: str | Path, *, backend: str = 'cpu') -> _Encoder:
    """Load a local multimodal .litertlm model on the selected backend."""
    if not isinstance(backend, str) or backend not in ('cpu', 'gpu'):
        raise ValueError('模型后端须为 cpu 或 gpu。')
    path = _local_file(model_path)
    if path.suffix.lower() != '.litertlm':
        raise ValueError('请提供本机 EmbeddingGemma 2 .litertlm 权重文件路径。')
    try:
        import litert_lm as api
        runtime_version = version('litert-lm-api')
    except (ImportError, OSError) as exc:
        raise EmbeddingError('无法加载 LiteRT-LM Python API。请安装 requirements-model.txt。') from exc

    ffmpeg, ffprobe = executable('ffmpeg'), executable('ffprobe')
    model_state = _file_state(path)
    identity = {
        'preprocess': 1,  # Advance when timestamp, track, or normalization semantics change.
        'model_sha256': _model_digest(path),
        'litert_lm_api': runtime_version,
        'backend': backend,
        'ffmpeg': _run([ffmpeg, '-version'], '检查 FFmpeg 版本', 16 * 1024)[0].decode(errors='replace'),
        'ffprobe': _run([ffprobe, '-version'], '检查 FFprobe 版本', 16 * 1024)[0].decode(errors='replace'),
        'clip_limit_ms': _MAX_CLIP_MS,
        'max_frames': _MAX_FRAMES,
        'query_prefix': _QUERY_PREFIX,
        'query_limit_bytes': _MAX_QUERY_BYTES,
        'video_filter': _VIDEO_FILTER,
        'audio_filter': _AUDIO_FILTER,
        'vision_tokens': _VISION_TOKENS,
        'context_tokens': _CONTEXT_TOKENS,
        'dimension': _DIMENSION,
    }
    if backend == 'cpu':
        # Keep existing CPU vectors addressable under the same fingerprint.
        identity['threads'] = _CPU_THREADS
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode('utf-8')).hexdigest()
    if _file_state(path) != model_state:
        raise EmbeddingError('权重在计算指纹期间发生变化。')
    try:
        with api.ModelInfo(path) as info:
            capabilities = info.input_modalities
            if (info.embedding is None or info.embedding.dimension != _DIMENSION
                    or not (capabilities.text and capabilities.vision and capabilities.audio)):
                raise EmbeddingError('模型必须支持文本、图像和音频，并输出 768 维嵌入。')
        if backend == 'gpu':
            compute = vision = audio = api.Backend.GPU()
        else:
            compute = api.Backend.CPU(thread_count=_CPU_THREADS)
            vision = api.Backend.CPU()
            audio = api.Backend.CPU(thread_count=_CPU_THREADS)
        native = api.EmbeddingEngine(
            model_path=str(path), backend=compute, vision_backend=vision, audio_backend=audio,
            cache_dir=':nocache', max_input_length=_CONTEXT_TOKENS, vision_tokens_per_image=_VISION_TOKENS,
        )
    except (OSError, RuntimeError) as exc:
        raise EmbeddingError(f'无法从本地权重初始化 EmbeddingGemma 2。{exc}') from exc
    try:
        if _file_state(path) != model_state:
            raise EmbeddingError('权重在加载期间发生变化。')
        return _Encoder(native, api, f'embeddinggemma2-litert-{backend}:{fingerprint}', ffmpeg, ffprobe)
    except BaseException:
        native.close()
        raise
