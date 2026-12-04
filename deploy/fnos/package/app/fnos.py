"""Lifecycle adapter for the native CueBack team package on fnOS."""

import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import signal
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

APP = Path(__file__).resolve().parent
# -I excludes the current directory, PYTHONPATH and user-installed modules.
sys.path.insert(0, str(APP))
from cueback.__main__ import main as cueback_main
from cueback.access import Access
from cueback.media import inspect_path

DEFAULTS = {
    'host': '127.0.0.1',
    'port': 8312,
    'public_url': '',
    'allow_insecure_lan': False,
    'model': '',
    'data_dir': '',
    'tls_cert': '',
    'tls_key': '',
}


def package_user():
    uid = os.geteuid()
    expected = os.environ.get('TRIM_UID')
    if uid == 0 or (expected and uid != int(expected)):
        raise RuntimeError('请以飞牛应用的专用用户运行 CueBack。')


def app_path(name):
    value = Path(os.environ.get(name, ''))
    if not value.is_absolute():
        raise RuntimeError(f'缺少飞牛应用目录 {name}。')
    return value.resolve()


def json_write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as stream:
        name = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.close()
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def initialize(etc):
    team = etc / 'team.json'
    if not team.exists():
        digest = os.environ.get('wizard_admin_sha256', '')
        if not re.fullmatch(r'[a-fA-F0-9]{64}', digest):
            raise ValueError('请在安装向导中填写管理员 token_sha256（64 位十六进制）。')
        json_write(team, {'roots': [], 'users': [
            {'name': 'admin', 'token_sha256': digest.lower(), 'libraries': ['*'], 'manage': True},
        ]})
    server = etc / 'server.json'
    if not server.exists():
        json_write(server, DEFAULTS)


def absolute_path(value, key):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f'{key} 需要绝对路径。')
    return path


def settings_args(etc, var):
    server = json.loads((etc / 'server.json').read_text(encoding='utf-8'))
    if not isinstance(server, dict) or server.keys() - DEFAULTS.keys():
        raise ValueError('server.json 包含未知设置。')
    settings = DEFAULTS | server
    for key, value in settings.items():
        if type(value) is not type(DEFAULTS[key]):
            raise ValueError(f'server.json 的 {key} 类型不正确。')
    host = ipaddress.ip_address(settings['host'])
    port = settings['port']
    if '%' in str(host) or not 1024 <= port <= 65535:
        raise ValueError('监听地址应为 IPv4 或 IPv6，端口范围为 1024–65535。')
    url = settings['public_url']
    lan = settings['allow_insecure_lan']
    tls = settings['tls_cert'], settings['tls_key']
    if bool(tls[0]) != bool(tls[1]):
        raise ValueError('TLS 证书和私钥需要同时设置。')
    origin = urlsplit(url)
    if url:
        if (any(character.isspace() for character in url) or origin.scheme not in ('http', 'https')
                or not origin.hostname or origin.username is not None or origin.password is not None
                or origin.path not in ('', '/') or origin.query or origin.fragment or url.endswith(('?', '#'))):
            raise ValueError('public_url 应设置为包含协议、主机和可选端口的站点根地址。')
        if origin.port == 0:
            raise ValueError('public_url 端口无效。')
        if origin.scheme != 'https' and (not lan or tls[0]):
            raise ValueError('团队入口需要 HTTPS。可信局域网测试可显式开启 HTTP。')
    if (tls[0] or not host.is_loopback) and not url:
        raise ValueError('外部监听或内置 TLS 需要 public_url。')
    if not host.is_loopback and not tls[0] and (not lan or origin.scheme != 'http'):
        raise ValueError('外部监听需内置 TLS，或显式配置局域网 HTTP 入口。')

    team = etc / 'team.json'
    roots = Access(team).settings().get('roots', [])
    data = absolute_path(settings['data_dir'], 'data_dir') if settings['data_dir'] else var / 'data'
    data = data.resolve()
    for entry in roots:
        root = inspect_path(Path(entry), directory=True).path
        if data.is_relative_to(root) or root.is_relative_to(data):
            raise ValueError('媒体根目录与持久数据目录须分开。')
        # Open the directory using the actual package user before accepting it.
        with os.scandir(root):
            pass
    if not settings['data_dir']:
        data.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryFile(dir=data):
        pass

    args = ['serve', '--team-config', str(team), '--data-dir', str(data), '--host', str(host), '--port', str(port)]
    if url:
        args += ['--public-url', url]
    if lan:
        args.append('--allow-insecure-lan')
    if settings['model']:
        model = absolute_path(settings['model'], 'model')
        if model.suffix.lower() != '.litertlm' or not model.is_file():
            raise ValueError('model 应指向外置 .litertlm 普通文件。')
        with model.open('rb'):
            pass
        args += ['--model', str(model)]
    if tls[0]:
        cert = absolute_path(tls[0], 'tls_cert')
        key = absolute_path(tls[1], 'tls_key')
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password='')
        args += ['--cert', str(cert), '--key', str(key)]
    return args


def process_birth(pid):
    # Field 2 can contain spaces or parentheses. Field 22 is the start tick.
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return fields[19]


class Service:
    def __init__(self, state):
        self.state = state
        self.record = state / 'service.json'
        self.log = state / 'service.log'
        self.prefix = [sys.executable, '-IB', str(APP / 'fnos.py'), 'run']

    def instance(self):
        try:
            pid, birth, ready = json.loads(self.record.read_text())
            if type(pid) is not int or pid < 2:
                return None, False
            fd = os.pidfd_open(pid)
        except (FileNotFoundError, ProcessLookupError, ValueError, TypeError, OverflowError):
            return None, False
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
            if process_birth(pid) == birth and command[:len(self.prefix)] == list(map(os.fsencode, self.prefix)):
                return fd, ready is True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
        os.close(fd)
        return None, False

    def status(self):
        fd, ready = self.instance()
        if fd is None:
            return 3
        try:
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            return 0 if ready and not poll.poll(0) else 3
        finally:
            os.close(fd)

    def stop(self):
        fd, _ = self.instance()
        if fd is not None:
            try:
                poll = select.poll()
                poll.register(fd, select.POLLIN)
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                if not poll.poll(12_000):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    if not poll.poll(2_000):
                        raise RuntimeError('CueBack 进程未退出。')
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
        self.record.unlink(missing_ok=True)

    def start(self, args):
        self.stop()  # Clean up a stale or interrupted startup.
        if self.log.exists():
            self.log.replace(self.state / 'service.previous.log')
        env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': str(self.state), 'TMPDIR': str(self.state)}
        with self.log.open('wb') as log:
            child = subprocess.Popen(self.prefix + args, cwd=APP, env=env, start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            birth = process_birth(child.pid)
            json_write(self.record, [child.pid, birth, False])
            deadline = time.monotonic() + 55
            with self.log.open('rb') as log:
                while time.monotonic() < deadline and child.poll() is None:
                    line = log.readline()
                    if line.startswith(b'{"url":') and line.endswith(b'\n'):
                        json_write(self.record, [child.pid, birth, True])
                        return
                    if not line:
                        time.sleep(0.1)
            raise RuntimeError(f'CueBack 未能启动。请检查 {self.log}。')
        except BaseException:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            self.record.unlink(missing_ok=True)
            raise


def terminate(_signal, _frame):
    raise KeyboardInterrupt


def main():
    package_user()
    command = sys.argv[1]
    if command == 'run':
        del sys.argv[1]
        signal.signal(signal.SIGTERM, terminate)
        return cueback_main()
    if command == 'team-token':
        return cueback_main()
    if command not in ('init', 'check', 'start', 'stop', 'status'):
        raise ValueError('用法：main start|stop|status|check|team-token')
    var = app_path('TRIM_PKGVAR')
    state = var / 'control'
    service = Service(state)
    if command == 'status':
        return service.status()
    if command == 'stop' and not state.exists():
        return 0
    state.mkdir(mode=0o700, exist_ok=True)
    with (state / 'lifecycle.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if command == 'stop':
            service.stop()
        elif command != 'start' or service.status() != 0:
            etc = app_path('TRIM_PKGETC')
            if command == 'init':
                initialize(etc)
            if command == 'start':
                service.start(settings_args(etc, var))
            elif command == 'check':
                settings_args(etc, var)
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, IndexError) as error:
        message = f'{error}\n'
        sys.stderr.write(message)
        if target := os.environ.get('TRIM_TEMP_LOGFILE'):
            try:
                Path(target).write_text(message, encoding='utf-8')
            except OSError:
                pass
        raise SystemExit(1) from None
