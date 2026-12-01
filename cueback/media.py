"""Create bounded previews and stream the source after a clip's out point."""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
import time


def executable(name: str) -> str:
    suffix = '.exe' if os.name == 'nt' else ''
    for directory in (Path(sys.executable).parent, Path(getattr(sys, '_MEIPASS', sys.executable)).parent):
        candidate = directory / (name + suffix)
        if candidate.is_file():
            return str(candidate)
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f'找不到 {name}，请安装 FFmpeg 并将其加入 PATH。')
    return path


# Admit self-contained video containers. Playlists or subtitle demuxers can open additional paths.
INPUT_FORMATS = 'mov,matroska,avi,mpeg,mpegts,mpegvideo,asf,flv,ogg,mxf'
_PLATFORM = os.name
WINDOWS_FD_INPUT = 'fd:'


def file_signature(info):
    return ':'.join(str(value) for value in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


@contextmanager
def pin_source(clip):
    with Path(clip['path']).open('rb') as stream:
        expected = clip.get('file_sig')
        if expected and file_signature(os.fstat(stream.fileno())) != expected:
            raise FileNotFoundError('素材版本已改变。')
        if _PLATFORM == 'posix':
            pinned = dict(clip, path=f'/dev/fd/{stream.fileno()}')
            yield pinned, {'pass_fds': (stream.fileno(),)}
        elif _PLATFORM == 'nt':
            # Windows has no /dev/fd. Pass a duplicate of this exact handle as
            # fd 0; FFmpeg's fd protocol is seekable for regular files.
            pinned = dict(clip, path=WINDOWS_FD_INPUT)
            yield pinned, {'stdin': stream}
        else:
            raise RuntimeError('此平台不支持安全的媒体文件句柄绑定。')
        if expected and (file_signature(os.fstat(stream.fileno())) != expected
                         or file_signature(Path(clip['path']).stat()) != expected):
            raise FileNotFoundError('素材在处理期间已改变。')


def conversion(clip: dict, first_ms: int) -> list[str]:
    path = str(clip['path'])
    if path == WINDOWS_FD_INPUT:
        source = ['-protocol_whitelist', 'fd', '-format_whitelist', INPUT_FORMATS,
                  '-fd', '0', '-i', WINDOWS_FD_INPUT]
    else:
        source = ['-protocol_whitelist', 'file', '-format_whitelist', INPUT_FORMATS,
                  '-i', path]
    return [executable('ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error',
            *source, '-ss', f'{first_ms / 1000:.3f}']


def tracks() -> list[str]:
    return ['-map', '0:V:0', '-map', '0:a:0?', '-sn', '-dn', '-map_metadata', '-1',
            '-vf', 'scale=w=min(1280\\,iw):h=min(720\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,fps=24',
            '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast', '-crf', '22', '-pix_fmt', 'yuv420p',
            '-force_key_frames', 'expr:gte(t,n_forced*2)', '-c:a', 'aac', '-b:a', '96k']


def open_continuation(clip: dict) -> subprocess.Popen:
    if clip['end_ms'] >= clip['duration_ms']:
        raise ValueError('已到原片片尾。')
    # Fragmented MP4 emits the first GOP without materializing the remaining film.
    proc = None
    try:
        with pin_source(clip) as (pinned, kwargs):
            command = conversion(pinned, clip['end_ms']) + tracks() + [
                '-movflags', '+frag_keyframe+empty_moov+default_base_moof', '-frag_duration', '1000000', '-f', 'mp4', 'pipe:1']
            options = {'stdout': subprocess.PIPE, 'stderr': subprocess.DEVNULL,
                       'stdin': subprocess.DEVNULL}
            options.update(kwargs)
            proc = subprocess.Popen(command, **options)
        return proc
    except BaseException:
        if proc is not None:
            proc.kill()
            proc.wait()
            proc.stdout.close()
        raise


class PreviewCache:
    def __init__(self, directory: Path, byte_limit: int = 2 * 1024**3):
        self.root = directory / 'previews-v3'
        self.root.mkdir(parents=True, exist_ok=True)
        self.limit = byte_limit
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='cueback-preview')
        self.lock = Lock()
        self.pending = {}
        self.errors = {}

    def paths(self, clip: dict):
        identity = '\0'.join(str(clip[key]) for key in ('id', 'revision', 'play_start_ms', 'end_ms'))
        key = hashlib.sha256(identity.encode()).hexdigest()
        return key, self.root / f'{key}.mp4', self.root / f'{key}.jpg'

    def prepare(self, clip: dict) -> dict:
        key, movie, poster = self.paths(clip)
        with self.lock:
            if key in self.pending:
                return {'state': 'preparing'}
            if movie.is_file() and poster.is_file():
                os.utime(movie, None)
                return {'state': 'ready'}
            previous = self.errors.get(key)
            if previous and time.monotonic() - previous[0] < 15:
                return {'state': 'error', 'error': previous[1]}
            if len(self.pending) >= 32:
                return {'state': 'preparing'}
            self.pending[key] = True
            self.pool.submit(self._render, clip.copy(), key, movie, poster)
        return {'state': 'preparing'}

    def _render(self, clip, key, movie, poster):
        try:
            with TemporaryDirectory(dir=self.root) as folder:
                output = Path(folder) / 'clip.mp4'
                still = Path(folder) / 'poster.jpg'
                length = (clip['end_ms'] - clip['play_start_ms']) / 1000
                if length <= 0:
                    raise ValueError('片段时间范围无效。')
                with pin_source(clip) as (pinned, kwargs):
                    cmd = conversion(pinned, clip['play_start_ms']) + ['-t', f'{length:.3f}'] + tracks()
                    self._run(cmd + ['-movflags', '+faststart', str(output)], **kwargs)
                self._run([executable('ffmpeg'), '-nostdin', '-v', 'error', '-i', str(output),
                           '-frames:v', '1', '-vf', 'scale=min(640\\,iw):-2', '-threads', '1', str(still)])
                with self.lock:
                    os.replace(still, poster)
                    os.replace(output, movie)
                    self.errors.pop(key, None)
                    self._trim(movie)
        except Exception as exc:
            with self.lock:
                self.errors[key] = (time.monotonic(), str(exc))
                if len(self.errors) > 256:
                    self.errors.pop(next(iter(self.errors)))
        finally:
            with self.lock:
                self.pending.pop(key, None)

    @staticmethod
    def _run(command, **kwargs):
        options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,
                   'stderr': subprocess.PIPE, 'timeout': 180, 'check': False}
        options.update(kwargs)
        result = subprocess.run(command, **options)
        if result.returncode:
            print(result.stderr[-1000:].decode(errors='replace'), file=sys.stderr)
            raise RuntimeError('无法生成此媒体的预览，请检查源片和 FFmpeg 编码器。')

    def _trim(self, keep):
        files = sorted(self.root.glob('*.mp4'), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in self.root.iterdir() if f.is_file())
        for movie in files:
            if total <= self.limit:
                break
            if movie == keep:
                continue
            for path in (movie, movie.with_suffix('.jpg')):
                if path.parent.resolve() != self.root.resolve() or not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                    total -= size
                except PermissionError:  # Windows may still have an open playback handle.
                    pass

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
