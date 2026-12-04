"""Exercise the Mac delivery kit locally. Only uname, ditto and the DSH operator are simulated."""
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

if sys.platform in ('linux', 'darwin'):
    import fcntl
    import pty
    import termios

from cueback.access import digest
from cueback.server import Application, Server

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / 'client/macos-test'
ARCH = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine())
TARGET = f'{sys.platform}-{ARCH}'
CLI = ROOT / 'client/dist' / f'cueback-{TARGET}'
DARWIN_RELEASES = {
    arch: ROOT / 'client/dist' / f'cueback-darwin-{arch}' for arch in ('amd64', 'arm64')
}
QUERY = '观众走到窗前'
PRIVATE_EVIDENCE = '私密测试字幕只应留在检索进程'
PRIVATE_TITLE = '测试专用保密素材名'


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def executable(file, text):
    file.write_text('#!/bin/sh\nset -eu\n' + text + '\n', encoding='utf-8')
    file.chmod(0o755)
    return file


def terminal_run(command, env, cwd, secret=None):
    """Give the real CLI a controlling TTY and type only after its no-echo prompt."""
    master, slave = pty.openpty()

    def attach_tty():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                            preexec_fn=attach_tty)
    os.close(slave)
    output = bytearray()
    prompted = False
    try:
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1)
            if not ready:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
            if not prompted and b'CueBack token: ' in output:
                if secret is None or termios.tcgetattr(master)[3] & termios.ECHO:
                    raise AssertionError('unexpected login or terminal echo was enabled')
                os.write(master, secret.encode() + b'\n')
                prompted = True
        else:
            raise AssertionError('timed out waiting for terminal exit')
        return proc.wait(timeout=5), output.decode(), prompted
    finally:
        os.close(master)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


@unittest.skipUnless(sys.platform in ('linux', 'darwin') and ARCH and (CLI.is_file() or shutil.which('go'))
                     and all(shutil.which(tool) for tool in ('node', 'ffmpeg', 'ffprobe')),
                     'requires a POSIX host, CueBack CLI or Go, Node and FFmpeg')
class MacDSHTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix='cueback-dsh-fixture-')
        cls.addClassCleanup(temp.cleanup)
        fixture = Path(temp.name)
        cls.cli = CLI
        if not cls.cli.is_file():
            output = fixture / 'cli'
            subprocess.run([sys.executable, str(ROOT / 'scripts/build-client.py'), '--target', TARGET,
                            '--out-dir', str(output)], check=True, capture_output=True, timeout=180)
            cls.cli = output / CLI.name
        library = fixture / 'cinema-sample'
        library.mkdir()
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=20:d=7',
                        '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', str(library / (PRIVATE_TITLE + '.mp4'))],
                       check=True, timeout=30)
        (library / (PRIVATE_TITLE + '.srt')).write_text(f'1\n00:00:04,200 --> 00:00:05,700\n{QUERY}。{PRIVATE_EVIDENCE}\n', encoding='utf-8')
        cls.secret = secrets.token_urlsafe(32)
        config = fixture / 'team.json'
        settings = {'roots': [str(library)], 'users': []}
        config.write_text(json.dumps(settings))
        app = Application(fixture / 'data', config)
        cls.addClassCleanup(app.close)
        cls.library_id = app.catalog.add_library(str(library))['id']
        app.catalog.scan(cls.library_id)
        settings['users'] = [{'name': 'reader', 'token_sha256': digest(cls.secret), 'libraries': [cls.library_id]}]
        config.write_text(json.dumps(settings))
        server = Server(('127.0.0.1', 0), app)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.url = server.public_url

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='cueback-mac-kit-')
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.share = self.folder / 'Download/CueBack/团队 测试'
        self.kit = self.share / 'macos-test'
        shutil.copytree(KIT, self.kit)
        self.home = self.folder / 'test home'
        self.home.mkdir()
        self.bin = self.folder / 'bin'
        self.bin.mkdir()
        self.profile = self.home / ('Library/Application Support' if sys.platform == 'darwin' else '.config') / 'cueback-client/profile.json'
        self.profile.parent.mkdir(parents=True)
        self.personal(self.url, self.secret)
        self.env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / '.config'),
                        PATH=str(self.bin) + os.pathsep + os.environ['PATH'], TRACE_DIR=str(self.folder),
                        CUEBACK_URL='http://127.0.0.1:1', CUEBACK_TOKEN=secrets.token_urlsafe(24), CUEBACK_ALLOW_INSECURE_LAN='1')
        executable(self.bin / 'uname', 'case "$1" in -s) echo Darwin ;; -m) echo "${TEST_ARCH:-x86_64}" ;; *) exit 2 ;; esac')
        executable(self.bin / 'sysctl', 'echo "${TEST_TRANSLATED:-0}"')
        executable(self.bin / 'dsh', '''[ "$#" = 2 ] && [ "$1" = headless ] && [ "$2" = - ] || exit 80
[ -z "${CUEBACK_TOKEN+x}${CUEBACK_URL+x}${CUEBACK_ALLOW_INSECURE_LAN+x}" ] || exit 81
cat > "$TRACE_DIR/dsh.stdin"
cmp "$TRACE_DIR/dsh.stdin" ./task/prompt.zh-CN.md
grep -Fxq 'node ./task/check.mjs verify' "$TRACE_DIR/dsh.stdin"
case "${DSH_TEST_MODE:-run}" in
    skip) exit 0 ;;
    fail) exit 29 ;;
    mask) node ./task/check.mjs verify || : ;;
    fail_after) node ./task/check.mjs verify || :; exit 29 ;;
    run) exec node ./task/check.mjs verify ;;
esac''')
        self.original_cli = executable(self.bin / 'record-cli', f'''printf '%s\\n' "$1" >> "$TRACE_DIR/cli.calls"
case "$1" in
    search) printf '%s\\n' "$@" > "$TRACE_DIR/search.args" ;;
    login) printf '%s\\n' "$@" > "$TRACE_DIR/login.args" ;;
esac
exec {shlex.quote(str(self.cli))} "$@"''')

    def personal(self, url, token):
        self.profile.write_text(json.dumps({'url': url, 'token': token, 'allow_insecure_lan': False}))
        self.profile.chmod(0o600)

    def run_kit(self, *options, cli=None, installed=False, secret=None, env=None, server=True):
        if cli is None:
            cli = self.original_cli
        command = ['/bin/sh', str(self.kit / 'run.sh')]
        if server:
            command.extend(['--server', self.url])
        if not installed:
            command.extend(['--cli', str(cli), '--cli-sha256', sha(cli)])
        command.extend(options)
        before = {p.relative_to(self.share): sha(p) for p in self.share.rglob('*') if p.is_file()}
        profile = self.profile.read_bytes() if self.profile.exists() else None
        code, text, prompted = terminal_run(command, self.env | (env or {}), self.home, secret)
        self.assertEqual(prompted, secret is not None, 'hidden login prompt count')
        found = re.search(r'可回传报告  (/tmp/cueback-mac\.[A-Za-z0-9]{8})/report\.json', text)
        self.assertIsNotNone(found, text)
        report_dir = Path(found[1])
        self.assertEqual(report_dir.resolve().parent, Path('/tmp').resolve())
        self.addCleanup(shutil.rmtree, report_dir)
        self.assertEqual([f.name for f in report_dir.iterdir()], ['report.json'])
        file = report_dir / 'report.json'
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        payload = file.read_text()
        for value in [self.secret, self.env['CUEBACK_TOKEN'], PRIVATE_TITLE, PRIVATE_EVIDENCE, QUERY]:
            self.assertNotIn(value, text + payload)
        self.assertEqual(before, {p.relative_to(self.share): sha(p) for p in self.share.rglob('*') if p.is_file()})
        self.assertEqual(self.profile.read_bytes() if self.profile.exists() else None, profile)
        return code, json.loads(payload)

    def test_hidden_login_real_client_service_search_and_preview(self):
        # A stale personal profile and ambient environment must not redirect the run.
        self.personal('http://127.0.0.1:1', 'stale-test-login')
        padded = self.url.replace('http://', 'HTTP://').replace('127.0.0.1:', '127.0.0.1:000')
        code, report = self.run_kit('--query', QUERY, secret=self.secret, server=False,
                                    env={'CUEBACK_TEST_SERVER': padded + '/'})
        self.assertEqual(code, 0, report)
        self.assertEqual((report['result'], report['dsh_exit'], report['service_origin']), ('pass', 0, self.url))
        self.assertEqual(report['library_id'], self.library_id)
        self.assertEqual([report[k] for k in ('start_ms', 'end_ms', 'play_start_ms', 'duration_ms', 'hit_offset_ms')],
                         [4200, 5700, 1200, 7000, 3000])
        self.assertEqual(report['duration_check'], 'within_250_ms')
        self.assertGreater(report['preview_bytes'], 0)
        self.assertRegex(report['preview_sha256'], r'^[0-9a-f]{64}$')
        self.assertEqual((self.folder / 'cli.calls').read_text().splitlines(),
                         ['--version', 'login', 'status', '--version', 'status', 'libraries', 'search', 'clip', 'prepare', 'preview'])
        self.assertEqual((self.folder / 'login.args').read_text().splitlines(), ['login', '--url', self.url])
        self.assertEqual((self.folder / 'search.args').read_text().splitlines(), ['search', '--library', self.library_id, '--limit', '1', '--', QUERY])
        self.assertEqual((self.folder / 'dsh.stdin').read_bytes(), (KIT / 'prompt.zh-CN.md').read_bytes())

    def test_explicit_existing_login_and_empty_or_invisible_library(self):
        code, report = self.run_kit('--reuse-login', '--library', self.library_id, '--query', 'unrelated-test')
        self.assertEqual((code, report['error']['code']), (1, 'empty_search'))
        code, report = self.run_kit('--reuse-login', '--library', 'unauthorized-test-library')
        self.assertEqual((code, report['error']['stage'], report['error']['code']), (1, 'libraries', 'library_not_authorized_or_missing'))
        self.assertNotIn('login', (self.folder / 'cli.calls').read_text().splitlines())

    def test_reuse_wrong_origin_and_private_http_fail_before_credentials(self):
        self.personal('http://127.0.0.1:1', 'stale-test-login')
        code, report = self.run_kit('--reuse-login')
        self.assertEqual((code, report['error']['code']), (1, 'existing_profile_wrong_origin'))
        code, report = self.run_kit('--server', 'http://192.168.20.15:8800')
        self.assertEqual((code, report['error']['code']), (1, 'lan_http_requires_explicit_opt_in'))
        self.assertFalse((self.folder / 'cli.calls').exists())
        self.assertFalse((self.folder / 'dsh.stdin').exists())

    def test_bad_token_is_structured_and_never_reaches_dsh(self):
        code, report = self.run_kit(secret='invalid-test-login')
        self.assertEqual((code, report['error']), (1, {'stage': 'login', 'code': 'unauthorized', 'exit': 1, 'http_status': 401}))
        self.assertFalse((self.folder / 'dsh.stdin').exists())

    def test_wrong_status_stops_before_dsh_and_search(self):
        cli = executable(self.bin / 'wrong-status', f'''if [ "$1" = status ]; then
    echo '{{"schema_version":1,"url":"https://other.invalid","capabilities":{{}}}}'
    exit 0
fi
exec {shlex.quote(str(self.cli))} "$@"''')
        code, report = self.run_kit('--reuse-login', cli=cli)
        self.assertEqual((code, report['error']['code']), (1, 'wrong_service_origin'))
        self.assertFalse((self.folder / 'dsh.stdin').exists())

    def test_dsh_failure_or_success_without_running_check(self):
        for mode, expected_code, error in [('fail', 29, 'dsh_failed'), ('skip', 1, 'dsh_did_not_run_check'),
                                           ('fail_after', 29, 'dsh_failed')]:
            with self.subTest(mode=mode):
                code, report = self.run_kit('--reuse-login', '--query', QUERY, env={'DSH_TEST_MODE': mode})
                self.assertEqual((code, report['error']['code']), (expected_code, error))
                self.assertEqual(report['dsh_exit'], 0 if mode == 'skip' else 29)

    def test_preserve_cli_error_even_if_dsh_masks_it_or_fails_separately(self):
        cli = executable(self.bin / 'fail-search', f'''if [ "$1" = search ]; then
    echo '{{"error":{{"code":"forbidden","message":"{PRIVATE_EVIDENCE}","http_status":403}}}}' >&2
    exit 37
fi
exec {shlex.quote(str(self.cli))} "$@"''')
        for mode, expected_exit, dsh_exit in [('mask', 37, 0), ('fail_after', 29, 29)]:
            with self.subTest(mode=mode):
                code, report = self.run_kit('--reuse-login', cli=cli, env={'DSH_TEST_MODE': mode})
                self.assertEqual((code, report['dsh_exit']), (expected_exit, dsh_exit))
                self.assertEqual(report['error'], {'stage': 'search', 'code': 'forbidden', 'exit': 37, 'http_status': 403})

    def test_query_is_literal_data_and_status_in_dsh_checks_origin_again(self):
        marker = self.folder / 'injected'
        literal = f'--not-a-flag $(touch "{marker}")'
        code, report = self.run_kit('--reuse-login', '--query', literal)
        self.assertEqual((code, report['error']['code']), (1, 'empty_search'))
        self.assertFalse(marker.exists())
        self.assertEqual((self.folder / 'search.args').read_text().splitlines()[-1], literal)
        cli = executable(self.bin / 'switched-origin', f'''if [ "$1" = status ]; then
    if [ -e "$TRACE_DIR/saw-status" ]; then
        echo '{{"schema_version":1,"url":"https://other.invalid"}}'
        exit 0
    fi
    : > "$TRACE_DIR/saw-status"
fi
exec {shlex.quote(str(self.cli))} "$@"''')
        code, report = self.run_kit('--reuse-login', cli=cli, env={'DSH_TEST_MODE': 'mask'})
        self.assertEqual((code, report['error']['code'], report['dsh_exit']), (1, 'wrong_service_origin', 0))

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('unzip'), 'Linux substitutes for macOS ditto/Gatekeeper')
    def test_archives_install_and_reuse_with_release_bytes(self):
        launcher = (KIT / 'run.sh').read_text()
        if not all(binary.is_file() and sha(binary) in launcher for binary in DARWIN_RELEASES.values()):
            self.skipTest('matches only the pinned macOS release artifacts')
        executable(self.bin / 'ditto', '''printf '%s\\n' "$*" >> "$TRACE_DIR/ditto.calls"
if [ "$1" = --qtn ]; then cp -p "$2" "$3"; else
    [ "$1" = -x ] && [ "$2" = -k ] && [ "$3" = --qtn ] || exit 81
    unzip -q "$4" -d "$5"
fi''')
        for display, arch, name, translated in [('arm64', 'arm64', 'Apple-Silicon', '0'),
                                                 ('x86_64', 'amd64', 'Intel', '0'),
                                                 ('x86_64', 'arm64', 'Apple-Silicon', '1')]:
            with self.subTest(display=display, arch=arch):
                archive = self.share / f'CueBack-CLI-macOS-{name}.zip'
                binary = DARWIN_RELEASES[arch]
                if not archive.is_file():
                    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as z:
                        for member, data, mode in [('cueback', binary, 0o755), ('SKILL.md', ROOT / 'client/skill/SKILL.md', 0o644)]:
                            info = zipfile.ZipInfo(member, date_time=(2026, 12, 4, 0, 0, 0))
                            info.create_system = 3
                            info.external_attr = (stat.S_IFREG | mode) << 16
                            z.writestr(info, data.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
                code, report = self.run_kit(installed=True, env={'TEST_ARCH': display, 'TEST_TRANSLATED': translated})
                # The genuine Mach-O is installed and selected; Linux cannot execute it.
                self.assertEqual(report['error']['stage'], '--version')
                self.assertIn((code, report['error']['code']), {(2, 'cli_exit'), (126, 'ENOEXEC')})
                installed = self.home / 'Library/Application Support/CueBack DSH/cli' / f'{arch}-{sha(binary)}' / 'cueback'
                self.assertEqual(sha(installed), sha(binary))
        self.assertEqual(len((self.folder / 'ditto.calls').read_text().splitlines()), 4)
        # The extracted binary also has a pinned hash; mere executable mode never authorizes reuse.
        other = self.bin / 'untrusted-cli'
        executable(other, 'exit 0')
        code, report = self.run_kit('--cli-sha256', '0' * 64, cli=other)
        self.assertEqual((code, report['error']['stage']), (1, 'binary_sha256'))

    def test_revision_time_ready_and_download_receipt_fail_closed(self):
        cli = self.bin / 'changed-output'
        cli.write_text(f'''#!{sys.executable}
import json, os, subprocess, sys
result = subprocess.run([{str(self.cli)!r}, *sys.argv[1:]], stdout=subprocess.PIPE)
if result.returncode:
    sys.exit(result.returncode)
mode = os.environ.get('TEST_CHANGE')
command = sys.argv[1]
if (command, mode) in [('clip', 'revision'), ('clip', 'range'), ('prepare', 'ready'), ('preview', 'hash')]:
    data = json.loads(result.stdout)
    if mode == 'revision': data['clip']['revision'] += 'changed'
    elif mode == 'range': data['clip']['start_ms'] += 1
    elif mode == 'ready': data['state'] = 'preparing'
    else: data['sha256'] = '0' * 64
    print(json.dumps(data))
else:
    sys.stdout.buffer.write(result.stdout)
''', encoding='utf-8')
        cli.chmod(0o755)
        for mode, stage, error in [('revision', 'clip', 'clip_identity_or_revision_changed'),
                                   ('range', 'clip', 'clip_time_changed'), ('ready', 'prepare', 'preview_not_ready'),
                                   ('hash', 'preview', 'preview_receipt_mismatch')]:
            with self.subTest(mode=mode):
                code, report = self.run_kit('--reuse-login', '--query', QUERY, cli=cli, env={'TEST_CHANGE': mode})
                self.assertEqual((code, report['error']['stage'], report['error']['code']), (1, stage, error))

    def test_https_and_explicit_lan_pass_the_correct_login_flags(self):
        # A non-networking CLI records login arguments then stops before the token prompt.
        cli = executable(self.bin / 'inspect-login', '''case "$1" in
    --version) echo 'cueback 0.1.0' ;;
    login) printf '%s\\n' "$@" > "$TRACE_DIR/login.args"; exit 17 ;;
    *) exit 70 ;;
esac''')
        for url, expected, flags in [('HTTPS://MEDIA.example.org:000443/', 'https://media.example.org', []),
                                     ('https://[FD00:00::1]:004312/', 'https://[fd00:00::1]:4312', []),
                                     ('http://[::ffff:127.0.0.1]:8312', 'http://[::ffff:127.0.0.1]:8312', []),
                                     ('http://192.168.20.15:8800', 'http://192.168.20.15:8800', ['--allow-insecure-lan'])]:
            with self.subTest(url=url):
                code, report = self.run_kit('--server', url, *flags, cli=cli)
                self.assertEqual((code, report['error']['stage']), (17, 'login'))
                self.assertEqual((self.folder / 'login.args').read_text().splitlines(), ['login', '--url', expected, *flags])

    def test_wrong_archive_digest_rejected_before_extraction(self):
        archive = self.share / 'CueBack-CLI-macOS-Intel.zip'
        archive.write_bytes(b'bad archive')
        executable(self.bin / 'ditto', '[ "$1" = --qtn ] && cp "$2" "$3"')
        code, report = self.run_kit(installed=True)
        self.assertEqual((code, report['error']['stage']), (1, 'archive_sha256'))
        self.assertFalse((self.folder / 'dsh.stdin').exists())


if __name__ == '__main__':
    unittest.main()
