from __future__ import annotations

import argparse
from contextlib import ExitStack
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import ssl
import sys
from threading import current_thread, main_thread
from urllib.parse import urlsplit

from . import __version__
from .access import digest


def default_dir() -> Path:
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/CueBack'
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'CueBack'
    return Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'cueback'


def serve(args):
    from .media import executable
    from .server import Application, Server
    host = '127.0.0.1' if args.host == 'localhost' else args.host
    if not args.team_config and not ipaddress.ip_address(host).is_loopback:
        raise ValueError('个人助手只监听回环地址。对团队开放请配置 --team-config。')
    if bool(args.cert) != bool(args.key):
        raise ValueError('TLS 证书与私钥须同时指定。')
    url = urlsplit(args.public_url) if args.public_url else None
    if url and (url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('--public-url 应为对外访问的协议、主机和端口。')
    if args.team_config and not ipaddress.ip_address(host).is_loopback and not args.cert and not args.allow_insecure_lan:
        raise ValueError('对外监听需提供 TLS 证书，或将 HTTPS 反向代理转发至回环地址。可信局域网测试可显式指定 --allow-insecure-lan。')
    if args.team_config and args.public_url and url.scheme != 'https' and not args.allow_insecure_lan:
        raise ValueError('团队服务外部地址需要 HTTPS。可信局域网测试可显式指定 --allow-insecure-lan。')
    if args.cert and url and url.scheme != 'https':
        raise ValueError('启用 TLS 时请使用 HTTPS 入口。')
    if args.cert and not url:
        raise ValueError('启用 TLS 时请传入 --public-url https://主机:端口。')
    if not args.team_config and url:
        raise ValueError('个人助手通过本机随机地址启动，不接受外部入口。')
    env_mode = os.environ.get('CUEBACK_SEPARATE_QUERY_MODEL', '0')
    if env_mode not in ('0', '1'):
        raise ValueError('CUEBACK_SEPARATE_QUERY_MODEL 仅接受 0 或 1。')
    separate_query_model = args.separate_query_model or env_mode == '1'
    model_path = args.model or os.environ.get('CUEBACK_MODEL')
    if separate_query_model and not model_path:
        raise ValueError('独立查询模式需要通过 --model 或 CUEBACK_MODEL 指定本机权重。')
    # A packaged helper can keep media tools next to its executable or inside the bundle.
    bundled = [Path(sys.executable).parent, Path(getattr(sys, '_MEIPASS', sys.executable))]
    os.environ['PATH'] = os.pathsep.join([*(str(p) for p in bundled if p.is_dir()), os.environ.get('PATH', '')])
    for tool in ('ffmpeg', 'ffprobe'):
        executable(tool)
    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    with ExitStack() as stack:
        if current_thread() is main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous = signal.signal(sig, request_stop)
                stack.callback(signal.signal, sig, previous)
        app = Application(args.data_dir.expanduser().resolve(), args.team_config,
                          model_path=model_path or None, separate_query_model=separate_query_model,
                          vector_index=args.vector_index == 'usearch',
                          scan_interval=args.scan_interval if args.scan_interval is not None else (900 if args.team_config else 0))
        stack.callback(app.close)
        if stopping:
            return
        server = Server((host, args.port), app, args.public_url, stop_requested=lambda: stopping)
        stack.callback(server.server_close)
        if args.cert:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(args.cert, args.key)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
        start_url = server.public_url + ('/launch?ticket=' + app.access.ticket if app.access.ticket else '/')
        print(json.dumps({'url':start_url}, ensure_ascii=False), flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(start_url)
        server.serve_forever(poll_interval=0.3)


def main():
    cli = argparse.ArgumentParser(prog='cueback', description='CueBack 闪回 · 本地与团队影视库')
    cli.add_argument('--version', action='version', version=__version__)
    sub = cli.add_subparsers(dest='command', required=True)
    cmd = sub.add_parser('serve', help='启动个人或团队影视库服务')
    cmd.add_argument('--data-dir', type=Path, default=default_dir())
    cmd.add_argument('--host', default='127.0.0.1')
    cmd.add_argument('--port', default=0, type=int)
    cmd.add_argument('--model', help='本机 EmbeddingGemma 2 模型路径')
    cmd.add_argument('--separate-query-model', action='store_true',
                     help='额外加载同权重的独立查询模型，允许建库和查询并行。默认共享一个模型。')
    cmd.add_argument('--vector-index', choices=('exact', 'usearch'), default='exact',
                     help='语义候选检索方式，默认精确搜索。USearch 可选，失败时回退。')
    cmd.add_argument('--scan-interval', type=int, metavar='SECONDS',
                     help='自动检查已登记片库的间隔，团队默认 900 秒，个人默认关闭。0 为关闭。')
    cmd.add_argument('--team-config', type=Path)
    cmd.add_argument('--public-url', help='对外访问的 HTTPS 或局域网 HTTP 地址')
    cmd.add_argument('--cert', type=Path)
    cmd.add_argument('--key', type=Path)
    cmd.add_argument('--allow-insecure-lan', action='store_true')
    cmd.add_argument('--open', action='store_true', help='在默认浏览器打开工作台')
    sub.add_parser('team-token', help='生成用户连接令牌和用于团队配置的摘要')
    args = cli.parse_args()
    if args.command == 'team-token':
        token=secrets.token_urlsafe(32)
        print(json.dumps({'token':token,'token_sha256':digest(token)},indent=2))
        return 0
    try:
        serve(args)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        print(str(exc),file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
