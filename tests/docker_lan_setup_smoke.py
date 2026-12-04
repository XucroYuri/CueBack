"""Exercise the offline first-run bundle, real Docker mounts, and team login."""
from __future__ import annotations

import argparse
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory


TEMPLATES = Path(__file__).resolve().parents[1] / 'deploy' / 'docker'


def run(command, cwd, text=None):
    return subprocess.run(command, cwd=cwd, input=text, capture_output=True, text=True, timeout=180)


def require(result, action):
    if result.returncode:
        raise RuntimeError(f'{action} failed\n' + '\n'.join(result.stderr.splitlines()[-12:]))
    return result.stdout.strip()


def smoke(root, image, model, templates, uid, gid):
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
    state.rmdir()

    result = run([*setup, '--media-probe', 'missing.txt'], root)
    assert result.returncode == 1 and 'missing.txt' in result.stderr
    assert not instance.exists() and not state.exists(), 'failed preflight left installation files'

    # Answer the real interactive prompts from the copied bundle and retry the bind IP.
    answers = [instance, '', 'bad-ip', '127.0.0.1', port, origin + '/', media, sample.name,
               model, state, uid, gid, '管理员', '普通成员', '']
    configured = require(run(assistant, root, '\n'.join(map(str, answers))), 'interactive setup')
    try:
        assert f'团队浏览器网址：{origin}/' in configured and f'容器 UID:GID {identity}' in configured
        admin = instance / 'credentials/admin.json'
        member = instance / 'credentials/member.json'
        for directory in (instance, admin.parent, state / 'storage'):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
        for file in (admin, member, instance / 'compose.yaml'):
            assert stat.S_IMODE(file.stat().st_mode) == 0o600, file
        logins = [json.loads(p.read_text(encoding='utf-8')) for p in (admin, member)]
        assert logins[0]['token'] != logins[1]['token']
        assert all(login['url'] == origin + '/' for login in logins)

        config = json.loads(require(dc('config', '--format', 'json'), 'Compose config'))
        project = config['name']
        assert project.startswith('cueback-') and project != 'cueback-team'
        server = config['services']['server']
        assert server['image'] == image and server['user'] == identity and server['pull_policy'] == 'never'
        assert not server.get('build') and server['read_only']
        before = [sha256(f.read_bytes()).digest() for f in (admin, member)]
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
        assert [user['token_sha256'] for user in auth_data['users']] == [
            sha256(login['token'].encode()).hexdigest() for login in logins]
        assert auth_data['users'][1]['libraries'] == [] and auth_data['users'][1]['workspace_grants']

        def request(path, body=None, *, cookie=None, status=200):
            headers = {'Host': f'127.0.0.1:{port}'}
            if cookie:
                headers['Cookie'] = cookie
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

        assert b'<html' in request('/')[1]
        request('/api/capabilities', status=401)
        for i, login in enumerate(logins):
            cookie = request('/api/session', {'token': login['token']})[0]['Set-Cookie'].split(';', 1)[0]
            caps = json.loads(request('/api/capabilities', cookie=cookie)[1])
            assert caps['mode'] == 'team' and caps['model_enabled'] and caps['can_manage'] == (i == 0)
            assert caps['model_fingerprint'] in configured
            assert json.loads(request('/api/libraries', cookie=cookie)[1]) == {'libraries': []}
            if i == 1:
                request('/api/libraries', {'path': '/media'}, cookie=cookie, status=403)
        second = run(setup, root)
        assert second.returncode == 1 and '部署目录已存在' in second.stderr
        assert before == [sha256(f.read_bytes()).digest() for f in (admin, member)]
        log = require(dc('logs', '--tail=30', 'server'), 'server logs')
        assert all(login['token'] not in configured + log + second.stdout + second.stderr for login in logins)
        print(f'{project} {origin}/ · UID:GID {identity} · {caps["model_fingerprint"]}')
        print('Interactive bundle, retry, no overwrite, real mounts, model, and both browser sessions passed.')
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
    with TemporaryDirectory(prefix='cueback-lan-smoke-') as directory:
        smoke(Path(directory).resolve(strict=True), args.image, args.model.resolve(strict=True),
              args.setup_dir.resolve(strict=True), args.uid, args.gid)


if __name__ == '__main__':
    main()
