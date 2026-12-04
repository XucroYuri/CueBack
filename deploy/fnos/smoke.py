#!/usr/bin/env python3
"""Run the actual extracted .fpk as an unprivileged account in offline Debian 12."""

import argparse
import fcntl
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


def isolated_addresses():
    """Give the network-disabled container usable LAN addresses, then drop privileges."""
    first, second = os.urandom(2)
    ipv4 = f'10.{first}.{second}.41'
    ipv6 = f'fdcb:{first:x}:{second:x}::2'
    for host, family, address in (
        (ipv4, socket.AF_INET, struct.pack('16sH2x4s8x', b'lo:cueback', socket.AF_INET, socket.inet_aton(ipv4))),
        (ipv6, socket.AF_INET6, struct.pack('16sII', socket.inet_pton(socket.AF_INET6, ipv6), 128,
                                           socket.if_nametoindex('lo'))),
    ):
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            fcntl.ioctl(probe, 0x8916, address)  # SIOCSIFADDR
            if family == socket.AF_INET:
                netmask = struct.pack('16sH2x4s8x', b'lo:cueback', family, b'\xff' * 4)
                fcntl.ioctl(probe, 0x891c, netmask)  # SIOCSIFNETMASK
        for _ in range(20):
            with socket.socket(family) as probe:
                try:
                    probe.bind((host, 0))
                    break
                except OSError:
                    time.sleep(0.1)
        else:
            raise RuntimeError(f'Test interface did not acquire {host}')
    os.setgroups([])
    os.setgid(int(os.environ['SMOKE_GID']))
    os.setuid(int(os.environ['SMOKE_UID']))
    return ipv4, ipv6


def container_check():
    ipv4, ipv6 = isolated_addresses()
    assert os.geteuid() != 0
    assert sys.version_info[:3] == (3, 12, 15)
    assert os.confstr('CS_GNU_LIBC_VERSION') == 'glibc 2.36'
    from importlib.metadata import version
    assert version('litert-lm-api') == '0.20.0'
    os.umask(0o077)
    work = Path('/work')
    media = '/fixtures/团队 媒体'
    model = Path('/models/embeddinggemma-2.litertlm')
    data = work / '持久 数据'
    data.mkdir()
    log = work / 'lifecycle.log'
    authorized = f'{media}:/models:/fixtures:{data}'
    env = dict(os.environ, TRIM_APPDEST='/package/target', TRIM_UID=str(os.getuid()),
               TRIM_TEMP_LOGFILE=str(log), TRIM_DATA_ACCESSIBLE_PATHS=authorized,
               CUEBACK_MODEL='/incorrect-inherited-weight.litertlm')

    def app_dirs(name):
        etc, var = [work / name / folder for folder in ('etc', 'var')]
        for folder in (etc, var):
            folder.mkdir(parents=True)
        env.update(TRIM_PKGETC=str(etc), TRIM_PKGVAR=str(var))
        return etc, var

    def run(script, *args, status=0, message=None, **variables):
        outcome = subprocess.run([f'/package/cmd/{script}', *args], env=env | variables, capture_output=True,
                                 text=True, timeout=75)
        assert outcome.returncode == status, (script, args, outcome.stderr, outcome.returncode)
        if message:
            assert message in outcome.stderr and message in log.read_text(), (message, outcome.stderr)
        return outcome.stdout

    def write(path, value):
        candidate = path.with_suffix('.next')
        candidate.write_text(json.dumps(value), encoding='utf-8')
        candidate.replace(path)

    token = json.loads(run('main', 'team-token'))
    admin = {'wizard_admin_sha256': token['token_sha256'].upper()}
    assert token['token_sha256'] == sha256(token['token'].encode()).hexdigest()
    etc, var = app_dirs('legacy')
    # install_init runs before the bundled interpreter is available.
    run('install_init', status=1, message='token_sha256', TRIM_APPDEST='')
    run('install_init', TRIM_APPDEST='', **admin)
    run('install_callback', **admin)
    run('install_callback', wizard_host='203.0.113.7', wizard_admin_sha256='f' * 64)
    server, team_path = etc / 'server.json', etc / 'team.json'
    original = {path: path.read_bytes() for path in (server, team_path)}
    config = json.loads(original[server])
    team = json.loads(original[team_path])
    assert config['host'] == '127.0.0.1' and config['port'] == 8312
    assert team['roots'] == [] and team['users'][0]['token_sha256'] == token['token_sha256']
    assert token['token'] not in team_path.read_text()
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in original)
    run('main', 'status', status=3)

    port = 8312
    connect_host = '127.0.0.1'
    public_url = f'http://127.0.0.1:{port}'
    tls = None

    def request(path, body=None, *, status=200, authenticate=True, headers=None):
        opts = {'Authorization': f'Bearer {token["token"]}'} if authenticate else {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            opts.update({'Content-Type': 'application/json', 'Origin': public_url})
        conn = HTTPSConnection(connect_host, port, timeout=20, context=tls) if tls else HTTPConnection(connect_host, port, timeout=20)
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
        run('upgrade_init')
        run('main', 'status', status=3)
        run('upgrade_callback', wizard_port='8325', wizard_admin_sha256='a' * 64)
        assert all(path.read_bytes() == contents for path, contents in original.items())
        run('main', 'stop')

        # A legacy partial restore only fills the missing counterpart.
        partial, _ = app_dirs('restore-team')
        team_bytes = b'\n' + original[team_path]
        (partial / 'team.json').write_bytes(team_bytes)
        run('install_init')
        run('install_callback', wizard_network_mode='unrecognized')
        assert (partial / 'team.json').read_bytes() == team_bytes
        assert json.loads((partial / 'server.json').read_bytes()) == config | {'separate_query_model': False}
        partial, _ = app_dirs('restore-server')
        server_bytes = b'\n' + original[server]
        (partial / 'server.json').write_bytes(server_bytes)
        run('install_callback', status=1, message='token_sha256')
        assert (partial / 'server.json').read_bytes() == server_bytes and not (partial / 'team.json').exists()
        run('install_callback', wizard_media_root=media, **admin)
        assert json.loads((partial / 'team.json').read_bytes()) == team
        assert (partial / 'server.json').read_bytes() == server_bytes
        env.update(TRIM_PKGETC=str(etc), TRIM_PKGVAR=str(var))
        write(server, config | {'host': '0.0.0.0', 'public_url': 'http://127.0.0.1:8312'})
        run('main', 'start', status=1)
        write(server, config | {'host': '0.0.0.0', 'public_url': 'http://127.0.0.1:8312', 'allow_insecure_lan': True})
        run('config_callback')
        run('main', 'start')
        cookie = request('/api/session', {'token': token['token']}, authenticate=False)[0]['Set-Cookie']
        assert 'HttpOnly' in cookie and 'Secure' not in cookie
        run('main', 'stop')

        etc, var = app_dirs('proxy')
        external_host = 'cueback.test'
        public_url = f'https://{external_host}:{port}'
        run('install_init', **admin)
        assert public_url in run('install_callback', wizard_network_mode='proxy',
                                 wizard_public_url=f'https://CUEBACK.TEST:0{port}/', **admin)
        run('main', 'start')
        # Test the backend contract used by an HTTPS reverse proxy.
        request('/', headers={'Host': f'{external_host}:{port}'})
        request('/', status=403, headers={'Host': 'other.test'})
        cookie = request('/api/session', {'token': token['token']}, authenticate=False,
                         headers={'Host': f'{external_host}:{port}'})[0]['Set-Cookie']
        assert 'Secure' in cookie
        run('main', 'stop')

        # Test explicit HTTP against addresses assigned inside this offline network namespace.
        for name, connect_host in (('lan4', ipv4), ('lan6', ipv6)):
            etc, var = app_dirs(name)
            family = socket.AF_INET6 if ':' in connect_host else socket.AF_INET
            with socket.socket(family) as pick:
                pick.bind((connect_host, 0))
                port = pick.getsockname()[1]
            public_url = f'http://[{connect_host}]:{port}' if family == socket.AF_INET6 else f'http://{connect_host}:{port}'
            assert public_url in run('install_callback', wizard_network_mode='lan', wizard_host=connect_host,
                                     wizard_port=str(port), wizard_media_root=media, **admin)
            assert public_url in run('main', 'entrypoint')
            assert json.loads((etc / 'server.json').read_text())['allow_insecure_lan'] is True
            assert json.loads((etc / 'team.json').read_text())['roots'] == [media]
            run('main', 'start')
            request('/api/capabilities')
            cookie = request('/api/session', {'token': token['token']}, authenticate=False)[0]['Set-Cookie']
            assert 'Secure' not in cookie
            loopback = '::1' if family == socket.AF_INET6 else '127.0.0.1'
            with socket.socket(family) as other:
                assert other.connect_ex((loopback, port)) != 0
            run('main', 'stop')

        etc, var = app_dirs('new-deployment')
        server, team_path = etc / 'server.json', etc / 'team.json'
        def rejected(message, **fields):
            run('install_callback', status=1, message=message, **(admin | fields))
            assert not list(etc.iterdir()) and not (var / 'data').exists()
            assert token['token'] not in log.read_text() and token['token_sha256'] not in log.read_text().lower()

        for address in ('0.0.0.0', '::', '203.0.113.7', '224.0.0.1', '::ffff:8.8.8.8', '127.0.0.1'):
            rejected('可信内网 HTTP 需要', wizard_network_mode='lan', wizard_host=address)
        rejected('无法绑定', wizard_network_mode='lan', wizard_host=ipv4.rsplit('.', 1)[0] + '.42')
        rejected('回环监听', wizard_host=ipv4)
        rejected('站点根地址', wizard_network_mode='proxy', wizard_public_url='https://bad.test/app')
        rejected('站点根地址', wizard_network_mode='proxy', wizard_public_url='https://member@bad.test')
        rejected('有效的 IP', wizard_network_mode='proxy', wizard_public_url='https://%62ad.test')
        rejected('需要 HTTPS', wizard_network_mode='proxy', wizard_public_url='http://bad.test')
        for value in ('', '0', '1023', '65536', '8312.0', '８３１２'):
            rejected('服务端口', wizard_port=value)
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            rejected('已被占用', wizard_port=str(busy.getsockname()[1]))
        rejected('绝对路径', wizard_media_root='relative/media')
        rejected('绝对路径', wizard_data_dir='relative/data')
        rejected('须分开', wizard_media_root=media, wizard_data_dir=media + '/data')
        rejected('未获授权', wizard_media_root=media, TRIM_DATA_ACCESSIBLE_PATHS='')
        rejected('媒体根目录不可用', wizard_media_root='/fixtures/linked-media')
        rejected('媒体根目录不可用', wizard_media_root='/fixtures/denied')
        rejected('须与应用安装', wizard_data_dir=str(var / 'control'))
        rejected('数据目录不可写', wizard_data_dir='/fixtures')
        rejected('模型文件不可读', wizard_model='/fixtures/missing.litertlm')
        rejected('模型文件不可读', wizard_model='/fixtures/secret.litertlm')
        rejected('权重没有有效', wizard_model='/fixtures/invalid.litertlm')
        saved = data / 'catalog.sqlite3'
        saved.write_bytes(b'original database')
        rejected('已有 CueBack 数据', wizard_data_dir=str(data))
        assert saved.read_bytes() == b'original database'
        saved.unlink()

        connect_host = '127.0.0.1'
        with socket.socket() as pick:
            pick.bind((connect_host, 0))
            port = pick.getsockname()[1]
        public_url = f'https://127.0.0.1:{port}'
        tls = ssl.create_default_context(cafile='/fixtures/cert.pem')
        fields = dict(admin, wizard_network_mode='https', wizard_host='0.0.0.0', wizard_port=str(port),
                      wizard_public_url=public_url, wizard_tls_cert='/fixtures/cert.pem',
                      wizard_tls_key='/fixtures/key.pem', wizard_data_dir=str(data), wizard_media_root=media,
                      wizard_model=str(model) if model.is_file() else '')
        rejected('私钥', **(fields | {'wizard_tls_key': ''}))
        rejected('端口须与服务端口一致', **(fields | {'wizard_public_url': 'https://127.0.0.1'}))
        rejected('TLS 证书或私钥', **(fields | {'wizard_model': '', 'wizard_tls_cert': '/fixtures/invalid.litertlm'}))
        env['TRIM_DATA_ACCESSIBLE_PATHS'] = ''
        run('install_init', **fields)
        assert public_url in run('install_callback', wizard_path_check='after_grant', **fields)
        assert not server.exists() and not team_path.exists()
        staged = etc / '.first-install'
        assert staged.stat().st_mode & 0o777 == 0o700
        assert (staged / 'team.json').stat().st_mode & 0o777 == 0o600
        assert public_url in run('main', 'entrypoint')
        run('install_callback', wizard_model='/incorrect.litertlm')
        run('config_callback', status=1, message='未获授权')
        run('main', 'start', status=1, message='未获授权')
        run('main', 'status', status=3)
        assert not server.exists() and not team_path.exists() and not list(data.iterdir())
        env['TRIM_DATA_ACCESSIBLE_PATHS'] = authorized
        # A concurrently restored server file must survive publication of the pair.
        server.write_bytes(b'preserve my restored configuration')
        # Simulate interruption after the first link. A failing publication cleans up only its own link.
        os.link(staged / 'team.json', team_path)
        run('config_callback', status=1, message='已有 server.json')
        assert not team_path.exists() and server.read_bytes() == b'preserve my restored configuration'
        server.unlink()
        os.link(staged / 'team.json', team_path)
        assert public_url in run('config_callback')
        assert not staged.exists() and not list(data.iterdir())
        direct = json.loads(server.read_text())
        team = json.loads(team_path.read_text())
        assert direct['model'] == fields['wizard_model'] and direct['data_dir'] == str(data)
        assert direct['port'] == port and direct['allow_insecure_lan'] is False and team['roots'] == [media]
        with socket.socket() as busy:
            busy.bind(('0.0.0.0', port))
            busy.listen()
            run('main', 'start', status=1, message='已被占用')
            run('main', 'status', status=3)
            assert not list(data.iterdir())
        assert public_url in run('main', 'start')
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
        library_id = request('/api/libraries', {'path': media}, status=201)[1]['library']['id']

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
        assert prefix == (Path(media) / f'{result["title"]}.mp4').read_bytes()[:64]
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
        write(server, direct | {'separate_query_model': True})
        if not model.is_file():
            run('config_callback', status=1, message='独立查询模型需要配置 model')
            write(server, direct)
        run('main', 'start')
        assert request('/api/libraries')[1]['libraries'][0]['id'] == library_id
        updated_caps = request('/api/capabilities')[1]
        assert updated_caps['model_fingerprint'] == caps['model_fingerprint']
        assert updated_caps['query_model_mode'] == ('separate' if model.is_file() else 'none')
        if model.is_file():
            restart_results = request('/api/search', {'query': query, 'library_ids': [library_id]})[1]['results']
            assert restart_results[0]['id'] == result['id']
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
                          'media_count': library['asset_count'], 'first_install': ['loopback', 'proxy', 'lan4', 'lan6', 'https'],
                          'legacy_upgrade': True, 'partial_restore': True, 'deferred_grant': True,
                          'invalid_config_rollback': True, 'interrupted_publish_retry': True,
                          'search_top': result['title'], 'search_kind': result['kind'],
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
        for name in ('install', 'config'):
            steps = json.loads((package / 'wizard' / name).read_bytes())
            for step in steps:
                assert set(step) == {'stepTitle', 'items'}
                for field in step['items']:
                    assert field['type'] in ('text', 'password', 'select', 'switch', 'tips')
                    if field['type'] != 'tips':
                        assert field['field'].startswith('wizard_')
        media = fixtures / '团队 媒体'
        media.mkdir()
        (fixtures / 'linked-media').symlink_to(media.name, target_is_directory=True)
        (fixtures / 'denied').mkdir(mode=0)
        (fixtures / 'invalid.litertlm').write_bytes(b'no LiteRT header')
        secret = fixtures / 'secret.litertlm'
        secret.touch(mode=0)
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
        if uid == 0:
            # Root-run CI needs only the scratch fixtures to be readable after setuid.
            uid = gid = 65534
            os.chown(fixtures / 'key.pem', uid, gid)
        python = '/package/target/python/bin/python3.12'
        base = ['docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                '--volume', f'{package}:/package:ro']
        rejected = subprocess.run(base + ['--env', 'TRIM_APPDEST=/package/target', '--entrypoint', '/package/cmd/main',
                                          args.image, 'status'], capture_output=True, check=False)
        assert rejected.returncode == 1 and '专用用户'.encode() in rejected.stderr
        extras = ['--volume', f'{model}:/models/embeddinggemma-2.litertlm:ro'] if model else []
        subprocess.run(base + ['--init', '--cap-add', 'NET_ADMIN', '--security-opt', 'no-new-privileges',
                               '--env', f'SMOKE_UID={uid}', '--env', f'SMOKE_GID={gid}',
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
