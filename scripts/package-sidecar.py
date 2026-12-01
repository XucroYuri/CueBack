"""Build and exercise CueBack's native PyInstaller service on the host OS."""

from argparse import ArgumentParser
from http.cookiejar import CookieJar
from importlib.util import find_spec
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / 'desktop' / '.build' / 'pyinstaller'
DIST = ROOT / 'desktop' / 'src-tauri' / 'dist'
SIDECAR = DIST / 'cueback-service'
SUFFIX = '.exe' if os.name == 'nt' else ''


def media_tools(directory):
    tools = []
    for name in ('ffmpeg', 'ffprobe'):
        source = (directory / (name + SUFFIX)) if directory else shutil.which(name)
        if not source or not Path(source).is_file():
            raise RuntimeError(f'Cannot find {name}. Install FFmpeg or supply --ffmpeg-dir.')
        source = Path(source).resolve()
        subprocess.run([str(source), '-version'], check=True, stdout=subprocess.DEVNULL, timeout=15)
        tools.append(source)
    encoders = subprocess.check_output([str(tools[0]), '-hide_banner', '-encoders'], text=True, timeout=15)
    if 'libx264 ' not in encoders:
        raise RuntimeError('FFmpeg must include the libx264 encoder for CueBack previews.')
    return tools


def expect_unauthorized(client, url):
    try:
        with client.open(url, timeout=10) as response:
            raise RuntimeError(f'Expected authentication failure, received HTTP {response.status}.')
    except HTTPError as error:
        error.close()
        if error.code != 401:
            raise RuntimeError(f'Expected HTTP 401, received HTTP {error.code}.') from None


def read_launch_url(process):
    first_line = Queue(maxsize=1)
    Thread(target=lambda: first_line.put(process.stdout.readline(8193)), daemon=True).start()
    try:
        hello = first_line.get(timeout=35)
        if len(hello) > 8192 or not hello.endswith('\n'):
            raise ValueError
        launch = json.loads(hello)['url']
        parts = urlsplit(launch)
        if parts.scheme != 'http' or parts.hostname != '127.0.0.1' or not parts.port or parts.path != '/launch' or not parts.query:
            raise ValueError
        return launch, f'http://127.0.0.1:{parts.port}'
    except (Empty, ValueError, KeyError, TypeError):
        raise RuntimeError('Frozen service did not send a valid loopback launch URL.') from None


def smoke(executable, model):
    with TemporaryDirectory(prefix='cueback service ') as folder:
        data = Path(folder) / '片库'
        env = {key: value for key, value in os.environ.items()
               if key not in ('CUEBACK_DESKTOP_PIPE', 'CUEBACK_MODEL', 'PYTHONHOME', 'PYTHONPATH')}
        if model:
            env['CUEBACK_MODEL'] = str(model.resolve(strict=True))
        args = [str(executable), 'serve', '--host', '127.0.0.1', '--port', '0', '--data-dir', str(data)]
        with subprocess.Popen(args, env=env, cwd=folder, stdout=subprocess.PIPE, encoding='utf-8') as process:
            try:
                launch, origin = read_launch_url(process)
                anonymous = build_opener(ProxyHandler({}))
                client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
                expect_unauthorized(anonymous, origin + '/api/capabilities')
                with client.open(launch, timeout=10) as response:
                    if response.url != origin + '/' or b'CueBack' not in response.read():
                        raise RuntimeError('Launch must redirect to the bundled CueBack page.')
                expect_unauthorized(anonymous, launch)
                with client.open(origin + '/api/capabilities', timeout=10) as response:
                    capabilities = json.load(response)
                    if capabilities.get('mode') != 'personal':
                        raise RuntimeError('The launch cookie did not authenticate personal mode.')
                    if model and not (capabilities.get('model_enabled') and capabilities.get('model_fingerprint')):
                        raise RuntimeError('Frozen helper could not activate the supplied model.')
                for resource in ('/app.js', '/style.css'):
                    with client.open(origin + resource, timeout=10) as response:
                        if not response.read(1):
                            raise RuntimeError(f'Web resource {resource} is empty.')
            finally:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
    print('Frozen service smoke passed: one-use launch, Cookie, personal API and bundled web assets.')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--ffmpeg-dir', type=Path, help='Optionally include a matching, redistributable portable ffmpeg/ffprobe pair.')
    parser.add_argument('--smoke-model', type=Path, help='Load a local .litertlm file during smoke testing; the weights stay external.')
    parser.add_argument('--smoke-only', type=Path, metavar='EXECUTABLE', help='Test a helper extracted from a finished installer.')
    args = parser.parse_args()
    if args.smoke_only:
        smoke(args.smoke_only.resolve(strict=True), args.smoke_model)
        return
    tools = media_tools(args.ffmpeg_dir)
    model_options = []
    if find_spec('litert_lm'):
        model_options = ['--collect-all', 'litert_lm', '--copy-metadata', 'litert-lm-api']
    elif args.smoke_model:
        parser.error('Install requirements-model.txt to freeze a model-capable helper.')
    subprocess.run([
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--onedir', '--console', '--noupx',
        '--name', 'cueback-service', '--paths', str(ROOT),
        '--distpath', str(DIST), '--workpath', str(BUILD / 'work'), '--specpath', str(BUILD),
        '--add-data', f'{ROOT / "cueback" / "web"}:cueback/web', *model_options, str(ROOT / 'desktop' / 'sidecar_entry.py'),
    ], cwd=ROOT, check=True)
    if args.ffmpeg_dir:
        for source, name in zip(tools, ('ffmpeg', 'ffprobe')):
            shutil.copy2(source, SIDECAR / (name + SUFFIX))
    smoke(SIDECAR / ('cueback-service' + SUFFIX), args.smoke_model)
    if args.smoke_model:
        print('Native model loaded from the supplied weights; the frozen service reported its fingerprint.')


if __name__ == '__main__':
    main()
