"""Create bounded previews and stream the source after a clip's out point."""
from __future__ import annotations

from collections import OrderedDict
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import stat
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
_WINDOWS_LINK_TAGS = frozenset((0xA0000003, 0xA000000C))  # mount point / junction, symlink
_FAST_SEEK_FORMATS = frozenset(('mov', 'mp4', 'm4a', '3gp', '3g2', 'mj2'))
_FAST_SEEK_PREROLL_MS = 1000
_FORMAT_CACHE_LIMIT = 256
_format_cache = OrderedDict()
_format_cache_lock = Lock()
_MAX_PROBE_ALLOC = '134217728'
_MAX_PROBE_STREAMS = '64'
_TRACK_CACHE_LIMIT = 2048
_track_cache = OrderedDict()
_track_cache_lock = Lock()


@dataclass(frozen=True)
class FileMetadata:
    path: Path | None
    st_mode: int
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int


class _FILETIME(ctypes.Structure):
    _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('dwFileAttributes', wintypes.DWORD),
        ('ftCreationTime', _FILETIME),
        ('ftLastAccessTime', _FILETIME),
        ('ftLastWriteTime', _FILETIME),
        ('dwVolumeSerialNumber', wintypes.DWORD),
        ('nFileSizeHigh', wintypes.DWORD),
        ('nFileSizeLow', wintypes.DWORD),
        ('nNumberOfLinks', wintypes.DWORD),
        ('nFileIndexHigh', wintypes.DWORD),
        ('nFileIndexLow', wintypes.DWORD),
    ]


class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [('FileAttributes', wintypes.DWORD), ('ReparseTag', wintypes.DWORD)]


_KERNEL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is None:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
        ]
        kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
        kernel32.GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
        ]
        kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
        kernel32.GetFinalPathNameByHandleW.argtypes = [
            wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        ]
        kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        _KERNEL32 = kernel32
    return _KERNEL32


def _windows_path(path: Path) -> str:
    text = os.path.abspath(os.fspath(path))
    if text.startswith('\\\\?\\'):
        return text
    if text.startswith('\\\\'):
        return '\\\\?\\UNC\\' + text[2:]
    return '\\\\?\\' + text


def _windows_open(path: Path, *, reparse_point=False):
    kernel32 = _kernel32()
    flags = 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS
    if reparse_point:
        flags |= 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
    ctypes.set_last_error(0)
    handle = kernel32.CreateFileW(_windows_path(path), 0x80, 0x7, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _windows_time_ns(value: _FILETIME) -> int:
    ticks = (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
    return (ticks - 116444736000000000) * 100


def _windows_handle_metadata(handle) -> FileMetadata:
    kernel32 = _kernel32()
    info = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if info.dwFileAttributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        tag = _FILE_ATTRIBUTE_TAG_INFO()
        if not kernel32.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
            raise ctypes.WinError(ctypes.get_last_error())
        if tag.ReparseTag in _WINDOWS_LINK_TAGS:
            raise FileNotFoundError('路径含符号链接或目录联接')
    mode = stat.S_IFDIR if info.dwFileAttributes & 0x10 else stat.S_IFREG
    return FileMetadata(
        path=None,
        st_mode=mode,
        st_dev=int(info.dwVolumeSerialNumber),
        st_ino=(int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
        st_size=(int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow),
        st_mtime_ns=_windows_time_ns(info.ftLastWriteTime),
        st_ctime_ns=_windows_time_ns(info.ftCreationTime),
    )


def _windows_final_path(handle) -> Path:
    kernel32 = _kernel32()
    size = 32768
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < size:
            break
        size = length + 1
    text = buffer.value
    if text.startswith('\\\\?\\UNC\\'):
        return Path('\\\\' + text[8:])
    if text.startswith('\\\\?\\'):
        return Path(text[4:])
    return Path(text)


def _windows_path_metadata(path: Path) -> FileMetadata:
    candidate = Path(os.fspath(path))
    if not candidate.is_absolute():
        raise FileNotFoundError('路径不是绝对路径')
    candidate = Path(os.path.abspath(candidate))
    parts = candidate.parts
    current = Path(parts[0])
    for index, part in enumerate(parts):
        if index:
            current /= part
        handle = _windows_open(current, reparse_point=True)
        try:
            info = _windows_handle_metadata(handle)
            if index + 1 < len(parts) and not stat.S_ISDIR(info.st_mode):
                raise FileNotFoundError('路径组件不是目录')
            if index + 1 == len(parts):
                return FileMetadata(_windows_final_path(handle), info.st_mode, info.st_dev, info.st_ino,
                                    info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        finally:
            _kernel32().CloseHandle(handle)
    raise FileNotFoundError('目录或普通文件不可用')


def inspect_path(path: Path, *, directory=False) -> FileMetadata:
    """Return canonical metadata only when no path component is a link or junction."""
    candidate = Path(path)
    if _PLATFORM == 'nt':
        info = _windows_path_metadata(candidate)
    else:
        if (not candidate.is_absolute() or candidate.is_symlink()
                or candidate.resolve(strict=True) != candidate):
            raise FileNotFoundError('路径含符号链接')
        raw = candidate.lstat()
        info = FileMetadata(candidate, raw.st_mode, raw.st_dev, raw.st_ino, raw.st_size,
                            raw.st_mtime_ns, raw.st_ctime_ns)
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode):
        raise FileNotFoundError('目录或普通文件不可用')
    return info


def inspect_handle(stream) -> FileMetadata:
    if _PLATFORM == 'nt':
        import msvcrt
        value = msvcrt.get_osfhandle(stream.fileno())
        if value == -1:
            raise OSError('无效的文件句柄')
        info = _windows_handle_metadata(wintypes.HANDLE(value))
    else:
        raw = os.fstat(stream.fileno())
        info = FileMetadata(None, raw.st_mode, raw.st_dev, raw.st_ino, raw.st_size,
                            raw.st_mtime_ns, raw.st_ctime_ns)
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError('普通文件不可用')
    return info


def file_signature(info):
    return ':'.join(str(value) for value in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


@contextmanager
def pin_source(clip):
    original = Path(clip['path'])
    expected = clip.get('file_sig')
    source = inspect_path(original)
    initial = file_signature(source)
    if expected and initial != expected:
        raise FileNotFoundError('素材版本已改变。')
    with source.path.open('rb') as stream:
        if file_signature(inspect_handle(stream)) != initial:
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
        if (file_signature(inspect_handle(stream)) != initial
                or file_signature(inspect_path(original)) != initial):
            raise FileNotFoundError('素材在处理期间已改变。')


def _input_args(path: Path | str, *before_input: str) -> list[str]:
    path = str(path)
    protocol = 'fd' if path == WINDOWS_FD_INPUT else 'file'
    descriptor = ['-fd', '0'] if protocol == 'fd' else []
    return ['-protocol_whitelist', protocol, '-format_whitelist', INPUT_FORMATS,
            *descriptor, *before_input, '-i', path]


def _ffprobe_command(ffprobe: str, path: Path | str, fields: str, *options: str) -> list[str]:
    return [ffprobe, '-v', 'error', *options, '-show_entries', fields, '-of', 'json', *_input_args(path)]


def _rewind_source(kwargs: dict):
    if stream := kwargs.get('stdin'):
        stream.seek(0)
    elif descriptors := kwargs.get('pass_fds'):
        os.lseek(descriptors[0], 0, os.SEEK_SET)


def _pinned_signature(process_options: dict) -> str:
    if stream := process_options.get('stdin'):
        return file_signature(inspect_handle(stream))
    if descriptors := process_options.get('pass_fds'):
        return file_signature(os.fstat(descriptors[0]))
    raise RuntimeError('缺少已固定的媒体文件句柄。')


def _track_probe_key(path: Path, signature: str | None, ffprobe: str) -> tuple[str, str, str, str] | None:
    """Bind a reusable probe to the exact path, source and FFprobe executable."""
    if not signature or not Path(ffprobe).is_absolute():
        return None
    try:
        info = os.stat(ffprobe)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return str(path), signature, ffprobe, file_signature(info)


def _select_tracks(streams):
    video = next((s['index'] for s in streams if s.get('codec_type') == 'video'
                  and not s.get('disposition', {}).get('attached_pic')), None)
    audio = next((s['index'] for s in streams if s.get('codec_type') == 'audio'), None)
    return video, audio


def _remember_tracks(key: tuple[str, str, str, str], data):
    try:
        streams = data['streams']
        if not isinstance(streams, list) or len(streams) > int(_MAX_PROBE_STREAMS):
            return
        video, audio = _select_tracks(streams)
        if type(video) is not int or video < 0 or (audio is not None and (type(audio) is not int or audio < 0)):
            return
    except (AttributeError, KeyError, TypeError, ValueError):
        return
    with _track_cache_lock:
        _track_cache[key] = video, audio
        _track_cache.move_to_end(key)
        if len(_track_cache) > _TRACK_CACHE_LIMIT:
            _track_cache.popitem(last=False)


def _take_tracks(path: Path, signature: str, ffprobe: str) -> tuple[int, int | None] | None:
    key = _track_probe_key(path, signature, ffprobe)
    if key is not None:
        with _track_cache_lock:
            return _track_cache.pop(key, None)
    return None


def _remember_format(signature: str | None, info: dict):
    if not signature or not info:
        return
    with _format_cache_lock:
        _format_cache[signature] = {field: info[field] for field in ('format_name', 'start_time') if field in info}
        _format_cache.move_to_end(signature)
        if len(_format_cache) > _FORMAT_CACHE_LIMIT:
            _format_cache.popitem(last=False)


def _probe_format(pinned: dict, kwargs: dict):
    signature = pinned.get('file_sig')
    if signature:
        with _format_cache_lock:
            cached = _format_cache.get(signature)
            if cached is not None:
                _format_cache.move_to_end(signature)
        if cached is not None:
            _rewind_source(kwargs)
            return cached

    options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.PIPE,
               'stderr': subprocess.PIPE, 'timeout': 15}
    options.update(kwargs)
    try:
        command = _ffprobe_command(executable('ffprobe'), pinned['path'], 'format=format_name,start_time')
        result = subprocess.run(command, **options)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    finally:
        _rewind_source(kwargs)
    if result.returncode:
        return None
    try:
        info = json.loads(result.stdout)['format']
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    if signature and _pinned_signature(kwargs) != signature:
        raise FileNotFoundError('素材在处理期间已改变。')
    _remember_format(signature, info)
    return info


def _seek_preroll(pinned: dict, kwargs: dict, first_ms: int) -> int | None:
    """Return a validated fast-seek preroll, or None for the conservative path."""
    # Rebase by whole seconds so the 24 fps output grid has the same phase as a full decode.
    seek_ms = (first_ms // 1000) * 1000 - _FAST_SEEK_PREROLL_MS
    if seek_ms <= 0:
        return None
    info = _probe_format(pinned, kwargs)
    if not info:
        return None
    names = {name.strip() for name in str(info.get('format_name', '')).split(',')}
    if not names.intersection(_FAST_SEEK_FORMATS):
        return None
    try:
        start = float(info['start_time'])
    except (KeyError, TypeError, ValueError):
        return None
    if start != 0:
        return None
    return first_ms - seek_ms


def conversion(clip: dict, first_ms: int, *, seek_preroll_ms: int | None = None) -> list[str]:
    source = _input_args(clip['path'])
    command = [executable('ffmpeg'), '-nostdin', '-hide_banner', '-loglevel', 'error']
    if seek_preroll_ms is None:
        return command + source + ['-ss', f'{first_ms / 1000:.3f}']
    seek_ms = max(0, first_ms - seek_preroll_ms)
    trim_ms = first_ms - seek_ms
    return command + [
        '-ss', f'{seek_ms / 1000:.3f}', '-noaccurate_seek', *source,
        '-ss', f'{trim_ms / 1000:.3f}',
    ]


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
            preroll = _seek_preroll(pinned, kwargs, clip['end_ms'])
            command = conversion(pinned, clip['end_ms'], seek_preroll_ms=preroll) + tracks() + [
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
                first_ms = clip['play_start_ms']
                length = (clip['end_ms'] - first_ms) / 1000
                if length <= 0:
                    raise ValueError('片段时间范围无效。')
                with pin_source(clip) as (pinned, kwargs):
                    preroll = _seek_preroll(pinned, kwargs, first_ms)
                    for attempt in (preroll, None) if preroll is not None else (None,):
                        fast = attempt is not None
                        name = 'fast' if fast else 'clip'
                        output = Path(folder) / f'{name}.mp4'
                        still = Path(folder) / f'{name}.jpg'
                        try:
                            command = conversion(pinned, first_ms, seek_preroll_ms=attempt)
                            self._run(command + ['-t', f'{length:.3f}'] + tracks() +
                                      ['-movflags', '+faststart', str(output)], report=not fast, **kwargs)
                            self._run([executable('ffmpeg'), '-nostdin', '-v', 'error', '-i', str(output),
                                       '-frames:v', '1', '-vf', 'scale=min(640\\,iw):-2',
                                       '-threads', '1', str(still)], report=not fast)
                            if not still.is_file() or not still.stat().st_size:
                                raise RuntimeError('该区间没有可用的视频帧。')
                            break
                        except (RuntimeError, subprocess.TimeoutExpired):
                            if not fast:
                                raise
                            _rewind_source(kwargs)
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
    def _run(command, *, report=True, **kwargs):
        options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,
                   'stderr': subprocess.PIPE, 'timeout': 180, 'check': False}
        options.update(kwargs)
        result = subprocess.run(command, **options)
        if result.returncode:
            if report:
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
