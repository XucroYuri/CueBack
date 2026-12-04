#!/usr/bin/env python3
"""Run the actual extracted .fpk as an unprivileged account in offline Debian 12."""

import argparse
from hashlib import sha256
from http.client import HTTPConnection, HTTPSConnection
import json
import math
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import wave

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / 'artifacts' / 'fnos'


def container_check():
    assert os.geteuid() != 0
    assert sys.version_info[:3] == (3, 12, 15)
    assert os.confstr('CS_GNU_LIBC_VERSION') == 'glibc 2.36'
    from importlib.metadata import version
    assert version('litert-lm-api') == '0.20.0'
    os.umask(0o077)
    work = Path('/work')
    etc, var, data = [work / name for name in ('etc', 'var', '持久数据')]
    for folder in (etc, var, data):
        folder.mkdir()
    env = dict(os.environ, TRIM_APPDEST='/package/target', TRIM_PKGETC=str(etc), TRIM_PKGVAR=str(var),
               TRIM_UID=str(os.getuid()), TRIM_TEMP_LOGFILE=str(work / 'lifecycle.log'),
               TRIM_DATA_ACCESSIBLE_PATHS='/fixtures/media:/weight.litertlm:/work/持久数据',
               CUEBACK_MODEL='/incorrect-inherited-weight.litertlm')

    def run(script, *args, status=0, **kwargs):
        outcome = subprocess.run([f'/package/cmd/{script}', *args], env=env, capture_output=True,
                                 text=True, timeout=75, **kwargs)
        assert outcome.returncode == status, (script, args, outcome.stderr, outcome.returncode)
        return outcome.stdout

    def write(path, value):
        candidate = path.with_suffix('.next')
        candidate.write_text(json.dumps(value), encoding='utf-8')
        candidate.replace(path)

    token = json.loads(run('main', 'team-token'))
    assert token['token_sha256'] == sha256(token['token'].encode()).hexdigest()
    run('install_init', status=1)
    env['wizard_admin_sha256'] = token['token_sha256']
    run('install_init')
    run('install_callback')
    del env['wizard_admin_sha256']
    run('install_callback')
    server = etc / 'server.json'
    team_path = etc / 'team.json'
    config = json.loads(server.read_text())
    team = json.loads(team_path.read_text())
    assert config['host'] == '127.0.0.1' and config['port'] == 8312
    assert team['roots'] == [] and token['token'] not in team_path.read_text()
    assert team_path.stat().st_mode & 0o777 == 0o600 and server.stat().st_mode & 0o777 == 0o600
    run('main', 'status', status=3)

    port = 8312
    public_url = f'http://127.0.0.1:{port}'
    tls = None

    def request(path, body=None, *, status=200, authenticate=True, headers=None):
        opts = {'Authorization': f'Bearer {token["token"]}'} if authenticate else {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            opts.update({'Content-Type': 'application/json', 'Origin': public_url})
        conn = HTTPSConnection('127.0.0.1', port, timeout=20, context=tls) if tls else HTTPConnection('127.0.0.1', port, timeout=20)
        try:
            conn.request('GET' if body is None else 'POST', path, payload, opts | (headers or {}))
            response = conn.getresponse()
            result = response.read()
            if response.headers.get_content_type() == 'application/json':
                result = json.loads(result)
            assert response.status == status, (path, response.status)
            return response.headers, result
        finally:
            conn.close()

    def wait_for(check, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = check()
            if value is not None:
                return value
            time.sleep(0.2)
        raise TimeoutError(check.__name__)

    try:
        run('main', 'start')
        run('main', 'start')
        run('main', 'status')
        caps = request('/api/capabilities')[1]
        assert caps['mode'] == 'team' and not caps['model_enabled']
        request('/api/capabilities', status=401, authenticate=False)
        run('main', 'stop')
        run('main', 'status', status=3)
        run('main', 'stop')

        write(server, config | {'host': '0.0.0.0', 'public_url': 'http://127.0.0.1:8312'})
        run('main', 'start', status=1)
        write(server, config | {'host': '0.0.0.0', 'public_url': 'http://127.0.0.1:8312', 'allow_insecure_lan': True})
        run('config_callback')
        run('main', 'start')
        cookie = request('/api/session', {'token': token['token']}, authenticate=False)[0]['Set-Cookie']
        assert 'HttpOnly' in cookie and 'Secure' not in cookie
        run('main', 'stop')

        external_host = 'cueback.test'
        public_url = f'https://{external_host}:{port}'
        write(server, config | {'public_url': public_url})
        run('main', 'start')
        # Test the backend contract used by an HTTPS reverse proxy.
        request('/', headers={'Host': f'{external_host}:{port}'})
        request('/', status=403, headers={'Host': 'other.test'})
        cookie = request('/api/session', {'token': token['token']}, authenticate=False,
                         headers={'Host': f'{external_host}:{port}'})[0]['Set-Cookie']
        assert 'Secure' in cookie
        run('main', 'stop')

        public_url = f'https://127.0.0.1:{port}'
        tls = ssl.create_default_context(cafile='/fixtures/cert.pem')
        direct = config | {'host': '0.0.0.0', 'public_url': public_url, 'data_dir': str(data),
                           'tls_cert': '/fixtures/cert.pem', 'tls_key': '/fixtures/key.pem'}
        model = Path('/weight.litertlm')
        if model.is_file():
            direct['model'] = str(model)
        write(server, direct | {'data_dir': '/package'})
        run('config_callback', status=1)
        write(server, direct)
        team['roots'] = ['/no-permission']
        write(team_path, team)
        run('config_callback', status=1)
        team['roots'] = ['/fixtures/media']
        write(team_path, team)
        run('config_callback')
        with socket.socket() as busy:
            busy.bind(('0.0.0.0', 0))
            busy.listen()
            conflict = busy.getsockname()[1]
            write(server, direct | {'model': '', 'port': conflict, 'public_url': f'https://127.0.0.1:{conflict}'})
            run('main', 'start', status=1)
            run('main', 'status', status=3)
        write(server, direct)
        run('main', 'start')
        request('/api/session', {'token': token['token']}, status=403, authenticate=False,
                headers={'Origin': 'https://other.test'})
        cookie = request('/api/session', {'token': token['token']}, authenticate=False)[0]['Set-Cookie']
        assert 'Secure' in cookie and 'SameSite=Strict' in cookie
        session = {'Cookie': cookie.split(';', 1)[0]}
        caps = request('/api/capabilities', authenticate=False, headers=session)[1]
        assert caps['mode'] == 'team' and caps['can_manage'] and caps['model_enabled'] == model.is_file()
        assert bool(caps['model_fingerprint']) == model.is_file()
        assert b'CueBack' in request('/', authenticate=False)[1]
        assert request('/app.js', authenticate=False)[1]
        request('/api/libraries', {'path': '/fixtures'}, status=403)
        library_id = request('/api/libraries', {'path': '/fixtures/media'}, status=201)[1]['library']['id']

        def scanned():
            library, = request('/api/libraries')[1]['libraries']
            assert 'path' not in library
            return library if library['status'] != 'scanning' else None

        library = wait_for(scanned, 120)
        assert library['status'] == 'ready' and library['asset_count'] == 2, library
        query = '红色画面' if model.is_file() else ''
        results = request('/api/search', {'query': query, 'library_ids': [library_id]})[1]['results']
        assert results, library
        if model.is_file():
            assert results[0]['kind'] == 'semantic' and results[0]['title'] == 'red', results
        result = results[0]
        clip = request(f'/api/clips/{result["id"]}/trim', {'start_ms': 0, 'end_ms': 1000}, status=201)[1]['clip']

        def prepared():
            preview = request(f'/api/clips/{clip["id"]}/prepare', {})[1]
            assert preview['state'] != 'error', preview
            return preview if preview['state'] == 'ready' else None

        wait_for(prepared, 45)
        request(clip['preview_url'], status=401, authenticate=False)
        header, content = request(clip['preview_url'], status=206, headers={'Range': 'bytes=0-127'})
        assert len(content) == 128 and header['Content-Range'].startswith('bytes 0-127/') and b'ftyp' in content
        _, prefix = request(clip['source_url'], status=206, headers={'Range': 'bytes=0-63'})
        assert prefix == (Path('/fixtures/media') / f'{result["title"]}.mp4').read_bytes()[:64]
        _, stream = request(clip['continue_url'])
        assert b'moof' in stream

        restricted = json.loads(run('main', 'team-token'))
        restricted_row = {'name': 'reader', 'token_sha256': restricted['token_sha256'], 'libraries': [], 'manage': False}
        write(team_path, team | {'users': team['users'] + [restricted_row]})
        reader = {'Authorization': f'Bearer {restricted["token"]}'}
        assert request('/api/libraries', headers=reader)[1]['libraries'] == []
        request(clip['source_url'], status=404, headers=reader)
        restricted_row['workspace_grants'] = True
        write(team_path, team | {'users': team['users'] + [restricted_row]})
        members_url = f'/api/libraries/{library_id}/members'
        before = request(members_url)[1]
        request(members_url, {'revision': before['revision'], 'granted': ['reader']})
        assert request('/api/libraries', headers=reader)[1]['libraries'][0]['id'] == library_id

        run('main', 'stop')
        run('main', 'status', status=3)
        assert (data / 'catalog.sqlite3').is_file()
        run('main', 'start')
        assert request('/api/libraries')[1]['libraries'][0]['id'] == library_id
        assert request('/api/capabilities')[1]['model_fingerprint'] == caps['model_fingerprint']
        assert request('/api/libraries', headers=reader)[1]['libraries'][0]['id'] == library_id
        current = request(members_url)[1]
        request(members_url, {'revision': current['revision'], 'granted': []})
        request(clip['source_url'], status=404, headers=reader)
        restricted_row['libraries'] = [library_id]
        write(team_path, team | {'users': team['users'] + [restricted_row]})
        assert request('/api/libraries', headers=reader)[1]['libraries'][0]['id'] == library_id
        write(team_path, team)
        request('/api/capabilities', status=401, headers=reader)
        print(json.dumps({'uid': os.getuid(), 'python': sys.version.split()[0], 'litert': version('litert-lm-api'),
                          'glibc': os.confstr('CS_GNU_LIBC_VERSION'), 'model_fingerprint': caps['model_fingerprint'],
                          'media_count': library['asset_count'], 'lan': True, 'https': True,
                          'preview_range': len(content), 'source_range': len(prefix),
                          'continuation_bytes': len(stream), 'persistent_catalog': True}, ensure_ascii=False))
    except BaseException:
        for path in (work / 'lifecycle.log', var / 'control/service.log'):
            if path.is_file():
                print(f'{path}\n' + '\n'.join(path.read_text(errors='replace').splitlines()[-15:]), file=sys.stderr)
        raise
    finally:
        run('uninstall_init')
        run('main', 'status', status=3)


def host_check(args):
    model = args.model.resolve(strict=True) if args.model else None
    with TemporaryDirectory(prefix='smoke-', dir=ARTIFACTS) as folder:
        root = Path(folder)
        package, fixtures = root / 'package', root / 'fixtures'
        package.mkdir()
        fixtures.mkdir()
        subprocess.run(['tar', '-xf', args.fpk.resolve(strict=True), '-C', package], check=True)
        (package / 'target').mkdir()
        subprocess.run(['tar', '-xf', package / 'app.tgz', '-C', package / 'target'], check=True)
        assert (package / 'cmd' / 'main').stat().st_mode & 0o111
        assert not list((package / 'target').rglob('*.litertlm'))
        media = fixtures / 'media'
        media.mkdir()
        ffmpeg = package / 'target/python/bin/ffmpeg'
        image = root / 'frame.ppm'
        audio = root / 'tone.wav'
        for color, pixel, hz in [('red', b'\xff\x00\x00', 440), ('blue', b'\x00\x00\xff', 880)]:
            image.write_bytes(b'P6\n320 180\n255\n' + pixel * (320 * 180))
            with wave.open(str(audio), 'wb') as stream:
                stream.setparams((1, 2, 16000, 0, 'NONE', ''))
                samples = [int(4000 * math.sin(2 * math.pi * hz * i / 16000)) for i in range(48000)]
                stream.writeframes(struct.pack('<48000h', *samples))
            subprocess.run([ffmpeg, '-nostdin', '-y', '-hide_banner', '-loglevel', 'error',
                            '-loop', '1', '-framerate', '24', '-i', image, '-i', audio,
                            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-t', '3',
                            media / f'{color}.mp4'], check=True)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-noenc', '-days', '1',
                        '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                        '-keyout', fixtures / 'key.pem', '-out', fixtures / 'cert.pem'],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        uid, gid = os.getuid(), os.getgid()
        python = '/package/target/python/bin/python3.12'
        base = ['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                '--volume', f'{package}:/package:ro']
        rejected = subprocess.run(base + ['--env', 'TRIM_APPDEST=/package/target', '--entrypoint', '/package/cmd/main',
                                          args.image, 'status'], capture_output=True, check=False)
        assert rejected.returncode == 1 and '专用用户'.encode() in rejected.stderr
        extras = ['--volume', f'{model}:/weight.litertlm:ro'] if model else []
        subprocess.run(base + ['--init', '--user', f'{uid}:{gid}',
                               '--tmpfs', f'/work:rw,uid={uid},gid={gid},mode=0700',
                               '--volume', f'{fixtures}:/fixtures:ro',
                               '--volume', f'{Path(__file__).resolve()}:/verify/deploy/fnos/smoke.py:ro', *extras,
                               '--entrypoint', python, args.image, '-IB', '/verify/deploy/fnos/smoke.py', '--inside'], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fpk', type=Path, default=ARTIFACTS / 'cueback-team-x86_64.fpk')
    parser.add_argument('--model', type=Path)
    parser.add_argument('--image', default='debian:bookworm-slim')
    parser.add_argument('--inside', action='store_true', help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.inside:
        container_check()
    else:
        host_check(arguments)
