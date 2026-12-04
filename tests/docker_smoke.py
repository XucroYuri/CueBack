"""Opt-in Compose acceptance test using local EmbeddingGemma 2 weights."""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from shlex import join
import socket
import subprocess
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
IMAGE = 'cueback-team-server:dev'
SCENE_QUERY = '男主与女主深情对视，慢慢靠近对方，脸越凑越近，即将吻在一起'


def run(*command, check=True, **kwargs):
    return subprocess.run(command, cwd=ROOT, check=check, timeout=120, **kwargs)


def media_fixture(work):
    media = work / 'media'
    media.mkdir(mode=0o755)
    page = (ROOT / 'CueBack-片段播放示例.html').read_text(encoding='utf-8')
    match = re.search(r'<script type="application/json" id="media-library">(.*?)</script>', page, re.S)
    clip = json.loads(match[1])['a']['clip']
    prefix, encoded = clip.split(',', 1)
    assert prefix == 'data:video/mp4;base64'
    scene = work / 'scene.mp4'
    scene.write_bytes(base64.b64decode(encoded, validate=True))
    ffmpeg = ('ffmpeg', '-nostdin', '-v', 'error')
    encode = ('-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p')
    run(*ffmpeg, '-ss', '3', '-i', str(scene), '-t', '6.5', '-an', *encode,
        str(media / 'asset-a.mp4'))
    run(*ffmpeg, '-f', 'lavfi', '-i', 'color=blue:s=320x180:r=24:d=3',
        '-f', 'lavfi', '-i', 'sine=frequency=880:sample_rate=48000:duration=3',
        *encode, '-c:a', 'aac', str(media / 'asset-b.mp4'))
    return media


def check_video(work, name, data, duration, audio=False):
    movie = work / name
    movie.write_bytes(data)
    info = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-show_format',
                          '-of', 'json', str(movie), capture_output=True).stdout)
    codecs = {stream['codec_name'] for stream in info['streams']}
    assert codecs == ({'h264', 'aac'} if audio else {'h264'}), info
    actual_duration = float(info['format']['duration'])
    assert abs(actual_duration - duration) < 0.15, info
    run('ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(movie), '-f', 'null', '-')
    return round(actual_duration, 3)


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def smoke(model, port, directory, keep):
    run('docker', 'image', 'inspect', IMAGE, stdout=subprocess.DEVNULL)
    project = f'cueback-smoke-{uuid4().hex[:8]}'
    origin = f'http://127.0.0.1:{port}'
    media = media_fixture(directory)
    config = directory / 'auth'
    config.mkdir(mode=0o755)
    token_info = json.loads(run('docker', 'run', '--pull=never', '--rm', '--network', 'none',
                                IMAGE, 'team-token', capture_output=True).stdout)
    token = token_info['token']
    token_file = directory / 'token'
    with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
        output.write(token + '\n')
    admin = {'name': 'smoke-admin', 'token_sha256': token_info['token_sha256'], 'libraries': ['*'], 'manage': True}

    def write_users(users):
        stage = config / 'team.json.next'
        stage.write_text(json.dumps({'roots': ['/media'], 'users': users}), encoding='utf-8')
        stage.chmod(0o644)  # The enclosing host test directory is mode 0700.
        stage.replace(config / 'team.json')

    write_users([admin])
    env = dict(os.environ, CUEBACK_BIND_IP='127.0.0.1', CUEBACK_HOST_PORT=str(port),
               CUEBACK_PUBLIC_URL=origin, CUEBACK_MEDIA_DIR=str(media),
               CUEBACK_CONFIG_DIR=str(config), CUEBACK_MODEL_FILE=str(model))
    compose = ('docker', 'compose', '-f', str(ROOT / 'deploy/docker/compose.yaml'), '-p', project)

    def dc(*args, **kwargs):
        return run(*compose, *args, env=env, **kwargs)

    def request(path, body=None, *, status=200, auth=True, headers=None):
        default = {'Authorization': f'Bearer {token}'} if auth else {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode()
            default.update({'Content-Type': 'application/json', 'Origin': origin})
        conn = HTTPConnection('127.0.0.1', port, timeout=65)
        try:
            conn.request('GET' if body is None else 'POST', path, payload, default | (headers or {}))
            response = conn.getresponse()
            data = response.read()
            info = response.headers
            if info.get_content_type() == 'application/json':
                data = json.loads(data)
            assert response.status == status, (path, response.status, data)
            return info, data
        finally:
            conn.close()

    def wait_until(check, *, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = check()
            if result is not None:
                return result
            time.sleep(0.5)
        raise TimeoutError(f'{check.__name__} did not finish')

    def scanned():
        details = request('/api/libraries')[1]['libraries'][0]
        return details if details['status'] not in ('queued', 'scanning') else None

    def ready():
        preview = request(f'/api/clips/{trimmed["id"]}/prepare', {})[1]
        assert preview['state'] != 'error', preview
        return preview if preview['state'] == 'ready' else None

    def search(text):
        return request('/api/search', {'query': text, 'library_ids': [library_id], 'limit': 5})[1]['results']

    try:
        print(f'Compose project {project} · {origin} · {directory}', flush=True)
        dc('up', '-d', '--wait', '--wait-timeout', '90')
        container_id = dc('ps', '-q', 'server', capture_output=True, text=True).stdout.strip()
        container = json.loads(run('docker', 'inspect', container_id, capture_output=True).stdout)[0]
        assert container['Config']['User'] == '10001:10001'
        assert container['HostConfig']['ReadonlyRootfs']
        port_binding, = container['HostConfig']['PortBindings']['8312/tcp']
        assert port_binding == {'HostIp': '127.0.0.1', 'HostPort': str(port)}, port_binding
        mounts = {m['Destination']: (m['Type'], m['RW']) for m in container['Mounts']}
        for path in ('/media', '/etc/cueback', '/models/embeddinggemma-2-740m.litertlm'):
            assert mounts[path] == ('bind', False), mounts
        assert mounts['/var/lib/cueback'] == ('volume', True), mounts
        request('/api/capabilities', auth=False, status=401)
        request('/', headers={'Host': 'wrong.invalid'}, status=403)
        request('/api/session', {'token': token}, auth=False, status=403,
                headers={'Origin': 'https://wrong.invalid'})
        session = request('/api/session', {'token': token}, auth=False)[0]['Set-Cookie']
        assert 'HttpOnly' in session and 'SameSite=Strict' in session and 'Secure' not in session
        caps = request('/api/capabilities', auth=False, headers={'Cookie': session.split(';', 1)[0]})[1]
        assert caps['mode'] == 'team' and caps['model_enabled'] and caps['can_manage']
        assert caps['model_fingerprint']
        request('/api/libraries', {'path': '/tmp'}, status=403)
        library_id = request('/api/libraries', {'path': '/media'}, status=201)[1]['library']['id']
        library = wait_until(scanned)
        assert library['status'] == 'ready' and library['asset_count'] == 2, library
        assert 'path' not in library
        hits = search(SCENE_QUERY)
        assert len(hits) == 2 and hits[0]['title'] == 'asset-a' and hits[0]['kind'] == 'semantic', hits
        blue = search('纯蓝色画面')
        assert blue[0]['title'] == 'asset-b' and blue[0]['kind'] == 'semantic', blue
        print(f'Semantic search passed · library {library_id} · {origin}', flush=True)

        # Bound the original sample with a manual out-point to exercise resume after the preview.
        trimmed = request(f'/api/clips/{blue[0]["id"]}/trim', {'start_ms': 0, 'end_ms': 1400},
                          status=201)[1]['clip']
        wait_until(ready, timeout=60)
        request(trimmed['preview_url'], auth=False, status=401)
        preview_headers, preview = request(trimmed['preview_url'])
        assert preview_headers.get_content_type() == 'video/mp4'
        preview_length = check_video(directory, 'preview.mp4', preview, 1.4, audio=True)
        range_headers, prefix = request(trimmed['preview_url'], status=206, headers={'Range': 'bytes=0-127'})
        assert range_headers['Content-Range'] == f'bytes 0-127/{len(preview)}' and prefix == preview[:128]
        source_headers, source_bytes = request(trimmed['source_url'], status=206, headers={'Range': 'bytes=0-63'})
        original = (media / 'asset-b.mp4').read_bytes()
        assert source_headers['Content-Range'] == f'bytes 0-63/{len(original)}' and source_bytes == original[:64]
        continuation_headers, continuation = request(trimmed['continue_url'])
        assert continuation_headers.get_content_type() == 'video/mp4' and b'moof' in continuation
        continuation_length = check_video(directory, 'continuation.mp4', continuation, 1.6, audio=True)

        request('/api/favorites', {'id': hits[0]['id'], 'saved': True})
        read_token = 'fixture-reader-' + uuid4().hex
        reader = {'name': 'reader', 'token_sha256': sha256(read_token.encode()).hexdigest(),
                  'libraries': [library_id], 'manage': False}
        write_users([admin, reader])
        assert not request('/api/capabilities', headers={'Authorization': f'Bearer {read_token}'})[1]['can_manage']
        write_users([])
        request('/', status=200)
        request('/api/capabilities', status=401)
        request('/api/capabilities', status=401, auth=False, headers={'Cookie': session.split(';', 1)[0]})
        write_users([admin])

        dc('up', '-d', '--force-recreate', '--wait', '--wait-timeout', '90')
        assert request('/api/capabilities')[1]['model_fingerprint'] == caps['model_fingerprint']
        assert request('/api/libraries')[1]['libraries'][0]['id'] == library_id
        assert hits[0]['id'] in request('/api/favorites')[1]['ids']
        assert search(SCENE_QUERY)[0]['id'] == hits[0]['id']
        print(json.dumps({'url': origin, 'volumes': mounts, 'model_fingerprint': caps['model_fingerprint'],
                          'library_id': library_id, 'scene': [(h['title'], h['evidence']) for h in hits],
                          'preview_seconds': preview_length, 'continue_seconds': continuation_length}, ensure_ascii=False))
    except BaseException:
        dc('logs', '--tail=30', 'server', check=False)
        raise
    finally:
        if keep:
            stop = join(['env', f'CUEBACK_MEDIA_DIR={media}', f'CUEBACK_CONFIG_DIR={config}',
                         f'CUEBACK_MODEL_FILE={model}', *compose, 'down', '-v'])
            print(f'Token file {token_file}\nProject {project}\nClean up with {stop}', flush=True)
        else:
            dc('down', '-v', '--timeout', '10')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--port', type=int)
    parser.add_argument('--keep', action='store_true', help='Keep the fixture service and print its credential file')
    args = parser.parse_args()
    model = args.model.resolve(strict=True)
    if not model.is_file():
        parser.error('--model must point to a local weight file')
    work = (nullcontext(tempfile.mkdtemp(prefix='cueback-docker-smoke-')) if args.keep
            else tempfile.TemporaryDirectory(prefix='cueback-docker-smoke-'))
    with work as directory:
        smoke(model, args.port or free_port(), Path(directory), args.keep)


if __name__ == '__main__':
    main()
