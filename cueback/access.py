"""Local launch tickets and revocable library-scoped team credentials."""
from __future__ import annotations

from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Lock
import time

from .accounts import AccountError, TeamAccounts, valid_password_hash, verify_password
from .grants import WorkspaceGrants


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    name: str
    libraries: tuple[str, ...]
    manage: bool
    workspace: dict[str, str] = field(default_factory=dict, repr=False, hash=False)
    account_id: str = ''
    source: str = 'personal'
    auth_kind: str = 'personal'
    generation: str = field(default='', repr=False)

    @property
    def favorite_owner(self):
        # SQLite BLOB owners are disjoint from every existing TEXT configuration username.
        return self.account_id.encode('ascii') if self.source == 'local' else self.name

    def fixed(self, library_id: str) -> bool:
        return '*' in self.libraries or library_id in self.libraries

    def allows(self, library_id: str) -> bool:
        return self.fixed(library_id) or library_id in self.workspace


class LoginAttempts:
    """Keep at most one minute of failures, bounded across all clients."""

    def __init__(self):
        self.lock = Lock()
        self.failures = deque(maxlen=128)

    def check(self, identity):
        cutoff = time.monotonic() - 60
        with self.lock:
            while self.failures and self.failures[0][0] <= cutoff:
                self.failures.popleft()
            if sum(key == identity for _, key in self.failures) >= 10:
                raise AccountError(429, '此账号尝试过于频繁，请稍后重试。')

    def failed(self, identity):
        with self.lock:
            self.failures.append((time.monotonic(), identity))


class Access:
    def __init__(self, config: Path | None, grants_path: Path | None = None):
        self.config = config
        self.ticket = secrets.token_urlsafe(32) if config is None else None
        self.cookie = 'cueback_' + secrets.token_hex(6)
        self.sessions = {}
        self.lock = Lock()
        self.attempts = LoginAttempts()
        self.grants = None
        self.accounts = None
        if config is not None:
            self.settings()
            if grants_path is not None:
                try:
                    self.accounts = self.grants = TeamAccounts(grants_path)
                    with self.grants.transaction(self.settings):
                        pass  # Reconcile configured identities before any credential is used.
                except (OSError, sqlite3.Error):
                    raise RuntimeError('团队账号存储不可用。') from None

    def settings(self):
        if self.config is None:
            return {}
        try:
            settings = json.loads(self.config.read_text(encoding='utf-8'))
            users = settings['users']
            roots = settings.get('roots', [])
            if (not isinstance(users, list) or not isinstance(roots, list)
                    or not all(isinstance(r, str) and Path(r).is_absolute() for r in roots)):
                raise ValueError()
            names, hashes = set(), set()
            for row in users:
                hashed = row.get('token_sha256')
                password_hash = row.get('password_hash')
                name = row['name']
                libraries = row['libraries']
                if (not isinstance(name, str) or not name or name in names or 'password' in row
                        or (hashed is None and password_hash is None)
                        or ('password_hash' in row and not valid_password_hash(password_hash))
                        or ('token_sha256' in row and (not isinstance(hashed, str)
                            or not re.fullmatch(r'[0-9a-fA-F]{64}', hashed) or hashed.lower() in hashes))
                        or not isinstance(libraries, list) or not all(isinstance(k, str) for k in libraries)
                        or not isinstance(row.get('manage', False), bool)
                        or not isinstance(row.get('workspace_grants', False), bool)):
                    raise ValueError()
                names.add(name)
                row['id'] = 'c_' + digest(name)
                row['source'] = 'config'
                if hashed is not None:
                    hashed = hashed.lower()
                    hashes.add(hashed)
                row['binding'] = digest(json.dumps([hashed, password_hash], separators=(',', ':')))
                # A replacement in the deployment configuration cannot inherit extra grants.
                # Self-service password changes live in SQLite and keep this binding.
                row['token_sha256'] = hashed or 'c_' + row['binding']
            if self.accounts is not None:
                users.extend(row for row in self.accounts.local_users() if row['name'] not in names)
            return settings
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError('团队权限配置不可用。') from exc

    @contextmanager
    def _snapshot(self, settings=None):
        if self.grants is not None and settings is None:
            with self.grants.transaction(self.settings) as snapshot:
                yield snapshot
        elif self.accounts is not None:
            # A management writer owns the lock. Its caller supplies the fresh file policy.
            with closing(self.accounts._connect()) as db:
                yield db, settings
        else:
            yield None, self.settings() if settings is None else settings

    @staticmethod
    def _user(db, row, kind, *, generation=None, workspace=True):
        if row is None:
            return None
        state = TeamAccounts.state(db, row)
        if state is None or not state.enabled or (generation is not None and generation != state.generation):
            return None
        libraries = {}
        if workspace and db is not None and row.get('workspace_grants'):
            libraries = WorkspaceGrants.libraries(db, row['name'], row['token_sha256'])
        return Principal(row['name'], tuple(row['libraries']), kind != 'key' and row.get('manage', False),
                         libraries, row['id'], row['source'], kind, state.generation)

    @staticmethod
    def _token_row(settings, hashed):
        return next((row for row in settings['users'] if row['source'] == 'config'
                     and hmac.compare_digest(row['token_sha256'], hashed)), None)

    def principal(self, hashed: str, *, name=None, settings=None):
        if not self.config:
            return Principal('personal', ('*',), True) if hashed == 'personal' else None
        if not isinstance(hashed, str) or not re.fullmatch(r'[0-9a-f]{64}', hashed):
            return None
        with self._snapshot(settings) as (db, policy):
            owner = db.execute('SELECT owner FROM account_keys WHERE digest=?', (hashed,)).fetchone() if db is not None else None
            if owner:
                row = next((row for row in policy['users'] if row['id'] == owner[0]), None)
                kind = 'key'
            else:
                row = self._token_row(policy, hashed)
                kind = 'token'
            if row is None or (name is not None and row['name'] != name):
                return None
            return self._user(db, row, kind, workspace=settings is None)

    def grant_root(self, path: Path):
        if self.config and not any(path.is_relative_to(Path(root).resolve()) for root in self.settings().get('roots', [])):
            raise PermissionError('目录不在管理员允许的媒体根目录内。')

    def new_session(self, user: Principal) -> str:
        with self.lock:
            now = time.monotonic()
            self.sessions = {key: value for key, value in self.sessions.items() if value[0] > now}
            if len(self.sessions) >= 4096:
                self.sessions.pop(next(iter(self.sessions)))
            session = secrets.token_urlsafe(32)
            kind = 'token_session' if user.auth_kind == 'token' else user.auth_kind
            self.sessions[digest(session)] = (now + 24 * 3600, user.account_id, user.generation, kind)
            return session

    def login(self, token: str, *, launch=False) -> str | None:
        if not isinstance(token, str) or not token or len(token) > 4096:
            return None
        try:
            encoded = token.encode('utf-8')
        except UnicodeEncodeError:
            return None
        if launch:
            with self.lock:
                if not self.ticket or not hmac.compare_digest(self.ticket.encode(), encoded):
                    return None
                self.ticket = None
            return self.new_session(Principal('personal', ('*',), True))
        if not self.config:
            return None
        # A personal API key is never exchangeable for a browser session.
        user = self.principal(digest(token))
        return self.new_session(user) if user and user.auth_kind == 'token' else None

    def login_password(self, name, password) -> str | None:
        if not self.config or not isinstance(name, str):
            return None
        with self._snapshot() as (db, policy):
            row = next((row for row in policy['users'] if row['name'] == name), None)
            state = TeamAccounts.state(db, row) if row else None
        encoded = state.password_hash if state and state.enabled else None
        if not verify_password(password, encoded):
            return None
        # The expensive KDF ran outside any transaction. Check the exact incarnation again.
        with self._snapshot() as (db, current):
            latest = next((item for item in current['users'] if item['id'] == row['id']), None)
            user = self._user(db, latest, 'password', generation=state.generation, workspace=False)
        return self.new_session(user) if user else None

    def session(self, session: str, *, settings=None):
        with self.lock:
            entry = self.sessions.get(digest(session))
        if not entry or entry[0] <= time.monotonic():
            return None
        if not self.config:
            return Principal('personal', ('*',), True) if entry[3] == 'personal' else None
        with self._snapshot(settings) as (db, policy):
            row = next((row for row in policy['users'] if row['id'] == entry[1]), None)
            return self._user(db, row, entry[3], generation=entry[2], workspace=settings is None)

    def logout(self, session: str):
        with self.lock:
            self.sessions.pop(digest(session), None)
