#!/usr/bin/env python3
"""Build a native x86_64 CueBack .fpk from the current source and locked inputs."""

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy' / 'fnos'
ARTIFACTS = ROOT / 'artifacts' / 'fnos'
FILENAME = 'cueback-team-x86_64.fpk'
ARCHIVES = ('ffmpeg_5.1.9.orig.tar.xz', 'x264_0.164.3095+gitbaee400.orig.tar.gz')
MEDIA_SCRIPT = ROOT / 'scripts' / 'build-fnos-ffmpeg.sh'


def sha256(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def download_inputs(cache, lock, offline):
    cache.mkdir(parents=True, exist_ok=True)
    for name, item in lock.items():
        path = cache / name
        if path.is_file() and sha256(path) == item['sha256']:
            continue
        if offline:
            raise RuntimeError(f'Missing or corrupt cached input: {path}')
        with TemporaryDirectory(prefix='download-', dir=cache) as work:
            candidate = Path(work) / name
            subprocess.run([
                'curl', '--fail', '--silent', '--show-error', '--location',
                '--connect-timeout', '15', '--max-time', '900', '--output', str(candidate), item['url'],
            ], check=True)
            if sha256(candidate) != item['sha256']:
                raise RuntimeError(f'Unexpected SHA-256 for {name}')
            candidate.replace(path)
    fnpack = cache / 'fnpack-1.3.4-linux-amd64'
    fnpack.chmod(0o755)
    return fnpack


def build_media(cache, output, image, jobs, offline):
    output.mkdir()
    if image:
        command = ['docker', 'run', '--rm', '--network', 'none', '--pull', 'never' if offline else 'missing',
                   '--platform', 'linux/amd64', '--user', f'{os.getuid()}:{os.getgid()}',
                   '--volume', f'{cache}:/inputs:ro', '--volume', f'{output}:/out',
                   '--volume', f'{MEDIA_SCRIPT}:/build-fnos-ffmpeg.sh:ro', '--entrypoint', '/bin/sh',
                   image, '/build-fnos-ffmpeg.sh', '/inputs', '/out', str(jobs)]
    else:
        command = ['/bin/sh', str(MEDIA_SCRIPT), str(cache), str(output), str(jobs)]
    logfile = ARTIFACTS / 'media-build.log'
    with logfile.open('wb') as log:
        if subprocess.run(command, stdout=log, stderr=subprocess.STDOUT).returncode:
            raise RuntimeError(f'FFmpeg build failed. See {logfile}.')
    subprocess.run([output / 'ffprobe', '-version'], check=True, stdout=subprocess.DEVNULL)
    encoders = subprocess.check_output([output / 'ffmpeg', '-hide_banner', '-encoders'], text=True)
    if 'libx264 ' not in encoders:
        raise RuntimeError('Built FFmpeg must provide the libx264 encoder.')


def package(stage, cache, media, version):
    shutil.copytree(DEPLOY / 'package', stage, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    app = stage / 'app'
    root_manifest = stage / 'manifest'
    root_manifest.write_text(re.sub(r'^version=.*$', f'version={version}', root_manifest.read_text(), flags=re.M))
    for command in (stage / 'cmd').iterdir():
        command.chmod(0o755)
    icons = ROOT / 'desktop' / 'src-tauri' / 'icons'
    shutil.copyfile(DEPLOY / 'ICON.PNG', stage / 'ICON.PNG')
    shutil.copyfile(icons / '128x128@2x.png', stage / 'ICON_256.PNG')

    shutil.copytree(ROOT / 'cueback', app / 'cueback', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    subprocess.run(['tar', '-xf', cache / 'python-3.12.15.tar.gz', '-C', app], check=True)
    bundle = app / 'python'
    site = bundle / 'lib' / 'python3.12' / 'site-packages'
    with ZipFile(next(cache.glob('litert_lm_api-0.20.0-py3-none-manylinux_2_27_x86_64.whl'))) as wheel:
        wheel.extractall(site)
    for tool in ('ffmpeg', 'ffprobe'):
        shutil.copyfile(media / tool, bundle / 'bin' / tool)
        (bundle / 'bin' / tool).chmod(0o755)
    notices = app / 'licenses'
    notices.mkdir()
    for filename in ('FFmpeg-COPYING', 'x264-COPYING'):
        shutil.copyfile(media / filename, notices / filename)
    shutil.copyfile(cache / 'LiteRT-LM-v0.20.0-LICENSE', notices / 'LiteRT-LM-LICENSE')
    shutil.copyfile(DEPLOY / 'sources.json', notices / 'sources.json')
    shutil.copyfile(MEDIA_SCRIPT, notices / MEDIA_SCRIPT.name)

    epoch = 1700000000
    for path in (stage, *stage.rglob('*')):
        os.utime(path, (epoch, epoch), follow_symlinks=False)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--media-builder-image', help='Debian 12 x86_64 image with gcc, make, pkg-config and dpkg-deb. '
                                                   'Defaults to building on a Debian 12 x86_64 host.')
    parser.add_argument('--jobs', type=int, default=min(10, os.cpu_count() or 1))
    parser.add_argument('--offline', action='store_true', help='Use only verified cached inputs and a local image.')
    parser.add_argument('--sign', action='store_true', help='Use a certificate already imported with official fnpack.')
    parser.add_argument('--key', type=Path, help='Use this developer private key for signing.')
    parser.add_argument('--cert', type=Path, help='Use this developer certificate for signing.')
    args = parser.parse_args()
    if platform.system() != 'Linux' or platform.machine() != 'x86_64' or not args.jobs > 0:
        parser.error('Build on Linux x86_64 with a positive job count.')
    if bool(args.key) != bool(args.cert):
        parser.error('--key and --cert must be supplied together.')
    if not args.media_builder_image and os.confstr('CS_GNU_LIBC_VERSION') != 'glibc 2.36':
        parser.error('Build on Debian 12 (glibc 2.36) or specify --media-builder-image.')
    if not re.search(r'^litert-lm-api==0\.20\.0\s*$', (ROOT / 'requirements-model.txt').read_text(), re.M):
        raise RuntimeError('Update the fnOS lock and wheel selection for the current LiteRT requirement.')
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    lock = json.loads((DEPLOY / 'sources.json').read_text())
    cache = ARTIFACTS / 'cache'
    fnpack = download_inputs(cache, lock, args.offline)
    with TemporaryDirectory(prefix='build-', dir=ARTIFACTS) as folder:
        work = Path(folder)
        stage = work / 'package'
        media = work / 'media'
        build_media(cache, media, args.media_builder_image, args.jobs, args.offline)
        app = package(stage, cache, media, version)
        command = [fnpack, 'build', '--directory', stage]
        if args.key:
            command += ['--key', args.key.resolve(strict=True), '--cert', args.cert.resolve(strict=True)]
        elif not args.sign:
            command.append('--nosign')
        subprocess.run(command, cwd=work, check=True)
        result = ARTIFACTS / FILENAME
        (work / 'cueback-team.fpk').replace(result)
        sources = ARTIFACTS / 'media-sources'
        sources.mkdir(exist_ok=True)
        for archive in ARCHIVES:
            shutil.copyfile(cache / archive, sources / archive)
        shutil.copyfile(MEDIA_SCRIPT, sources / MEDIA_SCRIPT.name)
        digest = sha256(result)
        (ARTIFACTS / 'SHA256SUMS').write_text(f'{digest}  {FILENAME}\n')
        payload = sorted(p for p in (app / 'cueback').rglob('*') if p.is_file())
        payload += [app / 'fnos.py', app / 'python/bin/ffmpeg', app / 'python/bin/ffprobe']
        (ARTIFACTS / 'PAYLOAD-SHA256SUMS').write_text(''.join(
            f'{sha256(path)}  {path.relative_to(app)}\n' for path in payload))
        print(f'{result}\n{result.stat().st_size} bytes\nSHA-256 {digest}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
