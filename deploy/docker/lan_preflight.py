"""Check a generated CueBack installation from its non-root server image."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory


AUTH = Path('/etc/cueback/team.json')
DATA = Path('/var/lib/cueback/storage')
MODEL = Path('/models/embeddinggemma-2-740m.litertlm')
MEDIA = Path('/media')
MARKER = DATA / '.cueback-instance'


def seed():
    # Only private staging directories are mounted for this action. Creating these
    # as the service also respects the daemon's user-namespace mappings.
    from cueback.accounts import hash_password

    payload = json.load(sys.stdin)
    team = payload['team']
    team['users'][0]['password_hash'] = hash_password(payload['admin_password'])
    os.umask(0o027)
    with AUTH.open('x', encoding='utf-8') as output:
        os.fchmod(output.fileno(), 0o640)
        json.dump(team, output, ensure_ascii=False, indent=2)
        output.write('\n')
    if Path('/run/cueback-seed').is_dir():
        storage = Path('/run/cueback-seed/storage')
        storage.mkdir(mode=0o700)
        storage.chmod(0o700)


def check_media():
    if not os.access(MEDIA, os.X_OK):
        raise ValueError('服务用户无法进入媒体目录 /media，请检查目录 ACL 和挂载。')
    with os.scandir(MEDIA) as entries:
        next(entries, None)
    sample = os.environ.get('CUEBACK_MEDIA_PROBE')
    if sample:
        path = (MEDIA / sample).resolve(strict=True)
        if MEDIA not in path.parents or not path.is_file():
            raise ValueError('指定的媒体探针必须是 /media 内的普通文件。')
        with path.open('rb') as stream:
            if not stream.read(1):
                raise ValueError('指定的媒体探针文件为空。')


def check_resources():
    from cueback.access import Access
    from cueback.embedding import make_encoder

    if stat.S_IMODE(DATA.stat().st_mode) != 0o700 or stat.S_IMODE(AUTH.stat().st_mode) not in (0o600, 0o640):
        raise ValueError('数据和认证文件系统须支持受限 Unix 权限（storage 为 0700，team.json 为 0640 或 0600）。')
    Access(AUTH)  # Parse the service's user schema without opening its databases.
    check_media()
    with TemporaryDirectory(prefix='.cueback-check-', dir=DATA) as scratch:
        with closing(sqlite3.connect(Path(scratch) / 'test.sqlite3')) as db:
            if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                raise ValueError('数据目录不支持 SQLite WAL。')
            db.execute('CREATE TABLE probe (value INTEGER)')
            db.execute('INSERT INTO probe VALUES (1)')
            db.commit()
            if db.execute('SELECT value FROM probe').fetchone() != (1,):
                raise ValueError('无法从数据目录读回 SQLite 记录。')
    with closing(make_encoder(MODEL)) as encoder:
        return encoder.fingerprint


def main():
    uid, gid = os.geteuid(), os.getegid()
    if uid == 0 or gid == 0:
        raise ValueError('服务 UID 和 GID 均须为非零。')
    action, *args = sys.argv[1:]
    if action == 'seed':
        seed()
        return
    os.umask(0o077)
    instance = os.environ['CUEBACK_INSTANCE'] + '\n'
    if action in ('serve', 'check', 'release'):
        matches = False
        if not DATA.is_symlink() and not MARKER.is_symlink() and MARKER.is_file():
            with MARKER.open('rb') as stream:
                matches = stream.read(len(instance) + 1) == instance.encode('ascii')
        if action == 'release':  # Roll back only this installer's unused reservation.
            if matches:
                with os.scandir(DATA) as entries:
                    if any(entry.name != MARKER.name for entry in entries):
                        raise ValueError('已有持久数据，请保留实例标记。')
                MARKER.unlink()
                if args == ['--remove-storage']:
                    DATA.rmdir()
            return
        if not matches:
            raise ValueError('数据目录与此实例的标记不匹配。请核对宿主机挂载。')
        if action == 'serve':
            check_media()
            os.execv(sys.executable, [sys.executable, '-m', 'cueback', 'serve', *args])
    elif action == 'claim-empty':
        with os.scandir(DATA.parent) as entries:
            if next(entries, None) is not None:
                raise ValueError('首次配置需要新的空数据目录，已有文件或其他实例标记。')
        DATA.mkdir(mode=0o700)  # Exclusive reservation on operator-prepared storage.
        DATA.chmod(0o700)
    elif action != 'claim-new':
        raise ValueError('无效的预检操作。')

    claimed = False
    try:
        if action.startswith('claim-'):
            with MARKER.open('x', encoding='ascii') as marker:
                claimed = True
                marker.write(instance)
        fingerprint = check_resources()
    except BaseException:
        if claimed:
            MARKER.unlink()
        if action == 'claim-empty':
            DATA.rmdir()
        raise
    print(f'预检通过，容器 UID:GID {uid}:{gid}，模型指纹 {fingerprint}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit(f'容器预检失败。{exc}') from None
