"""Exercise an installed Linux team client in an isolated AT-SPI desktop session."""
import argparse
import os
from pathlib import Path
import subprocess
import time

import gi

gi.require_version('Atspi', '2.0')
from gi.repository import Atspi, GLib


def app_nodes():
    desktop = Atspi.get_desktop(0)
    pending = [desktop.get_child_at_index(i) for i in range(desktop.get_child_count())]
    pending = [node for node in pending if node and node.get_name() == 'cueback-team']
    while pending:
        node = pending.pop()
        yield node
        pending.extend(child for i in range(node.get_child_count())
                       if (child := node.get_child_at_index(i)) is not None)


def wait_for(description, predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for node in app_nodes():
                if predicate(node):
                    return node
        except GLib.Error:
            # A navigation can replace the WebKit accessibility tree mid-traversal.
            pass
        time.sleep(.15)
    raise RuntimeError(f'Timed out waiting for {description}')


def control(name, roles):
    return wait_for(name, lambda n: n.get_role_name() in roles and n.get_name() == name)


def press(button):
    actions = button.get_action_iface()
    assert actions and actions.do_action(0), f'Cannot activate {button.get_name()}'


def fill(node, value):
    # Use real keystrokes. WebKitGTK exposes some form controls without EditableText.
    box = node.get_component_iface().get_extents(Atspi.CoordType.SCREEN)
    subprocess.run(['xdotool', 'mousemove', str(box.x + box.width // 2),
                    str(box.y + box.height // 2), 'click', '1', 'key', 'ctrl+a'], check=True)
    subprocess.run(['xdotool', 'type', '--clearmodifiers', '--file', '-'], input=value, text=True, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--server', required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--query', required=True)
    parser.add_argument('--expect-title', required=True)
    args = parser.parse_args()
    with subprocess.Popen([args.binary], env={**os.environ, 'GTK_A11Y': '1'}) as app:
        try:
            fill(control('团队服务地址', {'entry'}), args.server)
            press(control('连接团队库', {'button', 'push button'}))
            field = wait_for('team login', lambda n: n.get_role_name() == 'password text')
            fill(field, args.token_file.read_text().strip())
            press(control('登录', {'button', 'push button'}))
            query = control('片段检索', {'entry', 'text'})
            fill(query, args.query)
            press(control('查找片段', {'button', 'push button'}))
            candidate = wait_for('semantic result', lambda n: n.get_role_name() in {'button', 'push button'}
                                 and args.expect_title in n.get_name() and '余弦' in n.get_name(), timeout=60)
            print('Semantic candidate:', candidate.get_name(), flush=True)
            press(candidate)
            def stopped(node):
                if node.get_role_name() not in {'paragraph', 'status bar', 'text', 'static', 'section'}:
                    return False
                interface = node.get_text_iface()
                return bool(interface and '已停在出点' in Atspi.Text.get_text(interface, 0, -1))
            state = wait_for('player holding out-point', stopped, timeout=75)
            print('Native player:', Atspi.Text.get_text(state.get_text_iface(), 0, -1), flush=True)
        finally:
            app.terminate()
            try:
                app.wait(timeout=8)
            except subprocess.TimeoutExpired:
                app.kill()


if __name__ == '__main__':
    main()
