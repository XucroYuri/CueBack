"""Same-origin API and media transport for the CueBack desktop and team clients."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import ctypes
import hmac
import os
import secrets
import stat
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import json
import mimetypes
from pathlib import Path
import re
import sqlite3
from threading import BoundedSemaphore, Condition, Lock
import sys
from urllib.parse import parse_qs, urlsplit

from . import __version__, account_routes
from .access import Access, digest
from .browse import browse_page
from .catalog import Catalog, ModelError, _fingerprint, _id, _LIBRARY, _root_key
from .grants import StaleGrants
from .index_checkpoint import WindowCheckpoints
from .scan_jobs import ScanJobs
from .media import (PreviewCache, _kernel32, _windows_final_path, _windows_handle_metadata, _windows_open, _windows_path,
                    file_signature, inspect_handle, inspect_path, open_continuation)


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def full_manager(user):
    return user.manage and '*' in user.libraries


def directory_changed():
    return APIError(409, '目录不可读取、已更换或已失效。请检查挂载和读取权限，再重新选择。')


def valid_directory_path(path):
    return (path.is_absolute() and '..' not in path.parts and '\0' not in str(path)
            and (os.name == 'nt' or path.anchor == '/'))


@contextmanager
def open_directory(path, root=None, root_key=None):
    """Walk from the anchor without following links, checking the grant on that same walk."""
    if not valid_directory_path(path):
        raise APIError(400, '请输入不含上级引用的绝对目录路径。')
    if root is not None and (root_key is None or not path.is_relative_to(root)):
        raise directory_changed()
    if os.name != 'nt' and not (hasattr(os, 'O_NOFOLLOW') and os.open in os.supports_dir_fd and os.scandir in os.supports_fd):
        raise APIError(501, '当前服务平台不支持安全浏览目录。')
    current = Path(path.anchor)
    with ExitStack() as stack:
        fd = None
        try:
            for index, part in enumerate(path.parts):
                if index:
                    current /= part
                if os.name == 'nt':
                    # Keep every ancestor open without write/delete sharing while enumerating by name.
                    kernel = _kernel32()
                    handle = kernel.CreateFileW(_windows_path(current), 0x80, 1, None, 3, 0x02200000, None)
                    if handle == ctypes.c_void_p(-1).value:
                        raise ctypes.WinError(ctypes.get_last_error())
                    stack.callback(kernel.CloseHandle, handle)
                    info = _windows_handle_metadata(handle)
                    if (not stat.S_ISDIR(info.st_mode) or current.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or _windows_final_path(handle) != current):
                        raise directory_changed()
                else:
                    access = os.O_RDONLY if current == path else getattr(os, 'O_PATH', os.O_RDONLY)
                    child = os.open(part, access | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    if fd is not None:
                        os.close(fd)
                    fd = child
                    info = os.fstat(fd)
                if current == root and _root_key(info) != root_key:
                    raise directory_changed()
            if not info.st_ino:
                raise directory_changed()
            yield path if os.name == 'nt' else fd, info
        except OSError as exc:
            raise directory_changed() from exc
        finally:
            if fd is not None:
                os.close(fd)


class TeamDirectories:
    page_size = 60
    entry_limit = 300

    def __init__(self, access):
        self.access = access
        self.secret = secrets.token_bytes(32)
        self.pins = {}
        self.lock = Lock()
        self.roots()  # Bind configured roots before accepting the first request.

    def roots(self):
        with self.lock:
            paths = dict.fromkeys(Path(raw) for raw in self.access.settings().get('roots', []))
            for path in self.pins.keys() - paths.keys():
                self.pins.pop(path)[1].close()
            for path in paths.keys() - self.pins.keys():
                pin = ExitStack()
                key = None
                try:
                    with open_directory(path) as (directory, info):
                        # A live handle stops the filesystem from recycling this root's ID.
                        if os.name == 'nt':
                            pin.callback(_kernel32().CloseHandle, _windows_open(path, reparse_point=True))
                        else:
                            pin.callback(os.close, os.dup(directory))
                        key = _root_key(info)
                except (APIError, OSError):
                    pass  # An initially missing root must not enroll an unrelated mount later.
                self.pins[path] = (key, pin)
            return {path: self.pins[path][0] for path in paths}

    def close(self):
        with self.lock:
            for _, pin in self.pins.values():
                pin.close()
            self.pins.clear()

    @staticmethod
    def matching_root(path, roots):
        return max((root for root in roots if path.is_relative_to(root)), key=lambda r: len(r.parts), default=None)

    def reference(self, path, info, root_key):
        identity = f'{root_key}:{_root_key(info)}:{info.st_ctime_ns}'.encode()
        key = hmac.digest(self.secret, os.fsencode(path) + b'\0' + identity, 'sha256').hex()
        return {'name': path.name or str(path), 'path': str(path), 'key': key}

    @contextmanager
    def checked(self, path, key=None):
        if not valid_directory_path(path):
            raise APIError(400, '请输入不含上级引用的绝对目录路径。')
        roots = self.roots()
        root = self.matching_root(path, roots)
        if root is None:
            raise APIError(403, '该目录不在服务允许的媒体目录内。')
        with open_directory(path, root, roots[root]) as (directory, info):
            ref = self.reference(path, info, roots[root])
            if key is not None and key != ref['key']:
                raise directory_changed()
            yield directory, info, ref, roots
            # The held directory may have been renamed while we were enumerating it.
            current_roots = self.roots()
            if self.matching_root(path, current_roots) != root or current_roots[root] != roots[root]:
                raise directory_changed()
            with open_directory(path, root, roots[root]) as (_, current):
                if self.reference(path, current, roots[root])['key'] != ref['key']:
                    raise directory_changed()

    @staticmethod
    def selection(folder):
        if not isinstance(folder, dict) or not isinstance(folder.get('path'), str) or not isinstance(folder.get('key'), str):
            raise APIError(400, '请重新选择文件夹。')
        return Path(folder['path']), folder['key']

    def list_children(self, path, directory, roots):
        folders = []
        truncated = False
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= self.entry_limit or len(folders) >= self.page_size:
                    truncated = True
                    break
                try:
                    entry.name.encode('utf-8')
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    child = path / entry.name
                    if os.name == 'nt':
                        if child.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        info = inspect_path(child, directory=True)
                    else:
                        info = entry.stat(follow_symlinks=False)
                    if info.st_ino and stat.S_ISDIR(info.st_mode):
                        root_key = roots[self.matching_root(child, roots)]
                        if root_key is not None and (child not in roots or root_key == _root_key(info)):
                            folders.append(self.reference(child, info, root_key))
                except (OSError, UnicodeError):
                    continue
        return sorted(folders, key=lambda item: item['name'].casefold()), truncated

    def browse(self, request):
        if 'folder' not in request:
            offset = request.get('offset', 0)
            if type(offset) is not int or offset < 0 or set(request) - {'offset'}:
                raise APIError(400, '目录列表参数无效。')
            roots = list(self.roots())
            folders, unavailable = [], 0
            for root in roots[offset:offset + self.page_size]:
                try:
                    with self.checked(root) as (_, _, ref, _):
                        pass
                    folders.append(ref)
                except APIError:
                    unavailable += 1
            end = offset + self.page_size
            return {'current': None, 'folders': folders, 'unavailable': unavailable,
                    'next_offset': end if end < len(roots) else None}
        path, key = self.selection(request['folder'])
        if set(request) - {'folder', 'child'}:
            raise APIError(400, '目录列表参数无效。')
        with self.checked(path, key) as (directory, _, current, roots):
            if 'child' in request:
                name = request['child']
                if (not isinstance(name, str) or not name or name in ('.', '..') or Path(name).anchor
                        or '/' in name or '\\' in name or '\0' in name):
                    raise APIError(400, '请输入一个直接子文件夹的完整名称。')
                path = path / name
                with self.checked(path) as (child, _, current, child_roots):
                    folders, truncated = self.list_children(path, child, child_roots)
            else:
                folders, truncated = self.list_children(path, directory, roots)
        return {'current': current, 'folders': folders, 'truncated': truncated}

    @contextmanager
    def registered(self, catalog, library_id):
        query = 'SELECT path, root_key FROM libraries WHERE id=?'
        with closing(catalog._connect()) as db:
            row = db.execute(query, (library_id,)).fetchone()
            if row is None:
                raise KeyError(library_id)
            try:
                with self.checked(Path(row['path'])) as (directory, info, _, _):
                    if _root_key(info) != row['root_key']:
                        raise directory_changed()
                    with os.scandir(directory):
                        pass
                    yield row['root_key']
            except APIError as exc:
                if exc.status in (400, 403, 409):
                    raise KeyError(library_id) from exc
                raise
            if db.execute(query, (library_id,)).fetchone() != row:
                raise KeyError(library_id)

    def register(self, catalog, path, key, principal):
        # Publish the verified handle's identity in the same transaction as the final path check.
        # Catalog.scan enforces this stored identity even if the mount changes after commit.
        with closing(catalog._connect()) as db, db:
            with self.checked(path, key) as (directory, info, _, _):
                with os.scandir(directory):
                    pass
                library_id = _id('library', os.path.normcase(str(path)))
                db.execute('INSERT OR IGNORE INTO libraries(id,path,name,root_key) VALUES (?,?,?,?)',
                           (library_id, str(path), path.name or str(path), _root_key(info)))
                if db.execute('SELECT root_key FROM libraries WHERE id=?', (library_id,)).fetchone()[0] != _root_key(info):
                    raise directory_changed()
                library = dict(db.execute(_LIBRARY + ' WHERE l.id=?', (library_id,)).fetchone())
            if not full_manager(principal()):
                raise PermissionError()
        return library


@contextmanager
def _encoders(encoder, query_encoder, model_path, separate_query_model):
    """Own both instances from acquisition through the last in-flight operation."""
    try:
        if model_path is not None:
            if encoder is not None or query_encoder is not None:
                raise ValueError('模型路径和已加载的编码器只能选择一种。')
            from .embedding import make_encoder
            try:
                weights = Path(model_path).expanduser().resolve(strict=True)
                encoder = make_encoder(weights)
                if separate_query_model:
                    query_encoder = make_encoder(weights)
            except Exception:
                # Native loader errors may contain the private weights path.
                role = '建库' if encoder is None else '独立查询'
                raise RuntimeError(f'{role}模型加载失败。请检查本机权重、运行时和可用内存。') from None
        if separate_query_model and (query_encoder is None or query_encoder is encoder):
            raise ValueError('独立查询模式需要建库和查询各有一个模型实例。')
        if query_encoder is not None and query_encoder is not encoder:
            if encoder is None:
                raise ValueError('独立查询模型需要同时提供建库模型。')
            if _fingerprint(query_encoder) != _fingerprint(encoder):
                raise ValueError('建库模型与独立查询模型的指纹不一致。')
        yield encoder, encoder if query_encoder is None else query_encoder
    finally:
        with ExitStack() as cleanup:
            instances = (encoder,) if query_encoder is encoder else (encoder, query_encoder)
            for instance in instances:
                close = getattr(instance, 'close', None)
                if callable(close):
                    cleanup.callback(_close_encoder, close)


def _close_encoder(close):
    try:
        close()
    except Exception:
        raise RuntimeError('模型关闭失败。') from None


class Application:
    def __init__(self, data_dir: Path, team_config=None, encoder=None, *, query_encoder=None,
                 vector_index=False, model_path=None, separate_query_model=False, scan_interval=0):
        with ExitStack() as resources:
            self.encoder, self.query_encoder = resources.enter_context(
                _encoders(encoder, query_encoder, model_path, separate_query_model))
            data_dir.mkdir(parents=True, exist_ok=True)
            self.data_dir = data_dir.resolve()
            self.access = Access(team_config, self.data_dir / 'grants.sqlite3')
            self.directories = TeamDirectories(self.access)
            resources.callback(self.directories.close)
            self.catalog = Catalog(data_dir)
            self.previews = PreviewCache(data_dir)
            resources.callback(self.previews.close)
            self.candidate_index = None
            if vector_index and self.encoder is not None:
                from .vector_index import LiveCandidates
                self.candidate_index = LiveCandidates(self.data_dir / 'catalog.sqlite3', background=True)
                resources.callback(self.candidate_index.close)
                for library_id in self._scan_libraries():
                    self.candidate_index.enqueue(library_id, _fingerprint(self.encoder))
            self.checkpoints = WindowCheckpoints(self.data_dir / 'scan-jobs.sqlite3')
            self.scan_jobs = ScanJobs(self.data_dir / 'scan-jobs.sqlite3', self._scan_library,
                                      list_libraries=self._scan_libraries, interval_seconds=scan_interval)
            resources.callback(self.scan_jobs.stop)
            self.lock = Lock()
            self._idle = Condition(self.lock)
            self._close_lock = Lock()
            self._closing = False
            self._active_searches = 0
            self.streams = BoundedSemaphore(4)
            self.login_slots = BoundedSemaphore(4)
            self.favorites = data_dir / 'favorites.sqlite3'
            with closing(self.favorite_db()) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS favorite (owner TEXT, clip TEXT, library TEXT, PRIMARY KEY(owner,clip))')
            self.scan_jobs.start(wait_for_owner=True)
            self._resources = resources.pop_all()

    @property
    def query_model_mode(self):
        if self.encoder is None:
            return 'none'
        return 'shared' if self.query_encoder is self.encoder else 'separate'

    def favorite_db(self):
        return sqlite3.connect(self.favorites, timeout=10)

    def _scan_libraries(self):
        return (row['id'] for row in self.catalog.libraries(details=False))

    def _scan_library(self, library_id, report_progress, *, source):
        try:
            if self.access.config:
                library = next((row for row in self.catalog.libraries(details=False) if row['id'] == library_id), None)
                if library is None:
                    raise KeyError(library_id)
                with self.directories.checked(Path(library['path'])):
                    pass
            result = self.catalog.scan(library_id, encoder=self.encoder, progress=report_progress,
                                       checkpoints=self.checkpoints, prune_missing=not self.access.config)
        except ModelError:
            detail = '视频模型编码失败。'
            print(f'索引任务失败 {library_id}: {detail}', file=sys.stderr, flush=True)
            raise ModelError(detail) from None
        if self.candidate_index is not None and result['status'] == 'ready':
            self.candidate_index.enqueue(library_id, _fingerprint(self.encoder))
        return result

    def scan(self, library_id):
        with self.lock:
            if self._closing:
                raise APIError(503, '服务正在关闭。')
            return self.scan_jobs.enqueue(library_id)

    def search(self, query, library_ids, limit):
        with self._idle:
            if self._closing:
                raise APIError(503, '服务正在关闭。')
            self._active_searches += 1
        try:
            return self.catalog.search(query, library_ids, limit, encoder=self.query_encoder,
                                       candidate_index=self.candidate_index)
        finally:
            with self._idle:
                self._active_searches -= 1
                if not self._active_searches:
                    self._idle.notify_all()

    def close(self):
        # HTTP request threads are daemons. Drain admitted searches before releasing
        # their index/encoder. The scan worker stops at a persisted checkpoint.
        with self._close_lock:
            with self._idle:
                self._closing = True
                self._idle.wait_for(lambda: self._active_searches == 0)
            self._resources.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app, public_url=None, *, stop_requested=None):
        self.app = app
        self.stop_requested = stop_requested
        if ':' in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)
        host, port = self.server_address[:2]
        bound_address = f'[{host}]:{port}' if ':' in host else f'{host}:{port}'
        self.public_url = public_url.rstrip('/') if public_url else f'http://{bound_address}'
        self.origin = urlsplit(self.public_url)
        self.hosts = {self.origin.netloc.lower(), bound_address.lower()}
        if host in ('127.0.0.1', 'localhost'):
            self.hosts.add(f'localhost:{port}')

    def service_actions(self):
        # Check at a safe point in serve_forever, outside request dispatch.
        if self.stop_requested is not None and self.stop_requested():
            raise KeyboardInterrupt


def byte_range(value, size):
    if not value:
        return 0, size, False
    match = re.fullmatch(r'bytes=(\d*)-(\d*)', value.strip())
    if not match or not any(match.groups()) or size == 0:
        raise ValueError()
    left, right = match.groups()
    if left:
        start = int(left)
        stop = min(size, int(right) + 1) if right else size
    else:
        start, stop = max(0, size - int(right)), size
    if start >= stop or start >= size:
        raise ValueError()
    return start, stop, True


class Handler(BaseHTTPRequestHandler):
    server_version = 'CueBack/' + __version__
    sys_version = ''
    timeout = 60

    def log_message(self, format, *args):
        # Launch URLs carry a one-use credential. Keep request paths out of logs.
        pass

    @property
    def app(self):
        return self.server.app

    def end_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'private, no-store')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        connect = "'self'" if self.app.access.config else "'self' ipc: http://ipc.localhost https://ipc.localhost"
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; media-src 'self' blob:; "
                         f"connect-src {connect}; frame-src 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        super().end_headers()

    def reply(self, status, body=None, headers=None):
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else b''
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def file(self, path, media_type=None, clip=None):
        source = inspect_path(Path(path)).path if clip else Path(path)
        with source.open('rb') as stream:
            info = inspect_handle(stream)
            if clip and clip['file_sig'] != file_signature(info):
                raise FileNotFoundError('素材版本已改变。')
            size = info.st_size
            tag = f'"{size:x}-{info.st_mtime_ns:x}"'
            request_range = self.headers.get('Range') if self.headers.get('If-Range', tag) == tag else None
            try:
                start, stop, partial = byte_range(request_range, size)
            except ValueError:
                return self.reply(416, headers={'Content-Range': f'bytes */{size}'})
            self.send_response(206 if partial else 200)
            self.send_header('Content-Type', media_type or mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
            self.send_header('Content-Length', str(stop-start))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('ETag', tag)
            if partial:
                self.send_header('Content-Range', f'bytes {start}-{stop-1}/{size}')
            self.end_headers()
            if self.command == 'HEAD':
                return
            stream.seek(start)
            remaining = stop-start
            while remaining:
                block = stream.read(min(remaining, 256*1024))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)

    def body(self, *, unique_keys=False):
        if self.headers.get('Content-Length') is None and self.headers.get('Transfer-Encoding') is None:
            return {}
        if self.headers.get_content_type() != 'application/json':
            raise APIError(415, '请求需要 JSON。')
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise APIError(400, '请求长度无效。')
        if not 0 < length <= 64*1024:
            raise APIError(413, '请求内容为空或过大。')

        def distinct_names(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError('JSON 字段重复。')
            return obj

        value = json.loads(self.rfile.read(length), object_pairs_hook=distinct_names if unique_keys else None)
        if not isinstance(value, dict):
            raise ValueError('需要 JSON 对象。')
        return value

    def session_key(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get('Cookie', ''))
        except CookieError:
            return ''
        morsel = cookies.get(self.app.access.cookie)
        return morsel.value if morsel else ''

    def session_header(self, session):
        cookie = f'{self.app.access.cookie}={session}; HttpOnly; SameSite=Strict; Path=/; Max-Age=86400'
        if self.server.origin.scheme == 'https':
            cookie += '; Secure'
        return {'Set-Cookie': cookie}

    def principal(self, settings=None):
        bearer = self.headers.get('Authorization', '')
        if bearer.startswith('Bearer ') and self.app.access.config:
            user = self.app.access.principal(digest(bearer[7:]), settings=settings)
        else:
            user = self.app.access.session(self.session_key(), settings=settings)
        if not user:
            raise APIError(401, '请连接团队服务或使用个人助手的新启动链接。')
        return user

    def allowed_libraries(self, user, *, details=False):
        catalog = self.app.catalog
        libraries = [row for row in catalog.libraries(details=False) if user.allows(row['id'])]
        if self.app.access.config:
            directories = self.app.directories
            roots = directories.roots()
            available = {}

            def permitted(row):
                path = Path(row['path'])
                root = directories.matching_root(path, roots)
                if root is None:
                    return False
                if not user.fixed(row['id']):
                    try:
                        with open_directory(path, root, roots[root]) as (directory, info):
                            with os.scandir(directory):
                                return _root_key(info) == user.workspace[row['id']]
                    except APIError:
                        return False
                if root not in available:
                    try:
                        with open_directory(root, root, roots[root]):
                            available[root] = True
                    except APIError:
                        available[root] = False
                return available[root]

            libraries = [row for row in libraries if permitted(row)]
        if details:
            libraries = catalog.libraries(library_ids={row['id'] for row in libraries}, track_scans=False)
        return libraries

    def library_members(self, library_id, user):
        access = self.app.access
        if not access.config or not full_manager(user):
            raise PermissionError()
        if self.command not in ('GET', 'POST'):
            raise APIError(405, '请求方法无效。')
        update = self.command == 'POST'
        request = self.body(unique_keys=True) if update else None

        def require_manager(settings):
            current = self.principal(settings)
            if current.account_id != user.account_id or not full_manager(current):
                raise PermissionError()

        # Check a submitted selection, then pin and verify the target without a credentials write lock.
        if update:
            with closing(self.app.catalog._connect()) as catalog_db:
                saved = catalog_db.execute('SELECT root_key FROM libraries WHERE id=?', (library_id,)).fetchone()
            if not saved:
                raise KeyError(library_id)
            with access.grants.transaction(access.settings) as (db, settings):
                require_manager(settings)
                access.grants.members(db, settings['users'], library_id, saved['root_key'], request, validate_only=True)
        with self.app.directories.registered(self.app.catalog, library_id) as key:
            if update and key != saved['root_key']:
                raise KeyError(library_id)
        with access.grants.transaction(access.settings, write=update) as (db, settings):
            require_manager(settings)
            page = access.grants.members(db, settings['users'], library_id, key, request)
            with closing(self.app.catalog._connect()) as catalog_db:
                row = catalog_db.execute('SELECT root_key FROM libraries WHERE id=?', (library_id,)).fetchone()
                if not row or row['root_key'] != key:
                    raise KeyError(library_id)
            # The grant stays bound to the verified directory key. Admission also checks it on use.
            # Configuration and sessions can change independently of the grants database.
            latest = access.settings()
            require_manager(latest)
            if latest != settings:
                raise StaleGrants()
        return self.reply(200, page)

    def clip(self, clip_id, user):
        clip = self.app.catalog.resolve(clip_id)
        if clip['library_id'] not in {row['id'] for row in self.allowed_libraries(user)}:
            raise KeyError(clip_id)
        return clip

    @staticmethod
    def result(clip):
        public = {k: clip[k] for k in ('id','library_id','asset_id','revision','title','start_ms','end_ms','play_start_ms','duration_ms','evidence','kind')}
        prefix = '/api/clips/' + clip['id']
        public.update(poster_url=prefix+'/poster', preview_url=prefix+'/preview',
                      continue_url=prefix+'/continue' if clip['end_ms'] < clip['duration_ms'] else None,
                      source_url=prefix+'/source')
        return public

    def dispatch(self):
        host = self.headers.get('Host', '').lower()
        if host not in self.server.hosts:
            raise APIError(403, '请求主机未获授权。')
        origin = self.headers.get('Origin')
        if self.command == 'POST':
            allowed_origins = {self.server.public_url}
            if self.server.origin.scheme == 'http' and host.startswith(('localhost:', '127.0.0.1:', '[::1]:')):
                allowed_origins.add(f'http://{host}')
            if (origin and origin not in allowed_origins) or self.headers.get('Sec-Fetch-Site') == 'cross-site':
                raise PermissionError('仅接受同源写入。')
        url = urlsplit(self.path)
        route = url.path
        read = self.command in ('GET','HEAD')
        if route == '/launch' and self.command == 'GET':
            session = self.app.access.login(parse_qs(url.query).get('ticket', [''])[0], launch=True)
            if not session:
                raise APIError(401, '启动链接已失效，请重新打开个人助手。')
            return self.reply(303, headers={**self.session_header(session), 'Location':'/'})
        if read and route in ('/', '/index.html', '/app.js', '/style.css', '/accounts.js', '/accounts.css'):
            return self.file(Path(__file__).parent/'web'/('index.html' if route=='/' else route[1:]))
        if route == '/api/session' and self.command == 'POST':
            return account_routes.login(self)
        user = self.principal()
        if account_routes.dispatch(self, route, user):
            return
        if route == '/api/logout' and self.command == 'POST':
            self.app.access.logout(self.session_key())
            return self.reply(200, {'ok':True})
        if route == '/api/capabilities' and read:
            return self.reply(200, {'version':__version__, 'protocol':1, 'mode':'team' if self.app.access.config else 'personal',
                                   'model_enabled':self.app.encoder is not None, 'can_manage':full_manager(user),
                                   'query_model_mode':self.app.query_model_mode,
                                   'can_scan':user.manage, 'model_fingerprint':getattr(self.app.encoder, 'fingerprint', None),
                                   'team_url':self.server.public_url if self.app.access.config else None})
        if route == '/api/library-folders':
            if not self.app.access.config or not full_manager(user):
                raise PermissionError()
            if self.command != 'POST':
                raise APIError(405, '请求方法无效。')
            page = self.app.directories.browse(self.body())
            if not full_manager(self.principal()):
                raise PermissionError()
            return self.reply(200, page)
        if route == '/api/libraries':
            if read:
                libraries = self.allowed_libraries(user, details=True)
                jobs = self.app.scan_jobs.latest_for(row['id'] for row in libraries)
                for row in libraries:
                    job = jobs.get(row['id'])
                    if job is not None and row['status'] != 'offline':
                        if job['status'] in ('running', 'pending', 'failed'):
                            row['status'] = {'running':'scanning', 'pending':'queued', 'failed':'error'}[job['status']]
                            if job['status'] == 'pending' and job['error']:
                                row['status'] = 'error'
                                row['scan_retry_at'] = job['available_at']
                            row['scan_progress'] = job['progress']
                    if self.app.access.config:
                        if row['name'] == row['path']:
                            row['name'] = '媒体片库'
                        row.pop('path', None)
                return self.reply(200, {'libraries':libraries})
            if not full_manager(user):
                raise PermissionError('需要全库管理员权限。')
            req = self.body()
            key = None
            if self.app.access.config and 'folder' in req:
                if 'path' in req:
                    raise APIError(400, '请选择一种目录输入方式。')
                path, key = self.app.directories.selection(req['folder'])
            else:
                raw = req.get('path')
                if not isinstance(raw, str):
                    raise APIError(400, '请输入文件夹的绝对路径。')
                try:
                    path = Path(raw).expanduser()
                except RuntimeError as exc:
                    raise APIError(400, '请输入文件夹的绝对路径。') from exc
            if not valid_directory_path(path):
                raise APIError(400, '请输入不含上级引用的绝对目录路径。')
            if not self.app.access.config:
                try:
                    path = inspect_path(path, directory=True).path
                except (OSError, RuntimeError) as exc:
                    raise APIError(400, '目录不可读取或路径含符号链接。') from exc
            if self.app.data_dir.is_relative_to(path):
                raise APIError(400, '应用数据目录不能位于媒体库之内。')
            if self.app.access.config:
                library = self.app.directories.register(self.app.catalog, path, key, self.principal)
            else:
                library = self.app.catalog.add_library(str(path))
            job = self.app.scan(library['id'])
            if library['status'] != 'offline':
                library['status'] = 'scanning' if job['status'] == 'running' else 'queued'
            if self.app.access.config:
                library.pop('path', None)
            return self.reply(201, {'library':library, 'job_id':job['id']})
        members = re.fullmatch(r'/api/libraries/([\w-]+)/members', route)
        if members:
            return self.library_members(members[1], user)
        scan = re.fullmatch(r'/api/libraries/([\w-]+)/scan',route)
        if scan and self.command == 'POST':
            if not user.manage or not user.allows(scan[1]):
                raise PermissionError('无此目录的管理权限。')
            if scan[1] not in {row['id'] for row in self.allowed_libraries(user)}:
                raise KeyError()
            job = self.app.scan(scan[1])
            return self.reply(202, {'status':'scanning' if job['status'] == 'running' else 'queued', 'job_id':job['id']})
        scan_status = re.fullmatch(r'/api/libraries/([\w-]+)/scan-status', route)
        if scan_status and read:
            if scan_status[1] not in {row['id'] for row in self.allowed_libraries(user)}:
                raise KeyError()
            jobs = self.app.scan_jobs.list_jobs(library_id=scan_status[1], limit=1)
            if not jobs:
                return self.reply(200, {'job': None})
            job = jobs[0]
            public = {key: job[key] for key in ('id', 'library_id', 'status', 'progress', 'attempts', 'retries', 'available_at')}
            public['error'] = bool(job['error'])
            return self.reply(200, {'job': public})
        if route == '/api/browse' and self.command == 'POST':
            return browse_page(self, user)
        if route == '/api/search' and self.command == 'POST':
            req = self.body()
            query = req.get('query',''); ids = req.get('library_ids',[]); limit=req.get('limit',60)
            if not isinstance(query,str) or len(query)>2048 or not isinstance(ids,list) or not all(isinstance(k,str) for k in ids) or type(limit) is not int or limit<1:
                raise ValueError('查询参数无效。')
            allowed = [r['id'] for r in self.allowed_libraries(user) if not ids or r['id'] in ids]
            hits = self.app.search(query, allowed, min(limit, 200)) if allowed else []
            if hits and self.app.access.config:
                current = self.principal()
                if current.account_id != user.account_id:
                    raise PermissionError()
                visible = {row['id'] for row in self.allowed_libraries(current)}
                hits = [clip for clip in hits if clip['library_id'] in visible]
            return self.reply(200, {'results':[self.result(c) for c in hits]})
        if route == '/api/favorites/clips' and read:
            allowed = {row['id'] for row in self.allowed_libraries(user)}
            db = self.app.favorite_db()
            try:
                records = db.execute('SELECT clip,library FROM favorite WHERE owner=? ORDER BY rowid DESC',
                                     (user.favorite_owner,)).fetchall()
            finally:
                db.close()
            clips, unavailable = [], 0
            for clip_id, library_id in records:
                if library_id not in allowed:
                    continue
                try:
                    clip = self.app.catalog.resolve(clip_id)
                except (FileNotFoundError, KeyError):
                    unavailable += 1
                    continue
                if clip['library_id'] == library_id:
                    clips.append(self.result(clip))
            return self.reply(200, {'results': clips, 'unavailable': unavailable})
        if route == '/api/favorites':
            db=self.app.favorite_db()
            try:
                if read:
                    records=db.execute('SELECT clip,library FROM favorite WHERE owner=? ORDER BY rowid DESC',(user.favorite_owner,))
                    allowed = {row['id'] for row in self.allowed_libraries(user)}
                    return self.reply(200,{'ids':[clip for clip,lib in records if lib in allowed]})
                req=self.body(); clip_id=req.get('id'); saved=req.get('saved')
                if not isinstance(clip_id,str) or type(saved) is not bool:
                    raise ValueError('收藏参数无效。')
                if saved:
                    clip=self.clip(clip_id,user)
                    db.execute('INSERT OR IGNORE INTO favorite VALUES (?,?,?)',(user.favorite_owner,clip_id,clip['library_id']))
                else:
                    record = db.execute('SELECT library FROM favorite WHERE owner=? AND clip=?', (user.favorite_owner, clip_id)).fetchone()
                    if self.app.access.config and record and record[0] not in {row['id'] for row in self.allowed_libraries(user)}:
                        raise KeyError(clip_id)
                    db.execute('DELETE FROM favorite WHERE owner=? AND clip=?',(user.favorite_owner,clip_id))
                db.commit()
                return self.reply(200,{'saved':saved})
            finally:
                db.close()
        match=re.fullmatch(r'/api/clips/([\w-]+)(?:/(prepare|poster|preview|continue|source|trim))?',route)
        if not match:
            raise KeyError()
        clip=self.clip(match[1],user); op=match[2]
        if op=='trim':
            if self.command!='POST':
                raise APIError(405,'请求方法无效。')
            req=self.body()
            created=self.app.catalog.create_manual_clip(
                clip['id'], req.get('start_ms'), req.get('end_ms'),
            )
            return self.reply(201,{'clip':self.result(created)})
        if op=='prepare' and self.command=='POST':
            return self.reply(200,self.app.previews.prepare(clip))
        if not read:
            raise APIError(405,'请求方法无效。')
        if op is None:
            return self.reply(200,self.result(clip))
        if op=='source':
            return self.file(clip['path'], clip=clip)
        if op=='continue':
            return self.continuation(clip)
        if op not in ('preview','poster'):
            raise APIError(405,'请求方法无效。')
        status=self.app.previews.prepare(clip)
        if status['state']!='ready':
            return self.reply(503,status,{'Retry-After':'1'})
        _,movie,poster=self.app.previews.paths(clip)
        return self.file(movie if op=='preview' else poster)

    def continuation(self,clip):
        if self.command=='HEAD':
            self.send_response(200);self.send_header('Content-Type','video/mp4');self.end_headers();return
        if not self.app.streams.acquire(blocking=False):
            raise APIError(503,'播放服务繁忙，请稍后重试。')
        proc=None
        try:
            proc=open_continuation(clip)
            block=proc.stdout.read1(65536)
            if not block:
                raise RuntimeError('无法打开原片后续。')
            self.send_response(200);self.send_header('Content-Type','video/mp4');self.send_header('Connection','close');self.end_headers()
            self.close_connection=True
            while block:
                self.wfile.write(block)
                block=proc.stdout.read1(65536)
        finally:
            if proc is not None:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            self.app.streams.release()

    def run_request(self):
        try:
            self.dispatch()
        except (ConnectionError, TimeoutError):
            self.close_connection=True
        except APIError as exc:
            self.reply(exc.status,{'error':str(exc)})
        except StaleGrants:
            self.reply(409, {'error': '成员或授权已更新，请重新加载名单。'})
        except PermissionError:
            self.reply(403,{'error':'没有访问权限。'})
        except (FileNotFoundError, KeyError):
            self.reply(404,{'error':'素材或资源已不可用。'})
        except (ValueError, TypeError):
            self.reply(400,{'error':'请求参数无效。'})
        except Exception as exc:
            detail = '语义查询模型编码失败。' if isinstance(exc, ModelError) else str(exc)
            print(f'请求处理失败: {type(exc).__name__}: {detail}', file=sys.stderr,flush=True)
            self.reply(500,{'error':'操作失败，请检查服务日志。'})

    do_GET = run_request
    do_HEAD = run_request
    do_POST = run_request
