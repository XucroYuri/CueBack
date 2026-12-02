"""Same-origin API and media transport for the CueBack desktop and team clients."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import json
import mimetypes
from pathlib import Path
import re
import sqlite3
from threading import BoundedSemaphore, Lock
import sys
import time
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .access import Access, digest
from .catalog import Catalog
from .media import PreviewCache, file_signature, inspect_handle, inspect_path, open_continuation


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Application:
    def __init__(self, data_dir: Path, team_config=None, encoder=None, *, vector_index=False):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir.resolve()
        self.access = Access(team_config)
        self.catalog = Catalog(data_dir)
        self.previews = PreviewCache(data_dir)
        self.encoder = encoder
        self.candidate_index = None
        if vector_index and encoder is not None:
            from .vector_index import LiveCandidates
            self.candidate_index = LiveCandidates(self.data_dir / 'catalog.sqlite3')
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='cueback-index')
        self.lock = Lock()
        self.queued = set()
        self.streams = BoundedSemaphore(4)
        self.login_slots = BoundedSemaphore(4)
        self.favorites = data_dir / 'favorites.sqlite3'
        db = self.favorite_db()
        try:
            db.execute('CREATE TABLE IF NOT EXISTS favorite (owner TEXT, clip TEXT, library TEXT, PRIMARY KEY(owner,clip))')
            db.commit()
        finally:
            db.close()

    def favorite_db(self):
        return sqlite3.connect(self.favorites, timeout=10)

    def scan(self, library_id):
        def run():
            try:
                self.catalog.scan(library_id, encoder=self.encoder)
            except Exception as exc:
                print(f'索引任务失败 {library_id}: {exc}', file=sys.stderr, flush=True)
            finally:
                with self.lock:
                    self.queued.discard(library_id)
        with self.lock:
            if library_id not in self.queued:
                self.queued.add(library_id)
                self.executor.submit(run)

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.previews.close()
        if self.candidate_index is not None:
            self.candidate_index.close()
        if self.encoder and callable(getattr(self.encoder, 'close', None)):
            self.encoder.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, app, public_url=None):
        self.app = app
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

    def body(self):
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
        value = json.loads(self.rfile.read(length))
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

    def principal(self):
        bearer = self.headers.get('Authorization', '')
        if bearer.startswith('Bearer ') and self.app.access.config:
            user = self.app.access.principal(digest(bearer[7:]))
        else:
            user = self.app.access.session(self.session_key())
        if not user:
            raise APIError(401, '请连接团队服务或使用个人助手的新启动链接。')
        return user

    def allowed_libraries(self, user, *, details=False):
        libraries = [row for row in self.app.catalog.libraries(details=details) if user.allows(row['id'])]
        if self.app.access.config:
            roots = [Path(root).resolve() for root in self.app.access.settings().get('roots', [])]
            def permitted(row):
                try:
                    return any(Path(row['path']).resolve().is_relative_to(root) for root in roots)
                except (OSError, RuntimeError):
                    return False
            libraries = [row for row in libraries if permitted(row)]
        return libraries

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
        if read and route in ('/', '/index.html', '/app.js', '/style.css'):
            return self.file(Path(__file__).parent/'web'/('index.html' if route=='/' else route[1:]))
        if route == '/api/session' and self.command == 'POST':
            if not self.app.login_slots.acquire(blocking=False):
                raise APIError(429, '登录请求过多，请稍后重试。')
            try:
                session = self.app.access.login(self.body().get('token',''))
                if not session:
                    time.sleep(0.25)
            finally:
                self.app.login_slots.release()
            if not session:
                raise APIError(401, '连接凭证无效。')
            return self.reply(200, {'ok':True}, self.session_header(session))
        user = self.principal()
        if route == '/api/logout' and self.command == 'POST':
            self.app.access.logout(self.session_key())
            return self.reply(200, {'ok':True})
        if route == '/api/capabilities' and read:
            return self.reply(200, {'version':__version__, 'protocol':1, 'mode':'team' if self.app.access.config else 'personal',
                                   'model_enabled':self.app.encoder is not None, 'can_manage':user.manage,
                                   'model_fingerprint':getattr(self.app.encoder, 'fingerprint', None)})
        if route == '/api/libraries':
            if read:
                libraries = self.allowed_libraries(user, details=True)
                with self.app.lock:
                    for row in libraries:
                        if row['id'] in self.app.queued:
                            row['status'] = 'scanning'
                        if self.app.access.config:
                            row.pop('path', None)
                return self.reply(200, {'libraries':libraries})
            if not user.manage or '*' not in user.libraries:
                raise PermissionError('需要全库管理员权限。')
            raw = self.body().get('path')
            if not isinstance(raw,str) or not Path(raw).expanduser().is_absolute():
                raise ValueError('请选择绝对目录路径。')
            requested = Path(raw).expanduser()
            if '..' in requested.parts:
                raise ValueError('片库路径不得含父目录或符号链接。')
            try:
                path = inspect_path(requested, directory=True).path
            except (OSError, RuntimeError) as exc:
                raise ValueError('片库路径不得含父目录或符号链接。') from exc
            if self.app.data_dir.is_relative_to(path):
                raise ValueError('应用数据目录不能位于媒体库之内。')
            self.app.access.grant_root(path)
            library = self.app.catalog.add_library(str(path))
            self.app.scan(library['id'])
            if self.app.access.config:
                library.pop('path', None)
            return self.reply(201, {'library':library})
        scan = re.fullmatch(r'/api/libraries/([\w-]+)/scan',route)
        if scan and self.command == 'POST':
            if not user.manage or not user.allows(scan[1]):
                raise PermissionError('无此目录的管理权限。')
            if scan[1] not in {row['id'] for row in self.allowed_libraries(user)}:
                raise KeyError()
            self.app.scan(scan[1])
            return self.reply(202, {'status':'scanning'})
        if route == '/api/search' and self.command == 'POST':
            req = self.body()
            query = req.get('query',''); ids = req.get('library_ids',[]); limit=req.get('limit',60)
            if not isinstance(query,str) or len(query)>2048 or not isinstance(ids,list) or not all(isinstance(k,str) for k in ids) or type(limit) is not int or limit<1:
                raise ValueError('查询参数无效。')
            allowed = [r['id'] for r in self.allowed_libraries(user) if not ids or r['id'] in ids]
            options = {'encoder': self.app.encoder}
            if self.app.candidate_index is not None:
                options['candidate_index'] = self.app.candidate_index
            hits = self.app.catalog.search(query, allowed, min(limit, 200), **options) if allowed else []
            return self.reply(200, {'results':[self.result(c) for c in hits]})
        if route == '/api/favorites/clips' and read:
            allowed = {row['id'] for row in self.allowed_libraries(user)}
            db = self.app.favorite_db()
            try:
                records = db.execute('SELECT clip,library FROM favorite WHERE owner=? ORDER BY rowid DESC',
                                     (user.name,)).fetchall()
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
                    records=db.execute('SELECT clip,library FROM favorite WHERE owner=? ORDER BY rowid DESC',(user.name,))
                    allowed = {row['id'] for row in self.allowed_libraries(user)}
                    return self.reply(200,{'ids':[clip for clip,lib in records if lib in allowed]})
                req=self.body(); clip_id=req.get('id'); saved=req.get('saved')
                if not isinstance(clip_id,str) or type(saved) is not bool:
                    raise ValueError('收藏参数无效。')
                if saved:
                    clip=self.clip(clip_id,user)
                    db.execute('INSERT OR IGNORE INTO favorite VALUES (?,?,?)',(user.name,clip_id,clip['library_id']))
                else:
                    db.execute('DELETE FROM favorite WHERE owner=? AND clip=?',(user.name,clip_id))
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
        except PermissionError:
            self.reply(403,{'error':'没有访问权限。'})
        except (FileNotFoundError, KeyError):
            self.reply(404,{'error':'素材或资源已不可用。'})
        except (ValueError, TypeError):
            self.reply(400,{'error':'请求参数无效。'})
        except Exception as exc:
            print(f'请求处理失败: {type(exc).__name__}: {exc}', file=sys.stderr,flush=True)
            self.reply(500,{'error':'操作失败，请检查服务日志。'})

    do_GET = run_request
    do_HEAD = run_request
    do_POST = run_request
