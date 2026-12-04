"""Password credentials and personal API keys in the team workspace database."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets

from .grants import WorkspaceGrants


_SCRYPT_PARAMS = {'n': 2**15, 'r': 8, 'p': 3, 'maxmem': 64 * 1024**2, 'dklen': 32}
_HASH_PREFIX = 'scrypt$32768$8$3$'
_HASH_PATTERN = re.compile(re.escape(_HASH_PREFIX) + r'[0-9a-f]{32}\$[0-9a-f]{64}')
_DUMMY_HASH = _HASH_PREFIX + '00' * 16 + '$' + '00' * 32


class AccountError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def valid_password_hash(value) -> bool:
    return isinstance(value, str) and _HASH_PATTERN.fullmatch(value) is not None


def _password_bytes(password):
    if isinstance(password, str) and len(password) <= 1024:
        try:
            value = password.encode('utf-8')
        except UnicodeEncodeError:
            return None
        if len(value) <= 1024:
            return value
    return None


def hash_password(password: str) -> str:
    """Return a salted verifier suitable for a read-only team.json password_hash."""
    value = _password_bytes(password)
    if value is None or len(password) < 8:
        raise ValueError('密码至少需要 8 个字符，UTF-8 编码不能超过 1024 字节。')
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(value, salt=salt, **_SCRYPT_PARAMS)
    return _HASH_PREFIX + salt.hex() + '$' + derived.hex()


def verify_password(password, encoded) -> bool:
    value = _password_bytes(password)
    if value is None:
        return False
    valid = valid_password_hash(encoded)
    # Unknown, disabled, and token-only accounts do the same KDF as a wrong password.
    *_, salt, expected = (encoded if valid else _DUMMY_HASH).split('$')
    actual = hashlib.scrypt(value, salt=bytes.fromhex(salt), **_SCRYPT_PARAMS)
    return hmac.compare_digest(actual, bytes.fromhex(expected)) and valid


def checked_name(value):
    if not (isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable() and value == value.strip()):
        raise ValueError('名称须为 1 到 64 个可显示字符。')
    return value


@dataclass(frozen=True)
class AccountState:
    enabled: bool
    generation: str = field(repr=False)
    password_hash: str | None = field(repr=False)
    change_recommended: bool


def summary(row, state):
    return {'id': row['id'], 'name': row['name'], 'source': row['source'], 'enabled': state.enabled,
            'can_manage': row.get('manage', False) and '*' in row['libraries'],
            'has_password': bool(state.password_hash), 'password_change_recommended': state.change_recommended}


def local_policy(account_id, name):
    # This non-digest grant identifier can never authenticate a bearer token.
    return {'id': account_id, 'name': name, 'source': 'local', 'token_sha256': account_id,
            'libraries': [], 'manage': False, 'workspace_grants': True}


class TeamAccounts(WorkspaceGrants):
    """Serialize account changes with grants using the same SQLite writer lock."""

    def __init__(self, path: Path):
        required = path.with_name(path.name + '.required')
        if required.exists() and not path.is_file():
            raise RuntimeError('缺少团队账号与授权数据库。请恢复同一部署的完整持久数据。')
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if hasattr(os, 'fchmod'):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        super().__init__(path)
        with closing(self._connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS team_accounts (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, binding TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1, generation TEXT NOT NULL, password_hash TEXT,
                    change_recommended INTEGER NOT NULL DEFAULT 0, UNIQUE(source, name)
                );
                CREATE TABLE IF NOT EXISTS account_keys (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES team_accounts(id) ON DELETE CASCADE,
                    digest TEXT NOT NULL UNIQUE, name TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS account_keys_owner ON account_keys(owner);
            ''')
        os.close(os.open(required, os.O_CREAT | os.O_WRONLY, 0o600))

    def _connect(self):
        db = super()._connect()
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def local_users(self):
        with closing(self._connect()) as db:
            return [local_policy(*row) for row in db.execute(
                "SELECT id, name FROM team_accounts WHERE source='local' ORDER BY name")]

    @staticmethod
    def _reconcile(db, users):
        WorkspaceGrants._reconcile(db, users)
        configured = {row['id']: row for row in users if row['source'] == 'config'}
        for account_id, binding in db.execute("SELECT id, binding FROM team_accounts WHERE source='config'").fetchall():
            row = configured.get(account_id)
            if row and row['binding'] == binding:
                del configured[account_id]
            else:
                # Removing or replacing a configured identity also removes its overrides and all keys.
                db.execute('DELETE FROM team_accounts WHERE id=?', (account_id,))
        for account_id, row in configured.items():
            db.execute('''INSERT INTO team_accounts(id,name,source,binding,generation)
                          VALUES (?,?,'config',?,?)''', (account_id, row['name'], row['binding'], secrets.token_hex(16)))
            shadowed = db.execute("SELECT id FROM team_accounts WHERE source='local' AND name=? AND enabled=1",
                                  (row['name'],)).fetchone()
            if shadowed:
                TeamAccounts.set_enabled(db, shadowed[0], False)

    @staticmethod
    def state(db, row):
        if db is None:
            return AccountState(True, row['binding'], row.get('password_hash'), False) if row['source'] == 'config' else None
        record = db.execute('''SELECT enabled, generation, password_hash, change_recommended, binding
                               FROM team_accounts WHERE id=? AND name=?''', (row['id'], row['name'])).fetchone()
        if record is None:
            return None
        enabled, generation, override, change_recommended, binding = record
        if binding != row.get('binding'):
            return None
        return AccountState(bool(enabled), generation, override or row.get('password_hash'), bool(change_recommended))

    @staticmethod
    def create(db, name, encoded):
        account_id = 'u_' + secrets.token_hex(16)
        db.execute('''INSERT INTO team_accounts(id,name,source,generation,password_hash,change_recommended)
                      VALUES (?,?,'local',?,?,1)''', (account_id, name, secrets.token_hex(16), encoded))
        return local_policy(account_id, name)

    @staticmethod
    def change_password(db, account_id, encoded, *, reset):
        db.execute('UPDATE team_accounts SET password_hash=?, generation=?, change_recommended=? WHERE id=?',
                   (encoded, secrets.token_hex(16), int(reset), account_id))
        if reset:
            db.execute('DELETE FROM account_keys WHERE owner=?', (account_id,))

    @staticmethod
    def set_enabled(db, account_id, enabled):
        db.execute('UPDATE team_accounts SET enabled=?, generation=? WHERE id=? AND enabled<>?',
                   (int(enabled), secrets.token_hex(16), account_id, int(enabled)))
        if not enabled:
            db.execute('DELETE FROM account_keys WHERE owner=?', (account_id,))

    @staticmethod
    def list_keys(db, owner):
        return [{'id': key_id, 'name': name, 'created_at': created} for key_id, name, created in db.execute(
            'SELECT id, name, created_at FROM account_keys WHERE owner=? ORDER BY rowid', (owner,))]

    @staticmethod
    def issue_key(db, owner, name):
        if db.execute('SELECT count(*) FROM account_keys WHERE owner=?', (owner,)).fetchone()[0] >= 32:
            raise AccountError(409, '每个账号最多可保留 32 把有效密钥。')
        key_id = 'k_' + secrets.token_hex(16)
        secret = 'cbk_' + secrets.token_urlsafe(32)
        created = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        hashed = hashlib.sha256(secret.encode('ascii')).hexdigest()
        db.execute('INSERT INTO account_keys(id,owner,digest,name,created_at) VALUES (?,?,?,?,?)',
                   (key_id, owner, hashed, name, created))
        return {'key': {'id': key_id, 'name': name, 'created_at': created}, 'secret': secret}

    @staticmethod
    def revoke_key(db, owner, key_id):
        if db.execute('DELETE FROM account_keys WHERE id=? AND owner=?', (key_id, owner)).rowcount != 1:
            raise KeyError()
