"""Lifecycle adapter for the native CueBack team package on fnOS."""

import fcntl
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

APP = Path(__file__).resolve().parent
# -I excludes the current directory, PYTHONPATH and user-installed modules.
sys.path.insert(0, str(APP))
from cueback.__main__ import main as cueback_main
from fnos_config import finish_pending, initialize, json_write, pending_stage, settings_args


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
                return fd, ready is True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
        os.close(fd)
        return None, False

    def status(self):
        fd, ready = self.instance()
        if fd is None:
            return 3
        try:
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            return 0 if ready and not poll.poll(0) else 3
        finally:
            os.close(fd)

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
            with self.log.open('rb') as log:
                while time.monotonic() < deadline and child.poll() is None:
                    line = log.readline()
                    if line.startswith(b'{"url":') and line.endswith(b'\n'):
                        json_write(self.record, [child.pid, birth, True])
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


def terminate(_signal, _frame):
    raise KeyboardInterrupt


def main():
    package_user()
    command = sys.argv[1]
    if command == 'run':
        del sys.argv[1]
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
        elif command != 'start' or service.status() != 0:
            etc = app_path('TRIM_PKGETC')
            if command == 'init':
                initialize(etc, var)
            elif command == 'entrypoint':
                pending = pending_stage(etc)
                _, entry = settings_args(etc, var, stage=pending, check_files=False)
                label = '待核验，服务启动后的入口' if pending is not None else '服务启动后的入口'
                print(f'{label}为 {entry}')
            else:
                entry = finish_pending(etc, var)
                if command == 'check' and entry is not None:
                    return 0
                args, entry = settings_args(etc, var, probe=command == 'start')
                if command == 'start':
                    service.start(args)
                print(f'服务启动后的入口为 {entry}')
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
