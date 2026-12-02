"""Compare personal and team-only Linux clients viewing one team workbench.

Run as python -m scripts.team_memory_bench inside an isolated Debian image
with Xvfb, openbox, xdotool and the two unpacked packages. Reports PSS for
both launcher and team workbench processes, excluding the service.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import signal
from statistics import median
import subprocess
import tempfile
import time
from collections import defaultdict
from threading import Event, Thread

from cueback.server import Application, Handler, Server


class BenchHandler(Handler):
    def reply(self, status, body=None, headers=None):
        super().reply(status, body, headers)
        if self.command == 'GET' and self.path == '/api/libraries' and status == 200:
            self.server.workbench_loaded.set()


def pss_tree(pid):
    processes = defaultdict(list)
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        processes[int(fields[1])].append(int(entry.name))
    pending, seen, total = [pid], set(), 0
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(processes[current])
        try:
            for line in Path(f'/proc/{current}/smaps_rollup').read_text().splitlines():
                if line.startswith('Pss:'):
                    total += int(line.split()[1])
                    break
        except (FileNotFoundError, ProcessLookupError):
            continue
    return total, len(seen)


def wait_for_window(title, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', title],
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if found.returncode == 0 and found.stdout.strip():
            return found.stdout.splitlines()[0]
        time.sleep(.2)
    raise RuntimeError(f'未找到窗口 {title}')


def terminate(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def compare(binary, title, tabs, server, data_root, token):
    env = os.environ.copy()
    env.update(XDG_DATA_HOME=str(data_root / 'data'), XDG_CACHE_HOME=str(data_root / 'cache'))
    data_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            launcher = wait_for_window(title)
            time.sleep(1.5)
            subprocess.run(['xdotool', 'windowactivate', '--sync', launcher,
                            'key', '--clearmodifiers', *(['Tab'] * tabs)], check=True)
            subprocess.run(['xdotool', 'type', '--clearmodifiers', '--delay', '1', server.public_url], check=True)
            subprocess.run(['xdotool', 'key', '--clearmodifiers', 'Return'], check=True)
            team = wait_for_window('CueBack · http://')
            subprocess.run(['xdotool', 'windowactivate', '--sync', team], check=True)
            time.sleep(2)
            server.workbench_loaded.clear()
            subprocess.run(['xdotool', 'type', '--clearmodifiers', '--delay', '1', token], check=True)
            subprocess.run(['xdotool', 'key', '--clearmodifiers', 'Return'], check=True)
            if not server.workbench_loaded.wait(10):
                raise RuntimeError(f'{binary.name} 未完成登录与片库加载')
            time.sleep(2)
            samples = []
            for _ in range(5):
                samples.append(pss_tree(process.pid))
                time.sleep(.5)
            if process.poll() is not None:
                raise RuntimeError(f'{binary.name} 提前退出')
            return {'pss_kib_max': max(sample[0] for sample in samples),
                    'processes_max': max(sample[1] for sample in samples)}
        except Exception:
            log.seek(0)
            print(log.read()[-2000:].decode(errors='replace'))
            raise
        finally:
            terminate(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--personal', type=Path, required=True)
    parser.add_argument('--team', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error('--rounds 必须为正整数。')
    if not os.environ.get('DISPLAY'):
        parser.error('需要 Xvfb 和窗口管理器。')
    with tempfile.TemporaryDirectory(prefix='cueback-team-memory-') as tmp:
        root = Path(tmp)
        media = root/'media'
        media.mkdir()
        token = secrets.token_urlsafe(24)
        from cueback.access import digest
        config = root/'team.json'
        config.write_text(json.dumps({'roots':[str(media)], 'users':[{'name':'test', 'token_sha256':digest(token),
                          'libraries':['*'], 'manage':False}]}), encoding='utf-8')
        app = Application(root/'service', config)
        server = Server(('127.0.0.1', 0), app)
        server.RequestHandlerClass = BenchHandler
        server.workbench_loaded = Event()
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            launches = [('personal', args.personal, '^CueBack 闪回$', 3),
                        ('team', args.team, '^CueBack 团队版$', 1)]
            samples = defaultdict(list)
            for number in range(args.rounds):
                order = launches if number % 2 == 0 else reversed(launches)
                for name, binary, title, tabs in order:
                    result = compare(binary, title, tabs, server, root / f'{name}-{number}', token)
                    samples[name].append(result)
            report = {name: {'rounds': series,
                             'median_max_pss_kib': median(row['pss_kib_max'] for row in series)}
                      for name, series in samples.items()}
            report['scope'] = '登录空团队片库时的客户端进程树 PSS。排除服务、X server 和宿主。'
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join()
            app.close()


if __name__ == '__main__':
    main()
