"""Lifecycle adapter for the native CueBack team package on fnOS."""

from contextlib import chdir
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import time

APP = Path(__file__).resolve().parent
# -I excludes the current directory, PYTHONPATH and user-installed modules.
sys.path.insert(0, str(APP))
from cueback.__main__ import main as cueback_main
from fnos_config import GrantRequired, add_media_root, finish_pending, initialize, json_write, pending_stage, settings_args

WAITING = '等待目录授权，团队服务尚未启动。请在应用设置授权后提交「检查配置」或重新启动。'
WAIT_SOCKET = 'waiting.sock'


def wait_for_grant(state):
    # The package centre can query this process before any team endpoint or data is opened.
    os.chdir(state)  # Use a relative UNIX socket name even on long volume paths.
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(WAIT_SOCKET)
        listener.listen()
        print(WAITING, flush=True)
        while True:
            client, _ = listener.accept()
            with client:
                try:
                    client.sendall(WAITING.encode())
                except (BrokenPipeError, ConnectionResetError):
                    pass


def package_user():
    uid = os.geteuid()
    expected = os.environ.get('TRIM_UID')
    if uid == 0 or (expected and uid != int(expected)):
        raise RuntimeError('请以飞牛应用的专用用户运行 CueBack。')


def app_path(name):
    value = Path(os.environ.get(name, ''))
    if not value.is_absolute():
        raise RuntimeError(f'缺少飞牛应用目录 {name}。')
    return value.resolve()


def process_birth(pid):
    # Field 2 can contain spaces or parentheses. Field 22 is the start tick.
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return fields[19]


class Service:
    def __init__(self, state):
        self.state = state
        self.record = state / 'service.json'
        self.log = state / 'service.log'
        self.prefix = [sys.executable, '-IB', str(APP / 'fnos.py'), 'run']

    def instance(self):
        try:
            pid, birth, ready = json.loads(self.record.read_text())
            if type(pid) is not int or pid < 2:
                return None, False
            fd = os.pidfd_open(pid)
        except (FileNotFoundError, ProcessLookupError, ValueError, TypeError, OverflowError):
            return None, False
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
            if process_birth(pid) == birth and command[:len(self.prefix)] == list(map(os.fsencode, self.prefix)):
                if ready == 'waiting' and command[len(self.prefix)] == b'wait-grant':
                    return fd, 'waiting'
                return fd, 'serving' if ready is True and command[len(self.prefix)] == b'serve' else None
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
        os.close(fd)
        return None, False

    def mode(self):
        fd, mode = self.instance()
        if fd is None:
            return None
        try:
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            if poll.poll(0):
                return None
            if mode == 'waiting':
                with chdir(self.state), socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(2)
                    client.connect(WAIT_SOCKET)
                    with client.makefile('rb') as reply:
                        expected = WAITING.encode()
                        if reply.read(len(expected) + 1) != expected:
                            return None
            return mode
        except OSError:
            return None
        finally:
            os.close(fd)

    def status(self):
        mode = self.mode()
        if mode == 'waiting':
            print(WAITING)
        return 0 if mode else 3

    def stop(self):
        fd, _ = self.instance()
        if fd is not None:
            try:
                poll = select.poll()
                poll.register(fd, select.POLLIN)
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                if not poll.poll(12_000):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    if not poll.poll(2_000):
                        raise RuntimeError('CueBack 进程未退出。')
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
        self.record.unlink(missing_ok=True)
        (self.state / WAIT_SOCKET).unlink(missing_ok=True)

    def start(self, args):
        self.stop()  # Clean up a stale or interrupted startup.
        if self.log.exists():
            self.log.replace(self.state / 'service.previous.log')
        env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': str(self.state), 'TMPDIR': str(self.state)}
        with self.log.open('wb') as log:
            child = subprocess.Popen(self.prefix + args, cwd=APP, env=env, start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            birth = process_birth(child.pid)
            json_write(self.record, [child.pid, birth, False])
            deadline = time.monotonic() + 55
            waiting = args[0] == 'wait-grant'
            with self.log.open('rb') as log:
                while time.monotonic() < deadline and child.poll() is None:
                    line = log.readline()
                    ready = (line == (WAITING + '\n').encode() if waiting
                             else line.startswith(b'{"url":') and line.endswith(b'\n'))
                    if ready:
                        json_write(self.record, [child.pid, birth, 'waiting' if waiting else True])
                        return
                    if not line:
                        time.sleep(0.1)
            raise RuntimeError(f'CueBack 未能启动。请检查 {self.log}。')
        except BaseException:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            self.record.unlink(missing_ok=True)
            raise


def check_or_start(command, service, etc, var):
    mode = service.mode()
    root = os.environ.get('wizard_add_media_root', '') if command == 'check' else ''
    try:
        entry = finish_pending(etc, var, extra_root=root)
    except GrantRequired as error:
        stage = pending_stage(etc)
        if command != 'start' or stage is None or not (stage / 'deferred').is_file():
            raise
        if mode != 'waiting':
            service.start(['wait-grant', str(service.state)])
        print(f'{error} {WAITING}')
        return

    start = mode == 'waiting' or (command == 'start' and mode != 'serving')
    if entry is not None and not start and not root:
        return
    try:
        args, entry = settings_args(etc, var, probe=start)
    except GrantRequired:
        if mode == 'serving':
            service.stop()
        raise
    if root:
        add_media_root(etc, var, root)
    if start:
        service.start(args)
    print(f'服务启动后的入口为 {entry}')


def terminate(_signal, _frame):
    raise KeyboardInterrupt


def main():
    package_user()
    command = sys.argv[1]
    if command == 'run':
        del sys.argv[1]
        if sys.argv[1] == 'wait-grant':
            return wait_for_grant(sys.argv[2])
        signal.signal(signal.SIGTERM, terminate)
        return cueback_main()
    if command == 'team-token':
        return cueback_main()
    if command == 'model-check':
        from cueback.embedding import make_encoder
        make_encoder(sys.argv[2]).close()
        return 0
    if command not in ('init', 'check', 'start', 'stop', 'status', 'entrypoint'):
        raise ValueError('用法：main start|stop|status|check|entrypoint|team-token')
    var = app_path('TRIM_PKGVAR')
    state = var / 'control'
    service = Service(state)
    if command == 'status':
        return service.status()
    if command == 'stop' and not state.exists():
        return 0
    state.mkdir(mode=0o700, exist_ok=True)
    with (state / 'lifecycle.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if command == 'stop':
            service.stop()
        else:
            etc = app_path('TRIM_PKGETC')
            if command == 'init':
                initialize(etc, var)
            elif command == 'entrypoint':
                pending = pending_stage(etc)
                _, entry = settings_args(etc, var, stage=pending, check_files=False)
                label = '待核验，服务启动后的入口' if pending is not None else '服务启动后的入口'
                print(f'{label}为 {entry}')
            else:
                check_or_start(command, service, etc, var)
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, IndexError) as error:
        message = f'{error}\n'
        sys.stderr.write(message)
        if target := os.environ.get('TRIM_TEMP_LOGFILE'):
            try:
                Path(target).write_text(message, encoding='utf-8')
            except OSError:
                pass
        raise SystemExit(1) from None
