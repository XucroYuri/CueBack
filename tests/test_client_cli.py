"""Exercise the installed standalone executable against a local team service."""

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from cueback.access import digest
from cueback.server import Application, Server


ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def running(server):
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, code, body=b'', **headers):
        self.send_response(code)
        for key, value in headers.items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(body)


def origin(server):
    return 'http://127.0.0.1:' + str(server.server_port)


@unittest.skipUnless(sys.platform in ('darwin', 'linux') and shutil.which('go'),
                     'requires a Linux or macOS Go toolchain')
class ClientCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = TemporaryDirectory(prefix='cueback-client-build-')
        cls.addClassCleanup(cls.build.cleanup)
        arch = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}[platform.machine().lower()]
        target = f'{sys.platform}-{arch}'
        subprocess.run([sys.executable, str(ROOT / 'scripts/build-client.py'), '--target', target,
                        '--out-dir', cls.build.name], check=True, capture_output=True, timeout=180)
        # Deploy a single file to an unrelated directory; runtime cannot rely on checkout resources.
        install = Path(cls.build.name) / 'bin'
        install.mkdir()
        cls.cli = Path(shutil.copy2(Path(cls.build.name) / f'cueback-{target}', install / 'cueback'))

    def setUp(self):
        temp = TemporaryDirectory(prefix='cueback-client-user-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('CUEBACK_')}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / 'config'))
        self.token = secrets.token_urlsafe(32)

    def invoke(self, *args, stdin=None, env=None, code=0):
        proc = subprocess.run([str(self.cli), *args], input=stdin, text=True, encoding='utf-8',
                              capture_output=True, timeout=45, cwd=self.home, env=self.env | (env or {}))
        self.assertNotIn(self.token, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        if code:
            self.assertEqual(proc.stdout, '')
            obj = json.loads(proc.stderr)
            self.assertEqual(obj['schema_version'], 1)
            return obj['error']
        self.assertFalse(proc.stderr, proc.stderr)
        return proc.stdout

    def data(self, *args, **kwargs):
        obj = json.loads(self.invoke(*args, **kwargs))
        self.assertEqual(obj['schema_version'], 1)
        return obj

    def credentials(self, url):
        return {'CUEBACK_URL': url, 'CUEBACK_TOKEN': self.token}

    def team(self):
        folder = self.home / 'cinema'
        hidden = self.home / 'hidden'
        folder.mkdir()
        hidden.mkdir()
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=160x90:r=20:d=7',
                        '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', str(folder / 'scene.mp4')],
                       check=True, timeout=30)
        (folder / 'scene.srt').write_text('1\n00:00:04,200 --> 00:00:05,700\n两个人走近窗边\n', encoding='utf-8')
        config = self.home / 'team.json'
        settings = {'roots': [str(folder), str(hidden)], 'users': []}
        config.write_text(json.dumps(settings), encoding='utf-8')
        app = Application(self.home / 'data', config)
        self.addCleanup(app.close)
        visible_id = app.catalog.add_library(str(folder))['id']
        hidden_id = app.catalog.add_library(str(hidden))['id']
        app.catalog.scan(visible_id)
        settings['users'] = [{'name': 'editor', 'token_sha256': digest(self.token), 'libraries': [visible_id]}]
        config.write_text(json.dumps(settings), encoding='utf-8')
        service = running(Server(('127.0.0.1', 0), app))
        server = service.__enter__()
        self.addCleanup(service.__exit__, None, None, None)
        return server.public_url, visible_id, hidden_id, config

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires media tools on the test server')
    def test_team_search_exact_time_preview_and_revocation(self):
        url, library_id, hidden_id, config = self.team()
        login = self.data('login', '--url', url, '--token-stdin', stdin=self.token + '\n')
        profile = Path(login['profile'])
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.data('status')['capabilities']['model_enabled'])
        self.assertEqual([lib['id'] for lib in self.data('libraries')['libraries']], [library_id])
        env = self.credentials(url)
        query = '两个人走近窗边'
        self.assertEqual(self.data('search', '--library', hidden_id, query, env=env)['results'], [])
        self.assertEqual(self.data('search', '完全无关的句子', env=env)['results'], [])
        hit, = self.data('search', query, '--library', library_id, '--limit', '1')['results']
        self.assertEqual((hit['start_ms'], hit['end_ms'], hit['play_start_ms'], hit['duration_ms']), (4200, 5700, 1200, 7000))
        self.assertEqual((hit['kind'], hit['evidence'], hit['library_id']), ('subtitle', query, library_id))
        self.assertEqual(self.data('clip', hit['id'])['clip'], hit)
        self.assertEqual(self.data('prepare', hit['id'], '--wait', '--timeout', '25')['state'], 'ready')
        target = self.home / 'retrieved.mp4'
        receipt = self.data('preview', hit['id'], '--output', str(target))
        self.assertEqual(receipt['bytes'], target.stat().st_size)
        self.assertEqual(receipt['sha256'], hashlib.sha256(target.read_bytes()).hexdigest())
        duration = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                                   '-of', 'csv=p=0', str(target)], text=True, timeout=10))
        self.assertAlmostEqual(duration, (hit['end_ms'] - hit['play_start_ms']) / 1000, delta=.15)
        self.assertEqual(self.invoke('preview', hit['id'], '--output', str(target), code=1)['code'], 'file_exists')
        manual = self.data('trim', hit['id'], '--start-ms', '2000', '--end-ms', '3250')['clip']
        self.assertEqual((manual['kind'], manual['start_ms'], manual['end_ms'], manual['play_start_ms']),
                         ('manual', 2000, 3250, 2000))
        self.assertEqual(self.data('clip', manual['id'])['clip'], manual)
        self.assertEqual(self.invoke('login', '--url', url, '--token-stdin', stdin='invalid', code=1)['http_status'], 401)
        self.assertEqual(self.data('status')['url'], url)
        self.assertEqual(self.invoke('status', env={'CUEBACK_URL': url}, code=1)['code'], 'config')
        profile.chmod(0o644)
        self.assertEqual(self.invoke('status', code=1)['code'], 'config')
        profile.chmod(0o600)
        data = json.loads(config.read_text(encoding='utf-8'))
        data['users'] = []
        config.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(self.invoke('search', query, code=1)['code'], 'unauthorized')
        self.assertTrue(self.data('logout')['profile_removed'])
        self.assertFalse(profile.exists())

    def test_no_authenticated_request_follows_a_redirect(self):
        arrived = []
        seen = []

        class Sink(QuietHandler):
            def do_GET(h):
                arrived.append(h.path)
                h.send_data(200)
            do_POST = do_GET

        with running(ThreadingHTTPServer(('127.0.0.1', 0), Sink)) as sink:
            destination = f'http://localhost:{sink.server_port}/other'

            class Redirect(QuietHandler):
                def do_GET(h):
                    seen.append(h.headers.get('Authorization') == 'Bearer ' + self.token)
                    h.send_data(302 if h.command == 'GET' else 307, Location=destination)
                do_POST = do_GET

            with running(ThreadingHTTPServer(('127.0.0.1', 0), Redirect)) as server:
                env = self.credentials(origin(server))
                for args, status in [(('status',), 302), (('search', 'natural language'), 307), (('prepare', 'id'), 307)]:
                    err = self.invoke(*args, env=env, code=1)
                    self.assertEqual((err['code'], err['http_status']), ('redirect', status))
        self.assertEqual(seen, [True, True, True])
        self.assertEqual(arrived, [])

    def test_service_url_and_explicit_lan_trust_before_input(self):
        for address in ['https://user@example.org', 'https://example.org/?token=x', 'https://example.org/#f',
                        'https://example.org/path', 'file:///tmp', 'http://8.8.8.8', 'http://public.example']:
            err = self.invoke('login', '--url', address, '--allow-insecure-lan', '--token-stdin', stdin='', code=1)
            self.assertIn(err['code'], ('insecure_url', 'invalid_url'))
        for address in ['http://192.168.24.17:8312', 'http://[fd00::1]:8312']:
            self.assertEqual(self.invoke('login', '--url', address, '--token-stdin', stdin='', code=1)['code'], 'insecure_url')
            # Empty input stops before any network I/O; the address has passed strict LAN validation.
            self.assertEqual(self.invoke('login', '--url', address, '--allow-insecure-lan', '--token-stdin',
                                         stdin='', code=1)['code'], 'input')

    def test_padded_port_login_saves_a_profile_that_can_be_reopened(self):
        case = self

        class Capabilities(QuietHandler):
            def do_GET(self):
                case.assertEqual(self.path, '/api/capabilities')
                case.assertTrue(self.headers.get('Authorization') == 'Bearer ' + case.token)
                self.send_data(200, b'{"protocol":1,"version":"fixture","mode":"team"}',
                               **{'Content-Type': 'application/json'})

        with running(ThreadingHTTPServer(('127.0.0.1', 0), Capabilities)) as service:
            padded = 'HTTP://127.0.0.1:' + '0' * 33_000 + str(service.server_port)
            login = self.data('login', '--url', padded, '--token-stdin', stdin=self.token + '\n')
            self.assertEqual(login['url'], origin(service))
            self.assertLessEqual(Path(login['profile']).stat().st_size, 32_768)
            self.assertEqual(self.data('status')['url'], origin(service))

    def test_go_protocol_property_seeds(self):
        subprocess.run(['go', 'test', './...'], cwd=ROOT / 'client', check=True, timeout=60)

    def test_embedded_skill_export_install_and_safe_update(self):
        expected = self.invoke('skill', 'show')
        self.assertEqual(expected, (ROOT / 'client/skill/SKILL.md').read_text(encoding='utf-8'))
        path = Path(self.data('skill', 'install')['path'])
        self.assertEqual(path, self.home / '.agents/skills/cueback/SKILL.md')
        self.assertEqual(path.read_text(encoding='utf-8'), expected)
        self.assertEqual(self.data('skill', 'install')['path'], str(path))
        path.write_text('local edits', encoding='utf-8')
        self.assertEqual(self.invoke('skill', 'install', code=1)['code'], 'file_exists')
        self.assertEqual(path.read_text(encoding='utf-8'), 'local edits')
        self.data('skill', 'install', '--force')
        other = Path(self.data('skill', 'install', '--dir', str(self.home / 'alt skills'))['path'])
        self.assertEqual(other.read_bytes(), path.read_bytes())

    def test_bad_timestamps_timeouts_and_interrupted_media(self):
        class Broken(QuietHandler):
            def do_POST(h):
                payload = {'state': 'preparing' if 'pending' in h.path else 'ready'}
                if h.path == '/api/search':
                    payload = {'results': [{'id': 'clip', 'end_ms': 1200}]}
                h.send_data(200, json.dumps(payload).encode(), **{'Content-Type': 'application/json'})

            def do_GET(h):
                h.send_data(200, b'short', **{'Content-Type': 'video/mp4', 'Content-Length': 100})

        with running(ThreadingHTTPServer(('127.0.0.1', 0), Broken)) as server:
            env = self.credentials(origin(server))
            self.assertEqual(self.invoke('search', 'query', env=env, code=1)['code'], 'protocol')
            self.assertEqual(self.invoke('prepare', 'pending', '--wait', '--timeout', '1', env=env, code=1)['code'], 'timeout')
            target = self.home / 'interrupted.mp4'
            self.invoke('preview', 'item', '--output', str(target), env=env, code=1)
            self.assertFalse(target.exists())
            self.assertEqual(list(self.home.glob('.cueback-*')), [])


if __name__ == '__main__':
    unittest.main()
