"""Exercise the offline first-run bundle, real Docker mounts, and team login."""
from __future__ import annotations

import argparse
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import termios


TEMPLATES = Path(__file__).resolve().parents[1] / 'deploy' / 'docker'


def run(command, cwd, text=None):
    return subprocess.run(command, cwd=cwd, input=text, capture_output=True, text=True, timeout=180)


def require(result, action):
    if result.returncode:
        raise RuntimeError(f'{action} failed\n' + '\n'.join(result.stderr.splitlines()[-12:]))
    return result.stdout.strip()


def interactive_setup(command, cwd, answers, password):
    master, slave = os.openpty()
    try:
        with subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                os.write(master, ('\n'.join(map(str, answers)) + '\n').encode())
                prompts = bytearray()
                for prompt in ('管理员初始密码（', '再次输入管理员初始密码：'):
                    while prompt.encode() not in prompts:
                        if not select.select([proc.stderr], [], [], 90)[0]:
                            raise TimeoutError('Timed out waiting for a hidden password prompt')
                        chunk = os.read(proc.stderr.fileno(), 4096)
                        if not chunk:
                            raise RuntimeError('Setup ended before the hidden password prompt: ' + prompts.decode())
                        prompts.extend(chunk)
                    assert not termios.tcgetattr(slave)[3] & termios.ECHO, 'password input would echo'
                    os.write(master, (password + '\n').encode())
                out, err = proc.communicate(timeout=180)
                return subprocess.CompletedProcess(command, proc.returncode, out.decode(), (prompts + err).decode())
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        os.close(slave)
        os.close(master)


def smoke(root, image, model, templates, uid, gid, mode):
    bundle = root / 'offline, $CUEBACK bundle'
    bundle.mkdir()
    for name in ('lan_setup.py', 'compose.lan.yaml.in', 'lan_preflight.py'):
        shutil.copyfile(templates / name, bundle / name)
    (bundle / 'image-tag.txt').write_text(image + '\n', encoding='utf-8')
    media = root / '媒体, $CUEBACK media'
    media.mkdir(mode=0o755)
    sample = media / 'probe file.txt'
    sample.write_bytes(b'local smoke fixture\n')
    sample.chmod(0o644)
    state = root / 'state'
    instance = root / 'isolated instance'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    identity = f'{uid}:{gid}'
    assistant = [sys.executable, '-B', str(bundle / 'lan_setup.py')]
    setup = [*assistant, '--non-interactive', '--output-dir', str(instance), '--bind-ip', '127.0.0.1',
             '--port', str(port), '--media-dir', str(media), '--model-file', str(model), '--data-dir', str(state),
             '--uid', str(uid), '--gid', str(gid)]

    def dc(*args):
        return run(['docker', 'compose', *args], instance)

    if mode == 'password':
        for url in ('http://0.0.0.0:8312', 'http://127.0.0.1/path', 'https://[::1]bad/'):
            result = run([*setup, '--public-url', url], root)
            assert result.returncode == 1 and not instance.exists() and not state.exists()
        with socket.socket() as blocked:
            blocked.bind(('127.0.0.1', port))
            result = run(setup, root)
            assert result.returncode == 1 and '空闲端口' in result.stderr
            assert not instance.exists() and not state.exists()

        state.mkdir(mode=0o755)
        sentinel = state / 'existing.sqlite3'
        sentinel.write_bytes(b'unrelated state')
        result = run(setup, root)
        assert result.returncode == 1 and '新的空数据目录' in result.stderr and not instance.exists()
        assert sentinel.read_bytes() == b'unrelated state'
        assert list(state.iterdir()) == [sentinel]
        assert sentinel.resolve() == root / 'state' / 'existing.sqlite3'
        sentinel.unlink()
        # An already prepared empty mount retains its permissions and can be retried.
        state.chmod(0o777)  # The enclosing disposable host directory is 0700.
        bad_model = root / 'corrupt.litertlm'
        bad_model.write_bytes(b'bad weight header')
        bad_model.chmod(0o644)
        result = run([*setup, '--model-file', str(bad_model)], root)
        assert result.returncode == 1 and 'LiteRT' in result.stderr and not instance.exists()
        assert not list(state.iterdir()) and stat.S_IMODE(state.stat().st_mode) == 0o777
        assert state.resolve() == root / 'state'
        state.rmdir()

        result = run([*setup, '--media-probe', 'missing.txt'], root)
        assert result.returncode == 1 and 'missing.txt' in result.stderr
        assert not instance.exists() and not state.exists(), 'failed preflight left installation files'

    supplied = ' ' + secrets.token_urlsafe(14) + ' 密码$" '
    if mode == 'password':
        answers = [instance, '', 'bad-ip', '127.0.0.1', port, origin + '/', media, sample.name,
                   model, state, uid, gid, '管理员']
        result = interactive_setup(assistant, root, answers, supplied)
    elif mode == 'recovery':
        result = run([*setup, '--admin-recovery-token'], root)
    else:
        result = run([*setup, '--admin-name', '管理员', '--member-name', '旧成员', '--admin-password-stdin'],
                     root, supplied + '\n')
    configured = require(result, mode + ' setup')
    try:
        assert f'团队浏览器网址：{origin}/' in configured and f'容器 UID:GID {identity}' in configured
        admin = instance / 'credentials/admin.json'
        member = instance / 'credentials/member.json'
        for directory in (instance, admin.parent, state / 'storage'):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
        files = [admin, member] if mode == 'legacy' else [admin]
        assert set(admin.parent.iterdir()) == set(files)
        for file in (*files, instance / 'compose.yaml'):
            assert stat.S_IMODE(file.stat().st_mode) == 0o600, file
        login = json.loads(admin.read_text(encoding='utf-8'))
        password = login['password']
        if mode == 'recovery':
            assert len(password) >= 8
        else:
            assert password == supplied
        assert login['name'] == ('admin' if mode == 'recovery' else '管理员') and login['url'] == origin + '/'
        assert ('token' in login) == (mode != 'password')
        secret_values = [password]
        if 'token' in login:
            secret_values.append(login['token'])
        if mode == 'legacy':
            old_member = json.loads(member.read_text(encoding='utf-8'))
            assert old_member['token'] != login['token'] and old_member['url'] == origin + '/'
            secret_values.append(old_member['token'])

        config = json.loads(require(dc('config', '--format', 'json'), 'Compose config'))
        project = config['name']
        assert project.startswith('cueback-') and project != 'cueback-team'
        server = config['services']['server']
        assert server['image'] == image and server['user'] == identity and server['pull_policy'] == 'never'
        assert not server.get('build') and server['read_only']
        assert '--allow-insecure-lan' in server['command'] and origin in server['command']
        assert server['ports'][0]['host_ip'] == '127.0.0.1'
        before = [sha256(f.read_bytes()).digest() for f in files]
        other_data = root / 'another instance data'
        other_data.mkdir()
        wrong_mount = dc('run', '--rm', '--no-deps', '-T', '--volume',
                         f'{other_data}:/var/lib/cueback', 'preflight', 'serve')
        assert wrong_mount.returncode and '实例的标记不匹配' in wrong_mount.stderr
        assert not list(other_data.iterdir()), 'a replacement data mount was initialized'
        require(dc('up', '-d', '--wait', '--wait-timeout', '120'), 'Compose startup')
        container_id = require(dc('ps', '-q', 'server'), 'Compose process')
        mounts = json.loads(require(run(['docker', 'inspect', '--format', '{{json .Mounts}}',
                                         container_id], instance), 'actual Docker mounts'))
        assert {m['Destination']: (m['Source'], m['RW']) for m in mounts} == {
            '/media': (str(media), False), '/models/embeddinggemma-2-740m.litertlm': (str(model), False),
            '/etc/cueback': (str(instance / 'auth'), False), '/var/lib/cueback': (str(state), True),
        }, mounts
        auth_data = json.loads(require(dc('exec', '-T', 'server', 'python', '-c',
                                          "print(open('/etc/cueback/team.json').read())"), 'container auth schema'))
        users = auth_data['users']
        assert auth_data['roots'] == ['/media'] and len(users) == len(files)
        assert users[0]['name'] == login['name'] and users[0]['password_hash'] != password
        assert users[0]['manage'] and users[0]['libraries'] == ['*']
        assert all('password' not in user and 'token' not in user for user in users)
        assert ('token_sha256' in users[0]) == ('token' in login)
        if 'token' in login:
            assert users[0]['token_sha256'] == sha256(login['token'].encode()).hexdigest()
        if mode == 'legacy':
            assert users[1] == {'name': '旧成员', 'token_sha256': sha256(old_member['token'].encode()).hexdigest(),
                                'libraries': [], 'manage': False, 'workspace_grants': True}

        def request(path, body=None, *, cookie=None, token=None, status=200):
            headers = {'Host': f'127.0.0.1:{port}'}
            if cookie:
                headers['Cookie'] = cookie
            if token:
                headers['Authorization'] = f'Bearer {token}'
            if body is not None:
                headers.update({'Origin': origin, 'Content-Type': 'application/json'})
            conn = HTTPConnection('127.0.0.1', port, timeout=15)
            try:
                conn.request('GET' if body is None else 'POST', path,
                             None if body is None else json.dumps(body), headers)
                response = conn.getresponse()
                assert response.status == status, (path, response.status)
                content = response.read()
                return response.headers, content
            finally:
                conn.close()

        index = request('/')[1]
        assert b'<html' in index and b'accounts.js' in index and b'accounts.css' in index
        assert request('/accounts.js')[1] and request('/accounts.css')[1]
        request('/api/capabilities', status=401)
        fingerprint = configured.split('模型指纹 ', 1)[1].splitlines()[0]

        def login_session(credentials, *, admin):
            headers, body = request('/api/session', credentials)
            assert json.loads(body) == {'ok': True}
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            caps = json.loads(request('/api/capabilities', cookie=cookie)[1])
            assert caps['mode'] == 'team' and caps['model_enabled'] and caps['can_manage'] == admin
            assert caps['model_fingerprint'] == fingerprint
            assert json.loads(request('/api/libraries', cookie=cookie)[1]) == {'libraries': []}
            if not admin:
                request('/api/libraries', {'path': '/media'}, cookie=cookie, status=403)
            return cookie

        request('/api/session', {'name': login['name'], 'password': 'wrong password'}, status=401)
        admin_cookie = login_session({'name': login['name'], 'password': password}, admin=True)
        if 'token' in login:
            login_session({'token': login['token']}, admin=True)
            assert json.loads(request('/api/capabilities', token=login['token'])[1])['can_manage']
        if mode == 'legacy':
            login_session({'token': old_member['token']}, admin=False)
            assert not json.loads(request('/api/capabilities', token=old_member['token'])[1])['can_manage']
        else:
            new_member = {'name': '网页成员', 'password': secrets.token_urlsafe(18)}
            secret_values.append(new_member['password'])
            created = json.loads(request('/api/team/accounts', new_member, cookie=admin_cookie, status=201)[1])
            assert created['account']['name'] == new_member['name'] and 'temporary_password' not in created
            login_session(new_member, admin=False)
        second = run(setup, root)
        assert second.returncode == 1 and '部署目录已存在' in second.stderr
        assert before == [sha256(f.read_bytes()).digest() for f in files]
        logs = dc('logs', 'server')
        inspect = require(run(['docker', 'inspect', '--format', '{{json .Config}}', container_id], instance),
                          'actual command and environment')
        visible = (result.stdout + result.stderr + second.stdout + second.stderr + require(logs, 'server logs')
                   + logs.stderr + json.dumps(config, ensure_ascii=False) + json.dumps(auth_data, ensure_ascii=False)
                   + inspect)
        for secret in secret_values:
            assert secret not in visible and json.dumps(secret)[1:-1] not in visible, 'credential disclosed'
        print(f'{mode}: {project} {origin}/ · UID:GID {identity} · {fingerprint}')
    finally:
        require(dc('down', '--timeout', '10'), 'Compose cleanup')
        # A rootless daemon can map the service to a different host UID. Clean only
        # this temporary instance's verified storage through the same service user.
        storage = state / 'storage'
        if os.geteuid() not in (0, storage.stat().st_uid):
            assert storage.resolve() == root / 'state' / 'storage'
            script = """
import os
from pathlib import Path
import shutil
p = Path('/var/lib/cueback/storage')
assert p.resolve() == p and (p / '.cueback-instance').read_text().strip() == os.environ['CUEBACK_INSTANCE']
for child in p.iterdir():
    if child.is_dir() and not child.is_symlink():
        shutil.rmtree(child)
    else:
        child.unlink()
"""
            require(dc('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python', 'preflight', '-c', script),
                    'isolated storage cleanup')
            storage.rmdir()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Local release image tag')
    parser.add_argument('--model', required=True, type=Path)
    parser.add_argument('--setup-dir', type=Path, default=TEMPLATES, help='Directory containing the three release templates')
    parser.add_argument('--uid', type=int, default=os.geteuid() or 10001)
    parser.add_argument('--gid', type=int, default=os.getegid() or 10001)
    args = parser.parse_args()
    for mode in ('password', 'recovery', 'legacy'):
        with TemporaryDirectory(prefix='cueback-lan-smoke-') as directory:
            smoke(Path(directory).resolve(strict=True), args.image, args.model.resolve(strict=True),
                  args.setup_dir.resolve(strict=True), args.uid, args.gid, mode)


if __name__ == '__main__':
    main()
