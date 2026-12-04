"""Build the standalone CueBack client for Linux and macOS using only Go's standard library."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / 'client'
TARGETS = ('linux-amd64', 'linux-arm64', 'darwin-amd64', 'darwin-arm64')


def build(targets, output):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.cueback-build-', dir=output) as temp:
        staging = Path(temp)
        for target in targets:
            system, arch = target.split('-')
            binary = staging / f'cueback-{target}'
            env = dict(os.environ, GOOS=system, GOARCH=arch, CGO_ENABLED='0', GOWORK='off',
                       GOTOOLCHAIN='local', GOPROXY='off', GOSUMDB='off')
            subprocess.run(['go', 'build', '-buildvcs=false', '-trimpath', '-ldflags=-s -w -buildid=',
                            '-o', str(binary), '.'], cwd=CLIENT, env=env, check=True)
            binary.chmod(0o755)
        for target in targets:
            binary = staging / f'cueback-{target}'
            binary.replace(output / binary.name)
        sums = []
        for name in TARGETS:
            binary = output / f'cueback-{name}'
            if binary.is_file():
                digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                sums.append(f'{digest}  {binary.name}\n')
        manifest = staging / 'SHA256SUMS'
        manifest.write_text(''.join(sums), encoding='ascii')
        manifest.replace(output / manifest.name)
    for target in targets:
        print(output / f'cueback-{target}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=TARGETS, action='append', help='repeatable, default builds all four')
    parser.add_argument('--out-dir', type=Path, default=CLIENT / 'dist')
    args = parser.parse_args()
    build(list(dict.fromkeys(args.target or TARGETS)), args.out_dir.resolve())


if __name__ == '__main__':
    main()
