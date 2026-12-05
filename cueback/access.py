"""Local launch tickets and revocable library-scoped team sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
import hashlib
import hmac
import json
from pathlib import Path
import secrets
from threading import Lock
import time

from .grants import WorkspaceGrants


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    name: str
    libraries: tuple[str, ...]
    manage: bool
    workspace: dict[str, str] = field(default_factory=dict, repr=False, hash=False)

    @cached_property
    def _fixed_libraries(self) -> frozenset[str] | None:
        if type(self.libraries) is tuple and all(type(item) is str for item in self.libraries):
            return frozenset(self.libraries)
        return None

    def fixed(self, library_id: str) -> bool:
        libraries = self._fixed_libraries
        if libraries is None or type(library_id) is not str:
            return '*' in self.libraries or library_id in self.libraries
        return '*' in libraries or library_id in libraries

    def allows(self, library_id: str) -> bool:
        return self.fixed(library_id) or library_id in self.workspace


class Access:
    def __init__(self, config: Path | None, grants_path: Path | None = None):
        self.config = config
        self.ticket = secrets.token_urlsafe(32) if config is None else None
        self.cookie = 'cueback_' + secrets.token_hex(6)
        self.sessions = {}
        self.lock = Lock()
        self.grants = None
        if config is not None:
            self.settings()
            if grants_path is not None:
                self.grants = WorkspaceGrants(grants_path)
                with self.grants.transaction(self.settings):
                    pass  # Revoke obsolete identities even before the first login.

    def settings(self):
        if self.config is None:
            return {}
        try:
            settings = json.loads(self.config.read_text(encoding='utf-8'))
            users = settings['users']
            roots = settings.get('roots', [])
            if not isinstance(users, list) or not isinstance(roots, list) or not all(isinstance(r, str) and Path(r).is_absolute() for r in roots):
                raise ValueError()
            names, hashes = set(), set()
            for row in users:
                hashed = row['token_sha256']
                name = row['name']
                grants = row['libraries']
                if (not isinstance(name, str) or not name or name in names or not isinstance(hashed, str)
                    or len(hashed) != 64 or len(bytes.fromhex(hashed)) != 32 or hashed.lower() in hashes
                    or not isinstance(grants, list) or not all(isinstance(k, str) for k in grants)
                    or not isinstance(row.get('manage', False), bool)
                    or not isinstance(row.get('workspace_grants', False), bool)):
                    raise ValueError()
                row['token_sha256'] = hashed.lower()
                names.add(name)
                hashes.add(hashed.lower())
            return settings
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError('团队权限配置不可用。') from exc

    @staticmethod
    def _team_principal(settings, hashed, name, db=None):
        for row in settings['users']:
            if hmac.compare_digest(row['token_sha256'], hashed) and (name is None or name == row['name']):
                workspace = {}
                if db is not None and row.get('workspace_grants'):
                    workspace = WorkspaceGrants.libraries(db, row['name'], hashed)
                return Principal(row['name'], tuple(row['libraries']), row.get('manage', False), workspace)
        return None

    def principal(self, hashed: str, *, name=None, settings=None):
        if not self.config:
            return Principal('personal', ('*',), True) if hashed == 'personal' else None
        # A management transaction supplies its own validated settings to recheck the fixed admin role.
        if settings is not None or self.grants is None:
            return self._team_principal(self.settings() if settings is None else settings, hashed, name)
        with self.grants.transaction(self.settings) as (db, current):
            return self._team_principal(current, hashed, name, db)

    def grant_root(self, path: Path):
        if self.config and not any(path.is_relative_to(Path(root).resolve()) for root in self.settings().get('roots', [])):
            raise PermissionError('目录不在管理员允许的媒体根目录内。')

    def login(self, token: str, *, launch=False) -> str | None:
        if not isinstance(token, str) or len(token) > 4096:
            return None
        hashed = digest(token)
        user = self.principal(hashed) if not launch and self.config else None
        with self.lock:
            if launch and self.ticket and hmac.compare_digest(self.ticket.encode(), token.encode()):
                self.ticket = None
                hashed, name = 'personal', 'personal'
            elif user:
                name = user.name
            else:
                return None
            now = time.monotonic()
            self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
            if len(self.sessions) >= 4096:
                self.sessions.pop(next(iter(self.sessions)))
            session = secrets.token_urlsafe(32)
            self.sessions[digest(session)] = (hashed, now + 24 * 3600, name)
            return session

    def session(self, session: str, *, settings=None):
        with self.lock:
            entry = self.sessions.get(digest(session))
        return self.principal(entry[0], name=entry[2], settings=settings) if entry and entry[1] > time.monotonic() else None

    def logout(self, session: str):
        with self.lock:
            self.sessions.pop(digest(session), None)
