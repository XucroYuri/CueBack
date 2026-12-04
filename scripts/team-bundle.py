"""Build and audit CueBack's team-only desktop installer (Python 3.11+)."""

from argparse import ArgumentParser
from contextlib import suppress
from filecmp import cmp
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile

if sys.version_info < (3, 11):
    raise SystemExit('team-bundle.py requires Python 3.11 or newer')

import tomllib

ROOT = Path(__file__).resolve().parent.parent
TEAM = ROOT / 'desktop' / 'team-client'
SRC = TEAM / 'src-tauri'
REPORT = ROOT / 'desktop' / '.build' / 'team' / 'bundle-report.json'
TAURI_CLI = ROOT / 'desktop' / 'node_modules' / '@tauri-apps' / 'cli' / 'tauri.js'
CLIENT_BUILDER = ROOT / 'scripts' / 'build-client.py'
CLIENT_SKILL = ROOT / 'client' / 'skill' / 'SKILL.md'
CLIENT_TARGETS = {
    'aarch64-apple-darwin': 'darwin-arm64',
    'x86_64-apple-darwin': 'darwin-amd64',
    'aarch64-unknown-linux-gnu': 'linux-arm64',
    'x86_64-unknown-linux-gnu': 'linux-amd64',
}
MIB = 1024 * 1024
PERSONAL_BASELINES = {
    ('x86_64-unknown-linux-gnu', '.deb'): 57_850_730,
    ('x86_64-pc-windows-msvc', '.exe'): 328_722_508,
    ('aarch64-apple-darwin', '.dmg'): 33_087_998,
    ('x86_64-apple-darwin', '.dmg'): 18_831_212,
}
BUNDLE_PATTERNS = {'deb': 'deb/*.deb', 'nsis': 'nsis/*.exe', 'dmg': 'dmg/*.dmg', 'app': 'macos/*.app'}
DEBIAN_PLAYBACK_PACKAGES = {'gstreamer1.0-plugins-good', 'gstreamer1.0-libav'}
FORBIDDEN_CRATES = {'command-group', 'tauri-plugin-dialog', 'tauri-plugin-shell'}
FORBIDDEN_MEDIA_NAMES = (
    'ffmpeg', 'ffprobe', 'libavcodec', 'libavdevice', 'libavfilter', 'libavformat',
    'libavutil', 'libgstlibav', 'libpostproc', 'libswresample', 'libswscale',
)
FORBIDDEN_NAMES = FORBIDDEN_MEDIA_NAMES + (
    'sidecar', 'cueback-service', 'litert', 'python', 'pyinstaller',
    'webview2runtimeinstaller', 'msedgewebview2.exe',
)
FORBIDDEN_SUFFIXES = {'.gguf', '.litertlm', '.onnx', '.pt', '.pth', '.safetensors', '.tflite'}


def require(condition, message):
    if not condition:
        raise SystemExit(f'team-only check failed: {message}')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def audit_payload_names(root):
    forbidden = [
        path.relative_to(root).as_posix()
        for path in root.rglob('*')
        if any(name in path.name.lower() for name in FORBIDDEN_NAMES)
        or path.suffix.lower() in FORBIDDEN_SUFFIXES
    ]
    require(not forbidden, f'forbidden payload files under {root}: {forbidden[:10]}')


def audit_contract():
    config = read_json(SRC / 'tauri.conf.json')
    require(config.get('identifier') == 'app.cueback.team', 'team app identifier changed')
    require(config.get('mainBinaryName') == 'cueback-team', 'team app binary name changed')
    assets = ['../launcher/index.html', '../launcher/launcher.js', '../launcher/launcher.css',
              '../../shared/launcher-base.css']
    require(config['build'].get('frontendDist') == assets and all((SRC / name).is_file() for name in assets),
            'team build must use the bundled launcher assets')
    audit_payload_names(TEAM / 'launcher')

    app = config['app']
    require(not app.get('withGlobalTauri'), 'team app must keep the global Tauri API disabled')
    security = app['security']
    require(security.get('capabilities') == ['team-launcher'], 'team app must load only the launcher capability')
    capability = read_json(SRC / 'capabilities' / 'team-launcher.json')
    require(capability.get('identifier') == 'team-launcher' and capability.get('local') is True
            and 'remote' not in capability and capability.get('webviews') == ['launcher']
            and not capability.get('windows') and capability.get('permissions') == ['allow-connect-team'],
            'team-launcher must grant connect_team to the local launcher only')

    bundle = config['bundle']
    require(bundle.get('active') is True, 'team packaging must be enabled')
    require(not (bundle.get('resources') or bundle.get('externalBin')),
            'base team configuration must keep resources and external binaries empty')
    require(bundle['windows']['webviewInstallMode'].get('type') == 'embedBootstrapper',
            'team installer must use the WebView2 bootstrapper')
    audit_debian_dependencies(', '.join(bundle['linux']['deb']['depends']), DEBIAN_PLAYBACK_PACKAGES)

    lock = tomllib.loads((SRC / 'Cargo.lock').read_text(encoding='utf-8'))
    crates = {package['name'] for package in lock['package']}
    forbidden = FORBIDDEN_CRATES.intersection(crates) | {
        name for name in crates if any(token in name for token in ('ffmpeg', 'litert', 'python'))
    }
    require(not forbidden, f'forbidden locked crates: {sorted(forbidden)}')


def check(_):
    audit_contract()
    print('Team-only source and packaging contract passed.')


def single_bundle(bundle_dir, bundle):
    pattern = BUNDLE_PATTERNS[bundle]
    matches = sorted(bundle_dir.glob(pattern))
    require(len(matches) == 1, f'expected one {pattern} under {bundle_dir}, found {len(matches)}')
    return matches[0]


def tree_bytes(root):
    return sum(path.stat().st_size for path in root.rglob('*') if not path.is_symlink() and path.is_file())


def audit_linux_dynamic_libraries(root):
    readelf = shutil.which('readelf')
    require(readelf, 'readelf is required to audit Linux team binaries')
    forbidden = []
    for path in root.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open('rb') as handle:
            if handle.read(4) != b'\x7fELF':
                continue
        output = subprocess.check_output([readelf, '-d', str(path)], text=True, timeout=30)
        for library in re.findall(r'\(NEEDED\).*?\[([^\]]+)\]', output):
            if any(name in library.lower() for name in FORBIDDEN_MEDIA_NAMES):
                forbidden.append(f'{path.relative_to(root)} needs {library}')
    require(not forbidden, f'installed ELF files directly link FFmpeg libraries: {forbidden[:10]}')


def audit_tree(root):
    require(root.is_dir(), f'installed root must be a directory: {root}')
    audit_payload_names(root)
    if sys.platform == 'darwin':
        binary = root / 'Contents' / 'MacOS' / 'cueback-team'
    elif os.name == 'nt':
        binary = root / 'cueback-team.exe'
    else:
        binary = root / 'usr' / 'bin' / 'cueback-team'
    require(binary.is_file() and not binary.is_symlink() and binary.stat().st_size > 0,
            f'team executable missing or empty: {binary}')
    if sys.platform.startswith('linux'):
        with binary.open('rb') as handle:
            require(handle.read(4) == b'\x7fELF', f'team executable is not an ELF file: {binary}')
        audit_linux_dynamic_libraries(root)
    return binary


def audit_agent_cli(path):
    require(path.is_file() and not path.is_symlink() and os.access(path, os.X_OK),
            f'agent CLI missing or not executable: {path}')
    version = subprocess.check_output([str(path), '--version'], text=True, timeout=20).strip()
    require(re.fullmatch(r'cueback \d+\.\d+\.\d+', version), f'unexpected agent CLI version: {version!r}')
    skill = subprocess.check_output([str(path), 'skill', 'show'], timeout=20)
    require(skill == CLIENT_SKILL.read_bytes(), 'installed CLI must export the bundled CueBack skill')


def payload_metrics(root, binary):
    metrics = {
        'installed_binary': binary.relative_to(root).as_posix(),
        'installed_binary_bytes': binary.stat().st_size,
        'installed_tree_bytes': tree_bytes(root),
    }
    if sys.platform in ('linux', 'darwin'):
        cli = binary.with_name('cueback')
        audit_agent_cli(cli)
        metrics.update(installed_agent_cli=cli.relative_to(root).as_posix(),
                       installed_agent_cli_bytes=cli.stat().st_size,
                       installed_agent_cli_sha256=hashlib.sha256(cli.read_bytes()).hexdigest())
    return metrics


def debian_metadata(artifact):
    output = subprocess.check_output(
        ['dpkg-deb', '-f', str(artifact), 'Depends', 'Package', 'Version'], text=True, timeout=30,
    )
    return dict(line.split(': ', 1) for line in output.splitlines() if ': ' in line)


def audit_debian_dependencies(depends, required):
    groups = [re.findall(r'(?:^|\|)\s*([a-z0-9][a-z0-9+.-]*)', group) for group in depends.split(',')]
    names = {name for group in groups for name in group}
    forbidden = {name for name in names if any(token in name for token in FORBIDDEN_NAMES)}
    require(not forbidden, f'forbidden direct Debian dependencies: {sorted(forbidden)}')
    unconditional = {group[0] for group in groups if len(group) == 1}
    require(required <= unconditional, f'missing required Debian dependencies: {sorted(required - unconditional)}')


def audit_debian_package(artifact):
    metadata = debian_metadata(artifact)
    require(metadata.get('Package') == 'cue-back-team', 'team Debian package name changed')
    audit_debian_dependencies(metadata.get('Depends', ''), DEBIAN_PLAYBACK_PACKAGES | {'libwebkit2gtk-4.1-0', 'libgtk-3-0'})
    with TemporaryDirectory(prefix='cueback-team-deb-') as temp:
        root = Path(temp)
        subprocess.run(['dpkg-deb', '-x', str(artifact), temp], check=True)
        return metadata, payload_metrics(root, audit_tree(root))


def start_smoke(binary, timeout):
    require(timeout > 0, 'startup timeout must be positive')
    env = os.environ.copy()
    command = [str(binary)]
    if sys.platform.startswith('linux'):
        env['WEBKIT_DISABLE_COMPOSITING_MODE'] = '1'
        if not env.get('DISPLAY'):
            require(shutil.which('xvfb-run'), 'Linux startup needs DISPLAY or xvfb-run')
            command = ['xvfb-run', '-a', '--server-args=-screen 0 1280x800x24', *command]
        if shutil.which('dbus-run-session'):
            command = ['dbus-run-session', '--', *command]

    with TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as log:
        process = subprocess.Popen(
            command, cwd=binary.parent, env=env, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=os.name != 'nt',
        )
        try:
            process.wait(timeout=timeout)
            log.seek(0)
            require(False, f'installed team client exited during startup ({process.returncode}): {log.read()[-2000:]}')
        except subprocess.TimeoutExpired:
            print(f'Installed team client stayed running for {timeout:.1f}s.')
        finally:
            if os.name == 'nt':
                if process.poll() is None:
                    process.terminate()
            else:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def build_agent_cli(target, staging):
    go_target = CLIENT_TARGETS.get(target)
    require(go_target, f'no standalone agent CLI build for {target}')
    require(shutil.which('go'), 'Go 1.22 or newer is required to build the agent CLI')
    subprocess.run([sys.executable, str(CLIENT_BUILDER), '--target', go_target, '--out-dir', str(staging)], check=True)
    # Tauri discovers executables by Rust target suffix and signs nested macOS code.
    shutil.copy2(staging / f'cueback-{go_target}', staging / f'cueback-{target}')
    return json.dumps({'bundle': {'externalBin': [str(staging / 'cueback')]}})


def build(args):
    audit_contract()
    require(TAURI_CLI.is_file(), f'missing Tauri CLI: {TAURI_CLI}. Run npm --prefix desktop ci')
    node = shutil.which('node')
    require(node, 'node is required to run the Tauri CLI')
    default_bundles = 'deb' if sys.platform.startswith('linux') else 'nsis' if os.name == 'nt' else 'app,dmg'
    bundles = [bundle.strip() for bundle in (args.bundles or default_bundles).split(',')]
    require(set(bundles) <= BUNDLE_PATTERNS.keys(), f'unrecognized bundle request: {bundles}')
    installers = [bundle for bundle in bundles if bundle != 'app']
    require(len(installers) <= 1, 'request at most one installer format per report')
    command = [node, str(TAURI_CLI), 'build', '--ci', '--features', 'custom-protocol']
    target_dir = SRC / 'target'
    if args.target:
        target = args.target
        target_dir /= target
        command += ['--target', target]
    else:
        rust_info = subprocess.check_output(['rustc', '-vV'], text=True, timeout=15)
        target = next(line.removeprefix('host: ') for line in rust_info.splitlines() if line.startswith('host: '))
    with TemporaryDirectory(prefix='cueback-agent-cli-') as temp:
        if {'deb', 'app', 'dmg'}.intersection(bundles):
            command += ['--config', build_agent_cli(target, Path(temp).resolve())]
        command += ['--bundles', *bundles, '--', '--locked']
        subprocess.run(command, cwd=TEAM, check=True)

    bundle_dir = target_dir / 'release' / 'bundle'
    artifact = single_bundle(bundle_dir, installers[0] if installers else 'app')
    size = tree_bytes(artifact) if artifact.is_dir() else artifact.stat().st_size
    max_bytes = args.max_artifact_bytes if args.max_artifact_bytes is not None else (16 if artifact.suffix == '.deb' else 32) * MIB
    require(0 < size <= max_bytes, f'{artifact.name} is {size} bytes, expected between 1 and {max_bytes}')

    baseline = PERSONAL_BASELINES.get((target, artifact.suffix))
    savings = baseline - size if baseline is not None else None
    report = {
        'edition': 'team-only',
        'platform': sys.platform,
        'target': target,
        'bundles': ','.join(bundles),
        'artifact': artifact.relative_to(ROOT).as_posix(),
        'artifact_bytes': size,
        'artifact_mib': round(size / MIB, 2),
        'personal_baseline_artifact_bytes': baseline,
        'savings_bytes': savings,
        'savings_percent': round(100 * savings / baseline, 2) if baseline is not None else None,
        'max_artifact_bytes': max_bytes,
        'installed_binary': None,
        'installed_binary_bytes': None,
        'installed_tree_bytes': None,
        'dependencies': {},
    }
    if artifact.suffix == '.deb':
        report['dependencies'], metrics = audit_debian_package(artifact)
        report.update(metrics)
    elif 'app' in bundles:
        app = single_bundle(bundle_dir, 'app')
        report.update(payload_metrics(app, audit_tree(app)))

    write_report(REPORT, report)
    print(f'Team artifact {artifact.name} is {size} bytes ({size / MIB:.2f} MiB).')
    if baseline is not None:
        print(f'Same-target personal installer: {baseline} bytes. Size savings: {savings} bytes ({report["savings_percent"]:.2f}%).')
    if report['dependencies']:
        print(f'Debian dependencies: {report["dependencies"]["Depends"]}')
    print(f'Report written to {REPORT}')


def audit_installed(args):
    root = args.root.resolve()
    binary = audit_tree(root)
    metrics = payload_metrics(root, binary)
    if args.binary:
        installed = args.binary.resolve()
        require(installed.name == binary.name and installed.is_file() and cmp(installed, binary, shallow=False),
                f'installed executable differs from the audited executable: {installed}')
        if sys.platform in ('linux', 'darwin'):
            cli = installed.with_name('cueback')
            audit_agent_cli(cli)
            require(cmp(cli, binary.with_name('cueback'), shallow=False),
                    f'installed agent CLI differs from the audited executable: {cli}')
        binary = installed
    print(f'Installed tree {root} is {metrics["installed_tree_bytes"]} bytes. Payload audit passed.')
    print(f'Executable {binary} is {metrics["installed_binary_bytes"]} bytes.')
    if args.start:
        start_smoke(binary, args.startup_timeout)
    if args.report:
        report = read_json(args.report)
        report.update(metrics)
        write_report(args.report, report)


def main():
    parser = ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)

    check_parser = subparsers.add_parser('check', help='Audit the team-only source and packaging contract')
    check_parser.set_defaults(handler=check)

    build_parser = subparsers.add_parser('build', help='Build and audit the team-only installer')
    build_parser.add_argument('--target', help='Rust target triple')
    build_parser.add_argument('--bundles', help='Comma-separated Tauri bundles, e.g. deb or nsis')
    build_parser.add_argument('--max-artifact-bytes', type=int, help='Fail if the installer is larger')
    build_parser.set_defaults(handler=build)

    audit = subparsers.add_parser('audit-installed', help='Audit and optionally start an installed/extracted app')
    audit.add_argument('--root', type=Path, required=True)
    audit.add_argument('--binary', type=Path, help='Launch this installed copy of the audited executable')
    audit.add_argument('--start', action='store_true')
    audit.add_argument('--startup-timeout', type=float, default=6.0)
    audit.add_argument('--report', type=Path, help='Add audited installed size metrics to the bundle report')
    audit.set_defaults(handler=audit_installed)

    args = parser.parse_args()
    args.handler(args)


if __name__ == '__main__':
    main()
