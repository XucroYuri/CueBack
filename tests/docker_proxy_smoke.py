"""Check the documented HTTPS proxy from loopback with a temporary local certificate."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from docker_smoke import IMAGE, ROOT, free_port, run


NGINX = 'nginx:1.28.3-alpine3.23'
HOST = 'cueback.example.org'


def smoke(model, tmp):
    namespace = f'cueback-proxy-{uuid4().hex[:8]}'
    upstream_port = free_port()
    proxy_port = free_port()
    while proxy_port == upstream_port:
        proxy_port = free_port()
    origin = f'https://{HOST}:{proxy_port}'
    media = tmp / 'media'
    media.mkdir(mode=0o755)
    auth = tmp / 'auth'
    auth.mkdir(mode=0o755)
    tls = tmp / 'tls'
    tls.mkdir()
    conf = tmp / 'cueback.conf'
    cert = tls / 'fullchain.pem'
    key = tls / 'privkey.pem'
    run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-subj', f'/CN={HOST}', '-addext', f'subjectAltName=DNS:{HOST}',
        '-out', str(cert), '-keyout', str(key), capture_output=True)
    tokens = json.loads(run('docker', 'run', '--pull=never', '--rm', '--network', 'none',
                            IMAGE, 'team-token', capture_output=True).stdout)
    (auth / 'team.json').write_text(json.dumps({'roots': ['/media'], 'users': [
        {'name': 'proxy-smoke', 'token_sha256': tokens['token_sha256'], 'libraries': ['*'], 'manage': True},
    ]}))
    template = (ROOT / 'deploy/docker/nginx.conf.example').read_text()
    conf.write_text(template.replace('listen 443 ssl;', f'listen 127.0.0.1:{proxy_port} ssl;')
                    .replace('127.0.0.1:8312', f'127.0.0.1:{upstream_port}'))
    env = dict(os.environ, CUEBACK_BIND_IP='127.0.0.1', CUEBACK_HOST_PORT=str(upstream_port),
               CUEBACK_PUBLIC_URL=origin, CUEBACK_MEDIA_DIR=str(media),
               CUEBACK_MODEL_FILE=str(model), CUEBACK_CONFIG_DIR=str(auth))
    compose = ('docker', 'compose', '-f', str(ROOT / 'deploy/docker/compose.yaml'), '-p', namespace)
    proxy = ('docker', 'run', '--pull=never', '--rm', '--network', 'host',
             '--mount', f'type=bind,source={conf},target=/etc/nginx/conf.d/default.conf,readonly',
             '--mount', f'type=bind,source={tls},target=/etc/nginx/cueback-tls,readonly')

    def request(path, *, expect=200, host=None, request_origin=None, cookie=None):
        args = ['curl', '--silent', '--show-error', '--noproxy', '*', '--retry', '4',
                '--retry-connrefused', '--retry-max-time', '12', '--max-time', '18', '--dump-header', '-',
                '--resolve', f'{HOST}:{proxy_port}:127.0.0.1', '--cacert', str(cert)]
        payload = None
        if host:
            args.extend(['--header', f'Host: {host}'])
        if cookie:
            args.extend(['--header', f'Cookie: {cookie}'])
        if request_origin:
            args.extend(['--header', f'Origin: {request_origin}', '--header', 'Content-Type: application/json',
                         '--data-binary', '@-'])
            payload = json.dumps({'token': tokens['token']}).encode()
        raw = run(*args, origin + path, input=payload, capture_output=True).stdout
        header, _, body = raw.partition(b'\r\n\r\n')
        status_line, *fields = header.decode('iso-8859-1').split('\r\n')
        assert int(status_line.split()[1]) == expect, (status_line, body)
        response_headers = dict((key.lower(), value.strip()) for key, value in (line.split(':', 1) for line in fields))
        return response_headers, body

    guard = run('docker', 'run', '--pull=never', '--rm', '--network', 'none',
                IMAGE, 'serve', '--host', '0.0.0.0', '--team-config', '/etc/cueback/team.json',
                '--public-url', origin, check=False, capture_output=True, text=True)
    assert guard.returncode == 1 and '对外监听需提供 TLS 证书' in guard.stderr, guard

    run(*proxy, NGINX, 'nginx', '-t')
    try:
        run(*compose, 'up', '-d', '--wait', '--wait-timeout', '90', env=env)
        run(*proxy, '--name', namespace, '-d', NGINX, stdout=subprocess.DEVNULL)
        request('/')
        request('/', expect=403, host='wrong.invalid')
        request('/api/session', expect=403, request_origin=f'http://{HOST}:{proxy_port}')
        headers, _ = request('/api/session', request_origin=origin)
        cookie = headers['set-cookie']
        assert all(flag in cookie for flag in ('; Secure', '; HttpOnly', '; SameSite=Strict')), headers
        assert headers['cache-control'] == 'private, no-store', headers
        _, body = request('/api/capabilities', cookie=cookie.split(';', 1)[0])
        caps = json.loads(body)
        assert caps['mode'] == 'team' and caps['model_enabled'] and caps['can_manage'], caps
        print('HTTPS proxy passed with original Host and port, same-origin login, Secure cookie, and live model')
    finally:
        run('docker', 'stop', '--time', '5', namespace, check=False, capture_output=True)
        run(*compose, 'down', '-v', '--timeout', '10', env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    args = parser.parse_args()
    model = args.model.resolve(strict=True)
    if not model.is_file():
        parser.error('--model must point to a local weight file')
    with TemporaryDirectory(prefix='cueback-docker-proxy-') as folder:
        smoke(model, Path(folder))


if __name__ == '__main__':
    main()
