"""在本机 Docker 引擎上创建全新的离线 CueBack 团队实例。仅使用 Python 标准库。"""
from __future__ import annotations

import argparse
import csv
from contextlib import ExitStack
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import stat
import subprocess
import sys
from string import Template
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


HERE = Path(__file__).resolve().parent


def value(text):
    if not text or not text.isprintable():
        raise ValueError('请填写非空且没有控制字符的值。')
    return text


def numeric(text, maximum):
    if not re.fullmatch(r'[0-9]+', text) or not 1 <= int(text) <= maximum:
        raise ValueError(f'请填写 1 到 {maximum} 的整数。')
    return int(text)


def literal_ip(text):
    if '%' in text:
        raise ValueError('请选择可绑定的无区域标识 IP 地址。')
    return str(ipaddress.ip_address(text))


def public_origin(text, bind):
    problem = '请填写浏览器可访问的 http(s)://主机[:端口]，仅使用站点根路径。'
    if not text.isprintable() or re.search(r'[\s\\@?#%]', text):
        raise ValueError(problem)
    parts = urlsplit(text)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.path not in ('', '/'):
        raise ValueError(problem)
    if '[' in parts.netloc and not re.fullmatch(r'\[[^\[\]]+\](?::[0-9]+)?', parts.netloc):
        raise ValueError(problem)
    host = parts.hostname.encode('idna').decode('ascii').lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.rstrip('.').split('.')
        if (len(host) > 253 or re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]*)', labels[-1]) or
                not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
            raise ValueError(problem) from None
        loopback = host.rstrip('.') == 'localhost' or host.rstrip('.').endswith('.localhost')
    else:
        if ip.is_unspecified or ip.is_multicast:
            raise ValueError('公开网址须填写可到达的主机 IP 或 DNS 名称。')
        loopback = ip.is_loopback
        host = f'[{ip}]' if ip.version == 6 else str(ip)
    if loopback and not ipaddress.ip_address(bind).is_loopback:
        raise ValueError('同事的浏览器需要服务器的 IP 或 DNS 名称，回环网址只用于回环绑定的本机验证。')
    port = parts.port
    if port == 0 or parts.netloc.endswith(':'):
        raise ValueError(problem)
    if port and port != {'http': 80, 'https': 443}[parts.scheme]:
        host += f':{port}'
    return f'{parts.scheme}://{host}'


def host_path(text, kind):
    path = Path(value(text)).expanduser()
    if kind in ('media', 'model'):
        path = path.resolve(strict=True)
        if kind == 'media' and not path.is_dir():
            raise ValueError('媒体根路径须为 Docker 主机上已挂载的目录。')
        if kind == 'model' and not (path.is_file() and path.suffix.lower() == '.litertlm'):
            raise ValueError('权重须为现有 .litertlm 普通文件。')
    else:
        if path.is_symlink():
            raise ValueError('请直接指定部署或数据目录的实际路径。')
        path = path.resolve()
        if not path.parent.is_dir():
            raise ValueError(f'请先创建上级目录 {path.parent}')
        if kind == 'output' and path.exists():
            raise ValueError(f'部署目录已存在，请选择新路径。{path}')
        if kind == 'data' and path.exists() and not path.is_dir():
            raise ValueError('持久数据路径须为新的目录或专用空目录。')
    return path


def image_tag(text):
    if not value(text) or text.startswith('-') or any(c.isspace() for c in text) or ':' not in text.split('/')[-1]:
        raise ValueError('请填写本地镜像完整 tag，例如 cueback-team-server:1.0.0。')
    return text


def media_probe(text):
    if text:
        p = Path(value(text))
        if p.is_absolute() or '..' in p.parts or not p.parts:
            raise ValueError('媒体探针须为媒体目录内的相对文件路径。')
    return text


def collect(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--non-interactive', action='store_true', help='从参数和默认值取值，缺项时报错')
    fields = {'output-dir': '新部署目录', 'image': '已导入的本地镜像 tag', 'bind-ip': 'Docker 主机绑定 IP',
              'port': '主机发布端口', 'public-url': '同事访问的 HTTP/HTTPS 来源', 'media-dir': '已挂载的媒体根目录',
              'media-probe': '可选，媒体根目录内的已知非空文件（相对路径）', 'model-file': '外置 .litertlm 权重',
              'data-dir': '独立的持久数据目录', 'uid': '容器非 root UID', 'gid': '容器非 root GID',
              'admin-name': '首位管理员名称', 'member-name': '首位普通成员名称'}
    for flag, label in fields.items():
        parser.add_argument('--' + flag, help=label)
    args = parser.parse_args(argv)

    def ask(flag, validate=value, default=None):
        argument = getattr(args, flag.replace('-', '_'))
        while True:
            if argument is not None:
                raw = argument
            elif args.non_interactive:
                if default is None:
                    raise ValueError(f'无交互模式需要 --{flag}（{fields[flag]}）。')
                raw = default
            else:
                hint = f' [{default}]' if default else ''
                raw = input(f'{fields[flag]}{hint}：').strip() or default or ''
            try:
                return validate(str(raw))
            except (ValueError, OSError) as exc:
                if argument is not None or args.non_interactive:
                    raise ValueError(f'--{flag}：{exc}') from None
                print(exc, file=sys.stderr)

    args.output = ask('output-dir', lambda s: host_path(s, 'output'), 'cueback-instance')
    tag_file = HERE / 'image-tag.txt'
    args.image = ask('image', image_tag, tag_file.read_text(encoding='utf-8').strip() if tag_file.exists() else None)
    args.bind_ip = ask('bind-ip', literal_ip)
    args.port = ask('port', lambda s: numeric(s, 65535), 8312)
    ip = ipaddress.ip_address(args.bind_ip)
    default_origin = None if ip.is_unspecified else f'http://{"[" + str(ip) + "]" if ip.version == 6 else ip}:{args.port}'
    args.public_url = ask('public-url', lambda s: public_origin(s, args.bind_ip), default_origin)
    args.media = ask('media-dir', lambda s: host_path(s, 'media'))
    args.probe = ask('media-probe', media_probe, '')
    args.model = ask('model-file', lambda s: host_path(s, 'model'))
    args.data = ask('data-dir', lambda s: host_path(s, 'data'), args.output.with_name(args.output.name + '-data'))
    args.uid = ask('uid', lambda s: numeric(s, 4294967294), os.geteuid() or 10001)
    args.gid = ask('gid', lambda s: numeric(s, 4294967294), os.getegid() or 10001)
    args.admin_name = ask('admin-name', default='admin')

    def member(s):
        if s == args.admin_name:
            raise ValueError('普通成员和管理员须使用不同名称。')
        return value(s)

    args.member_name = ask('member-name', member, 'member' if args.admin_name != 'member' else 'reader')
    for first, second in ((args.output, args.data), (args.output, args.media), (args.data, args.media),
                          (args.output, args.model), (args.data, args.model)):
        if first == second or first in second.parents or second in first.parents:
            raise ValueError(f'部署、数据和媒体目录须彼此独立，权重请放在部署与数据目录外。{first} / {second}')
    return args


def docker(*args, stdin=None):
    proc = subprocess.run(['docker', *args], input=stdin or '', text=True, capture_output=True)
    if proc.returncode:
        detail = (proc.stderr.strip() or proc.stdout.strip() or f'退出码 {proc.returncode}').splitlines()
        raise ValueError('Docker 操作失败。' + '\n'.join(detail[-8:]))
    return proc.stdout.strip()


def check_host(args):
    if any(os.environ.get(k) for k in ('COMPOSE_FILE', 'COMPOSE_PROJECT_NAME', 'COMPOSE_PROFILES')):
        raise ValueError('请在新的终端取消 COMPOSE_FILE、COMPOSE_PROJECT_NAME 和 COMPOSE_PROFILES，以使用新实例自己的配置。')
    endpoint = os.environ.get('DOCKER_HOST')
    if not endpoint or os.environ.get('DOCKER_CONTEXT'):
        endpoint = docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
    if not endpoint.startswith('unix://') and urlsplit(endpoint).hostname not in ('127.0.0.1', '::1', 'localhost'):
        raise ValueError('请在保存这些目录的 Docker 主机上运行助手，并选择本机 Docker 引擎。')
    docker('image', 'inspect', '--format', '{{.Id}}', '--', args.image)
    docker('compose', 'version')
    ip = ipaddress.ip_address(args.bind_ip)
    try:
        with socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6) as sock:
            sock.bind((str(ip), args.port))
    except OSError as exc:
        raise ValueError(f'无法绑定 {args.bind_ip} 端口 {args.port}，请选择本机地址和空闲端口。{exc}') from None
    # Also catch Docker NAT publications without a listening host process, and empty
    # data directories that have already been assigned to another container.
    ids = docker('container', 'ls', '-aq').splitlines()
    if ids:
        fmt = '{{.Name}}\t{{json .Mounts}}\t{{json .HostConfig.PortBindings}}'
        for row in docker('inspect', '--format', fmt, *ids).splitlines():
            name, mounts, bindings = row.split('\t')
            for m in json.loads(mounts) or []:
                if m['Type'] == 'bind' and m['RW']:
                    source = Path(m['Source'])
                    if source == args.data or (m['Destination'] == '/var/lib/cueback' and
                                                (source in args.data.parents or args.data in source.parents)):
                        raise ValueError(f'数据目录已分配给容器 {name}，请选择独立目录。')
            for private, entries in (json.loads(bindings) or {}).items():
                if private.endswith('/tcp'):
                    for entry in entries or []:
                        host = entry['HostIp']
                        if entry['HostPort'] == str(args.port) and (not host or host == str(ip) or
                                (ip.version == ipaddress.ip_address(host).version and
                                 (ip.is_unspecified or ipaddress.ip_address(host).is_unspecified))):
                            raise ValueError(f'主机端口 {args.port} 已分配给容器 {name}。')


def write_file(path, text, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        os.fchmod(fd, mode)
        if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            raise ValueError('部署文件系统必须支持 Unix 文件权限。')
        stream.write(text)


def mount(path, target):
    # Docker's --mount uses CSV quoting, including for paths containing commas.
    stream = io.StringIO()
    csv.writer(stream).writerow(['type=bind', f'source={path}', f'target={target}'])
    return stream.getvalue().rstrip('\r\n')


def publish_directory(staged, target):
    # mkdir is the exclusive reservation. Only replace the empty directory we just made.
    target.mkdir(mode=0o700)
    reserved = target.stat()
    try:
        if not os.path.samestat(reserved, target.lstat()):
            raise ValueError(f'目标目录已改变。{target}')
        staged.replace(target)
    except BaseException:
        if os.path.samestat(reserved, target.lstat()):
            target.rmdir()
        raise


def remove_empty_if_present(path):
    try:
        path.rmdir()
    except FileNotFoundError:
        pass


def setup(args):
    check_host(args)
    template = Template((HERE / 'compose.lan.yaml.in').read_text(encoding='utf-8'))
    probe_script = (HERE / 'lan_preflight.py').read_text(encoding='utf-8')
    project = 'cueback-' + secrets.token_hex(8)
    identity = f'{args.uid}:{args.gid}'
    with ExitStack() as stack:
        # Staging parents are private even when the daemon runs with mapped IDs.
        staging = Path(stack.enter_context(TemporaryDirectory(prefix='.cueback-setup-', dir=args.output.parent)))
        work = staging / 'instance'
        work.mkdir(mode=0o700)
        auth = work / 'auth'
        auth.mkdir()
        auth.chmod(0o733)
        write_file(auth / 'lan_preflight.py', probe_script, 0o644)
        logins = work / 'credentials'
        logins.mkdir(mode=0o700)
        if any(stat.S_IMODE(directory.stat().st_mode) != 0o700 for directory in (staging, work, logins)):
            raise ValueError('请选择支持 0700 私有目录的部署文件系统。')
        users = []
        for role, name in (('admin', args.admin_name), ('member', args.member_name)):
            token = secrets.token_urlsafe(32)
            login = {'url': args.public_url + '/', 'name': name, 'token': token}
            write_file(logins / (role + '.json'), json.dumps(login, indent=2, ensure_ascii=False) + '\n')
            user = {'name': name, 'token_sha256': hashlib.sha256(token.encode()).hexdigest(),
                    'libraries': ['*'] if role == 'admin' else [], 'manage': role == 'admin'}
            if role == 'member':
                user['workspace_grants'] = True
            users.append(user)

        values = dict(project=project, image=args.image, identity=identity, media=str(args.media),
                      model=str(args.model), data=str(args.data), port=str(args.port), bind_ip=args.bind_ip,
                      public_url=args.public_url, media_probe=args.probe)
        # JSON double-quoted strings are YAML scalars. Escape Compose's own interpolation too.
        rendered = template.substitute({k: json.dumps(v, ensure_ascii=False).replace('$', '$$') for k, v in values.items()})
        compose_file = work / 'compose.yaml'
        write_file(compose_file, rendered)
        compose = ('compose', '--env-file', os.devnull, '-p', project, '-f', str(compose_file))
        docker(*compose, 'config', '--quiet')
        seed_mounts = ['--mount', mount(auth, '/etc/cueback')]
        transfer = None
        if not args.data.exists():
            scratch = Path(stack.enter_context(TemporaryDirectory(prefix='.cueback-data-', dir=args.data.parent)))
            transfer = scratch / 'transfer'
            transfer.mkdir()
            transfer.chmod(0o733)
            seed_mounts += ['--mount', mount(transfer, '/run/cueback-seed')]
            stack.callback(remove_empty_if_present, transfer / 'storage')

        # Only hashes enter the container. The image user creates its own readable config
        # and private data directory using the daemon's actual host UID/GID mappings.
        docker('run', '--rm', '-i', '--pull=never', '--network=none', '--read-only', '--cap-drop=ALL',
               '--security-opt=no-new-privileges', '--user', identity, *seed_mounts, '--entrypoint', 'python',
               args.image, '-B', '/etc/cueback/lan_preflight.py', 'seed',
               stdin=json.dumps({'roots': ['/media'], 'users': users}))
        mapped = (auth / 'team.json').stat()
        for directory in (auth, transfer):
            if directory is None:
                continue
            if mapped.st_uid == os.geteuid():
                directory.chmod(0o700)
            elif os.geteuid() == 0 or mapped.st_gid in {*os.getgroups(), os.getegid()}:
                os.chown(directory, -1, mapped.st_gid)
                directory.chmod(0o750)
            else:
                directory.chmod(0o711)  # Traverse only; hash file is 0640, storage is 0700.
        new_data = None
        if transfer is not None:
            publish_directory(transfer, args.data)
            new_data = args.data.stat()
        probe = (*compose, 'run', '--rm', '--no-deps', '-T', '--pull', 'never', 'preflight')
        try:
            result = docker(*probe, 'claim-new' if new_data is not None else 'claim-empty')
            publish_directory(work, args.output)
        except BaseException:
            try:
                docker(*probe, 'release', *(['--remove-storage'] if new_data is None else []))
                if new_data is not None and os.path.samestat(new_data, args.data.lstat()):
                    remove_empty_if_present(args.data / 'storage')
                    args.data.rmdir()  # Never remove a populated directory.
            except (ValueError, OSError) as exc:
                print(f'无法清理在 {args.data} 的暂存数据。{exc}', file=sys.stderr)
            raise
    print(result)
    print(f'实例 {project}\n启动：cd {shlex.quote(str(args.output))} && docker compose up -d --wait')
    print(f'团队浏览器网址：{args.public_url}/')
    print(f'管理员和普通成员的独立登录文件分别为 {args.output}/credentials/admin.json 和 {args.output}/credentials/member.json')


def main():
    previous = os.umask(0o077)
    try:
        setup(collect())
    except (ValueError, OSError, EOFError, KeyboardInterrupt) as exc:
        print(f'配置未完成。{exc or "已取消输入。"}', file=sys.stderr)
        return 1
    finally:
        os.umask(previous)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
