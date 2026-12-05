"""First-install wizard and shared configuration checks for the native package."""

import ctypes
import errno
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from cueback.access import Access
from cueback.accounts import checked_name, hash_password
from cueback.media import inspect_path

DEFAULTS = {
    'host': '127.0.0.1', 'port': 8312, 'public_url': '', 'allow_insecure_lan': False,
    'model': '', 'data_dir': '', 'tls_cert': '', 'tls_key': '', 'separate_query_model': False,
}
CONFIGS = ('team.json', 'server.json')
PENDING = '.first-install'
DATABASES = ('catalog.sqlite3', 'grants.sqlite3', 'favorites.sqlite3')
SERVICE_DATA = ('previews-v3', *(name + suffix for name in DATABASES for suffix in ('', '-wal', '-shm', '-journal')))
# Explicit unicast LAN ranges accepted by the team clients. is_private also
# includes documentation and reserved addresses on some Python versions.
LAN_RANGES = tuple(map(ipaddress.ip_network, (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', 'fc00::/7',
)))


def json_write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as stream:
        name = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.close()
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def listen_ip(value):
    try:
        if '%' not in value:
            return ipaddress.ip_address(value)
    except ValueError:
        pass
    raise ValueError('监听 IP 应为本机的 IPv4 或不带作用域的 IPv6 地址。请单独填写端口。')


def http_address(host, port):
    return f'http://[{host}]:{port}' if host.version == 6 else f'http://{host}:{port}'


def wizard_endpoint(url, port, *, direct_tls):
    origin = public_origin(url)
    if origin.scheme != 'https':
        raise ValueError('团队入口需要 HTTPS。')
    host = origin.hostname.rstrip('.')
    if ':' in host:
        address = listen_ip(host)
        if (address.is_unspecified or address.is_multicast
                or not re.fullmatch(r'\[[^\]]+\](?::[0-9]+)?', origin.netloc)):
            raise ValueError('IPv6 HTTPS 入口须使用实际地址，并放在方括号中。')
        host = str(address)
    else:
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
            if (len(host) > 253 or '[' in origin.netloc or re.fullmatch(r'[0-9.]+', host)
                    or not re.fullmatch(rf'{label}(?:\.{label})*', host, re.ASCII)):
                raise ValueError('HTTPS 入口须使用有效的 IP 或 ASCII 主机名。') from None
        else:
            if address.is_unspecified or address.is_multicast:
                raise ValueError('HTTPS 入口须使用客户端实际访问的 IP 或主机名。')
    external_port = origin.port
    if direct_tls and (external_port or 443) != port:
        raise ValueError('直接 HTTPS 入口的端口须与服务端口一致。')
    endpoint = f'[{host}]' if ':' in host else host
    if external_port and external_port != 443:
        endpoint += f':{external_port}'
    return f'https://{endpoint}'


def wizard_server():
    env = os.environ
    mode = env.get('wizard_network_mode') or 'loopback'
    if mode not in ('loopback', 'proxy', 'lan', 'https'):
        raise ValueError('请选择本机、HTTPS 反代、可信内网 HTTP 或直接 HTTPS。')
    host = listen_ip(env.get('wizard_host', '').strip() or DEFAULTS['host'])
    raw_port = env.get('wizard_port', str(DEFAULTS['port'])).strip()
    if not re.fullmatch(r'[0-9]{1,5}', raw_port):
        raise ValueError('服务端口须为 1024–65535 之间的整数。')
    port = int(raw_port)
    url = env.get('wizard_public_url', '').strip()
    cert = env.get('wizard_tls_cert', '')
    key = env.get('wizard_tls_key', '')
    if mode in ('loopback', 'proxy') and not host.is_loopback:
        raise ValueError('本机和同机 HTTPS 反代模式需要回环监听 IP，如 127.0.0.1 或 ::1。')
    if mode in ('loopback', 'lan') and url:
        raise ValueError('本机和内网 HTTP 的入口由 IP 和端口生成，请清空 HTTPS 入口字段。')
    if mode in ('proxy', 'https') and not url:
        raise ValueError('请填写浏览器和团队客户端使用的完整 HTTPS 站点根地址。')
    if mode != 'https' and (cert or key):
        raise ValueError('直接 HTTPS 才使用证书与私钥，请核对访问方式。')
    if mode == 'https' and not (cert and key):
        raise ValueError('直接 HTTPS 需要同时填写证书与私钥文件的绝对路径。')
    if mode == 'lan':
        if not any(host in network for network in LAN_RANGES):
            raise ValueError('可信内网 HTTP 需要 NAS 当前网卡的私有 IPv4、IPv4 链路本地或 IPv6 ULA 地址。')
        url = http_address(host, port)
    settings = dict(host=str(host), port=port, public_url=url, allow_insecure_lan=mode == 'lan',
                    model=env.get('wizard_model', ''), data_dir=env.get('wizard_data_dir', ''),
                    tls_cert=cert, tls_key=key)
    if mode in ('proxy', 'https'):
        settings['public_url'] = wizard_endpoint(url, port, direct_tls=mode == 'https')
    return settings


def public_origin(url):
    try:
        origin = urlsplit(url)
        if (any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url) or '\\' in url
                or origin.scheme not in ('http', 'https') or not origin.hostname or '@' in origin.netloc
                or origin.path not in ('', '/') or '?' in url or '#' in url or origin.netloc.endswith(':')
                or origin.port == 0):
            raise ValueError()
        return origin
    except ValueError:
        raise ValueError('服务入口应为包含协议、主机和可选端口的站点根地址。') from None


def network(settings):
    host = listen_ip(settings['host'])
    port = settings['port']
    if not 1024 <= port <= 65535:
        raise ValueError('服务端口须为 1024–65535 之间的整数。')
    url = settings['public_url']
    scheme = public_origin(url).scheme if url else ''
    lan = settings['allow_insecure_lan']
    cert, key = settings['tls_cert'], settings['tls_key']
    if bool(cert) != bool(key):
        raise ValueError('TLS 证书和私钥需要同时设置。')
    if scheme == 'http' and (not lan or cert):
        raise ValueError('团队入口需要 HTTPS。可信内网测试可显式选择 HTTP。')
    if (cert or not host.is_loopback) and not url:
        raise ValueError('外部监听或内置 TLS 需要 public_url。')
    if not host.is_loopback and not cert and (not lan or scheme != 'http'):
        raise ValueError('外部监听需内置 TLS，或显式配置可信内网 HTTP 入口。')
    return host, port, url.rstrip('/') if url else http_address(host, port)


def assigned_ip(host, family):
    # Linux bind can permit non-local or broadcast addresses. Read interface addresses
    # through libc so the check also handles secondary addresses without iproute2.
    class Interface(ctypes.Structure):
        pass

    pointer = ctypes.POINTER(Interface)
    Interface._fields_ = [('next', pointer), ('name', ctypes.c_char_p), ('flags', ctypes.c_uint),
                          ('address', ctypes.c_void_p)]
    libc = ctypes.CDLL(None, use_errno=True)
    head = pointer()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        raise OSError(ctypes.get_errno(), '读取本机网卡失败')
    try:
        node = head
        while node:
            row = node.contents
            addr = row.address
            if addr and row.flags & 1 and ctypes.c_ushort.from_address(addr).value == family:
                # Offsets of the address members in Linux sockaddr_in and sockaddr_in6.
                offset = 4 if family == socket.AF_INET else 8
                if ctypes.string_at(addr + offset, len(host.packed)) == host.packed:
                    return True
            node = row.next
        return False
    finally:
        libc.freeifaddrs(head)


def probe_listener(host, port, *, local_only):
    family = socket.AF_INET6 if host.version == 6 else socket.AF_INET
    try:
        if local_only and not assigned_ip(host, family):
            raise OSError(errno.EADDRNOTAVAIL, '未配置在本机网卡')
        with socket.socket(family) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((str(host), port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise ValueError(f'服务端口 {port} 已被占用，请选择空闲端口。') from exc
        raise ValueError('无法绑定监听 IP 和端口，请核对 NAS 当前网卡地址和包用户的监听权限。') from exc


def absolute_path(value, label):
    path = Path(value)
    if not path.is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f'{label}需要本机绝对路径。')
    return path


class GrantRequired(ValueError):
    pass


def path_error(message, error):
    if isinstance(error, PermissionError) or getattr(error, 'errno', None) == errno.EROFS:
        return GrantRequired(message)
    return ValueError(message)


def checked_path(path, label, var, check_files):
    # Deferred installation checks path syntax and overlap without following the path.
    lexical = Path(os.path.normpath(path))
    if not check_files:
        return lexical
    keys = ('TRIM_DATA_ACCESSIBLE_PATHS', 'TRIM_DATA_SHARE_PATHS')
    grants = [var, *(Path(p) for key in keys for p in os.environ.get(key, '').split(':') if p.startswith('/'))]
    package_var = os.environ.get('TRIM_PKGVAR', '')
    if package_var.startswith('/'):
        grants.append(Path(package_var))  # fnOS also exposes the package directory through a symlink.
    if any(lexical.is_relative_to(grant) or lexical.is_relative_to(grant.resolve()) for grant in grants):
        resolved = path.resolve()
        if any(resolved.is_relative_to(grant.resolve()) for grant in grants):
            return resolved
    raise GrantRequired(f'{label}未获授权。请在应用设置 → 授权目录添加对应目录，再检查配置。')


def settings_args(etc, var, *, stage=None, check_files=True, probe=False, extra_root=''):
    def config(name):
        return stage / name if stage and (stage / name).is_file() else etc / name

    server = json.loads(config('server.json').read_text(encoding='utf-8'))
    if not isinstance(server, dict) or server.keys() - DEFAULTS.keys():
        raise ValueError('server.json 包含未知设置。')
    settings = DEFAULTS | server
    for key, value in settings.items():
        if type(value) is not type(DEFAULTS[key]):
            raise ValueError(f'server.json 的 {key} 类型不正确。')
    host, port, entry = network(settings)
    fresh = stage is not None and all((stage / name).is_file() for name in CONFIGS)
    team = config('team.json')
    roots = Access(team).settings().get('roots', [])
    if extra_root and extra_root not in roots:
        roots.append(extra_root)
    data = absolute_path(settings['data_dir'], '数据目录') if settings['data_dir'] else var / 'data'
    data = checked_path(data, '数据目录', var, check_files)
    if fresh:
        internal = (etc, var / 'control', Path(__file__).resolve().parent)
        if any(data.is_relative_to(path) or path.is_relative_to(data) for path in internal):
            raise ValueError('持久数据目录须与应用安装、配置和运行控制目录分开。')
    for root_name in roots:
        root = absolute_path(root_name, '媒体根目录')
        resolved = checked_path(root, '媒体根目录', var, check_files)
        if data.is_relative_to(resolved) or resolved.is_relative_to(data):
            raise ValueError('媒体根目录与持久数据目录须分开，不能相同或互相包含。')
        if check_files:
            try:
                inspect_path(root, directory=True)
                with os.scandir(root):
                    if not os.access(root, os.X_OK):
                        raise PermissionError()
            except OSError as exc:
                raise path_error(f'媒体根目录不可用：{root}。请检查挂载、符号链接及 cueback_team 的读取和遍历权限。', exc) from exc
    if check_files:
        try:
            # The service creates its private default on first start. Installation
            # can probe the parent without leaving a data directory on failure.
            target = var if not settings['data_dir'] and not data.exists() else data
            with tempfile.TemporaryFile(dir=target):
                pass
            if fresh and any(os.path.lexists(data / name) for name in SERVICE_DATA):
                raise ValueError('数据目录已有 CueBack 数据。请恢复原配置、升级已有应用，或选择新的数据目录。')
        except OSError as exc:
            raise path_error(f'数据目录不可写：{data}。请先创建目录，并授予 cueback_team 读写权限。', exc) from exc
    args = ['serve', '--team-config', str(team), '--data-dir', str(data), '--host', str(host), '--port', str(port)]
    if settings['public_url']:
        args += ['--public-url', settings['public_url']]
    if settings['allow_insecure_lan']:
        args.append('--allow-insecure-lan')
    if settings['model']:
        model = absolute_path(settings['model'], '模型')
        if model.suffix.lower() != '.litertlm':
            raise ValueError('模型应指向可读取的 EmbeddingGemma 2 .litertlm 普通文件。')
        if check_files:
            model = checked_path(model, '模型目录', var, True)
            try:
                if not model.is_file():
                    raise FileNotFoundError()
                with model.open('rb'):
                    pass
            except OSError as exc:
                raise path_error(f'模型文件不可读：{model}。请检查模型路径并授权其所在目录。', exc) from exc
            if fresh:
                check_model(model, var)
        args += ['--model', str(model)]
    if settings['separate_query_model']:
        if not settings['model']:
            raise ValueError('独立查询模型需要配置 model。')
        args.append('--separate-query-model')
    if settings['tls_cert']:
        cert = absolute_path(settings['tls_cert'], 'TLS 证书')
        key = absolute_path(settings['tls_key'], 'TLS 私钥')
        if check_files:
            cert = checked_path(cert, '证书目录', var, True)
            key = checked_path(key, '私钥目录', var, True)
            try:
                if not (cert.is_file() and key.is_file()):
                    raise FileNotFoundError()
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password='')
            except (OSError, ValueError) as exc:
                raise path_error('TLS 证书或私钥不可用，请检查授权及 PEM 格式，并使用匹配的无口令私钥。', exc) from exc
        args += ['--cert', str(cert), '--key', str(key)]
    if probe:
        probe_listener(host, port, local_only=fresh and settings['allow_insecure_lan'])
    return args, entry


def check_model(model, var):
    # Keep native LiteRT failures and excessive diagnostics out of the lifecycle process.
    command = [sys.executable, '-IB', str(Path(__file__).with_name('fnos.py')), 'model-check', str(model)]
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': str(var), 'TMPDIR': str(var)}
    with tempfile.TemporaryFile(dir=var) as log:
        try:
            result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, timeout=55)
        except subprocess.TimeoutExpired as exc:
            raise ValueError('模型初始化超时。请检查模型和 NAS 可用内存，或暂时留空模型路径。') from exc
        if result.returncode:
            log.seek(max(0, log.tell() - 4096))
            lines = log.read().decode(errors='replace').splitlines()
            detail = lines[-1] if lines and result.returncode == 1 else ''
            raise ValueError(f'无法加载 EmbeddingGemma 2 模型，请检查权重文件。{detail}')


def pending_stage(etc):
    stage = etc / PENDING
    try:
        info = stage.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('待核验配置目录不可用，请检查应用配置目录的所有者和权限。')
    return stage


def publish(etc, stage):
    """Only link missing files. A surviving stage identifies our links after an interruption."""
    try:
        for name in CONFIGS:
            src, dest = stage / name, etc / name
            if not src.exists():  # Part of a restored configuration.
                if not dest.is_file():
                    raise ValueError(f'现有 {name} 不是可用的配置文件。请检查原配置后重试。')
                continue
            try:
                os.link(src, dest, follow_symlinks=False)
            except FileExistsError:
                if dest.is_symlink() or not dest.is_file() or not src.samefile(dest):
                    raise ValueError(f'发现已有 {name}，已保留原文件。请核对恢复的配置。') from None
    except BaseException:
        for name in CONFIGS:
            src, dest = stage / name, etc / name
            if src.is_file() and not dest.is_symlink() and dest.is_file() and src.samefile(dest):
                dest.unlink()
        raise
    for name in (*CONFIGS, 'deferred'):
        (stage / name).unlink(missing_ok=True)
    stage.rmdir()


def finish_pending(etc, var, *, extra_root=''):
    stage = pending_stage(etc)
    if stage is not None:
        _, entry = settings_args(etc, var, stage=stage, probe=True, extra_root=extra_root)
        publish(etc, stage)
        print(f'配置已生效。服务启动后的入口为 {entry}')
        return entry
    return None


def add_media_root(etc, var, value):
    root = str(absolute_path(value, '媒体根目录'))
    team = etc / 'team.json'
    config = json.loads(team.read_text(encoding='utf-8'))
    roots = config.setdefault('roots', [])
    if root not in roots:
        settings_args(etc, var, extra_root=root)
        roots.append(root)
        json_write(team, config)


def wizard_admin():
    name = checked_name(os.environ.get('wizard_admin_username', 'admin'))
    password = os.environ.pop('wizard_admin_password', '')
    confirmation = os.environ.pop('wizard_admin_password_confirm', '')
    digest = os.environ.get('wizard_admin_sha256', '')
    admin = {'name': name, 'libraries': ['*'], 'manage': True}
    if digest:
        if not re.fullmatch(r'[a-fA-F0-9]{64}', digest):
            raise ValueError('旧环境文件的 wizard_admin_sha256 需要 64 位十六进制摘要。')
        admin['token_sha256'] = digest.lower()
    if password or confirmation:
        if not password or not confirmation:
            raise ValueError('请填写管理员密码和确认密码。')
        if password != confirmation:
            raise ValueError('两次输入的管理员密码不一致。')
        admin['password_hash'] = hash_password(password)
    elif not digest:
        raise ValueError('请填写管理员密码和确认密码。旧环境文件可使用 wizard_admin_sha256 摘要。')
    return admin


def initialize(etc, var):
    pending = pending_stage(etc)
    if pending is not None:
        if (pending / 'deferred').exists():
            print('请在应用设置授权所填目录，再提交「检查配置」或启动服务。')
        else:
            finish_pending(etc, var)
        return
    missing = [name for name in CONFIGS if not os.path.lexists(etc / name)]
    if not missing:
        return
    fresh = len(missing) == len(CONFIGS)
    timing = (os.environ.get('wizard_path_check') or 'after_grant') if fresh else 'now'
    if timing not in ('now', 'after_grant'):
        raise ValueError('请选择安装时核验，或安装授权后核验。')
    path_fields = ('wizard_media_root', 'wizard_model', 'wizard_data_dir', 'wizard_tls_cert', 'wizard_tls_key')
    deferred = timing == 'after_grant' and any(os.environ.get(field) for field in path_fields)
    with tempfile.TemporaryDirectory(dir=etc) as folder:
        stage = Path(folder) / 'setup'
        stage.mkdir(mode=0o700)
        if 'team.json' in missing:
            admin = wizard_admin()
            raw = os.environ.get('wizard_media_root', '') if fresh else ''
            roots = [str(absolute_path(raw, '媒体根目录'))] if raw else []
            json_write(stage / 'team.json', {'roots': roots, 'users': [admin]})
        if 'server.json' in missing:
            json_write(stage / 'server.json', wizard_server() if fresh else DEFAULTS)
        if fresh:
            _, entry = settings_args(etc, var, stage=stage, check_files=not deferred, probe=True)
        if deferred:
            (stage / 'deferred').touch(mode=0o600)
        stage.rename(etc / PENDING)
    if deferred:
        print(f'已保存待核验配置。授权所填目录后提交「检查配置」或启动服务。启动后的入口为 {entry}')
    else:
        publish(etc, etc / PENDING)
        if fresh:
            print(f'服务启动后的入口为 {entry}')
