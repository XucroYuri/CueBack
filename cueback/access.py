"""Local launch tickets and revocable library-scoped team sessions."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import secrets
from threading import Lock
import time


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    name: str
    libraries: tuple[str, ...]
    manage: bool

    def allows(self, library_id: str) -> bool:
        return '*' in self.libraries or library_id in self.libraries


class Access:
    def __init__(self, config: Path | None):
        self.config = config
        self.ticket = secrets.token_urlsafe(32) if config is None else None
        self.cookie = 'cueback_' + secrets.token_hex(6)
        self.sessions = {}
        self.lock = Lock()
        if config is not None:
            self.settings()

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
                if (not isinstance(name, str) or not name or name in names or hashed in hashes
                    or not isinstance(hashed, str) or len(hashed) != 64 or len(bytes.fromhex(hashed)) != 32 or not isinstance(grants, list)
                    or not all(isinstance(k, str) for k in grants) or not isinstance(row.get('manage', False), bool)):
                    raise ValueError()
                names.add(name)
                hashes.add(hashed)
            return settings
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError('团队权限配置不可用。') from exc

    def principal(self, hashed: str):
        if not self.config:
            return Principal('personal', ('*',), True) if hashed == 'personal' else None
        for row in self.settings()['users']:
            if hmac.compare_digest(row['token_sha256'].lower(), hashed):
                return Principal(row['name'], tuple(row['libraries']), row.get('manage', False))
        return None

    def grant_root(self, path: Path):
        if self.config and not any(path.is_relative_to(Path(root).resolve()) for root in self.settings().get('roots', [])):
            raise PermissionError('目录不在管理员允许的媒体根目录内。')

    def login(self, token: str, *, launch=False) -> str | None:
        if not isinstance(token, str) or len(token) > 4096:
            return None
        with self.lock:
            if launch and self.ticket and hmac.compare_digest(self.ticket.encode(), token.encode()):
                self.ticket = None
                hashed = 'personal'
            elif not launch and self.config and self.principal(digest(token)):
                hashed = digest(token)
            else:
                return None
            now = time.monotonic()
            self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
            if len(self.sessions) >= 4096:
                self.sessions.pop(next(iter(self.sessions)))
            session = secrets.token_urlsafe(32)
            self.sessions[digest(session)] = (hashed, now + 24 * 3600)
            return session

    def session(self, session: str):
        with self.lock:
            entry = self.sessions.get(digest(session))
        return self.principal(entry[0]) if entry and entry[1] > time.monotonic() else None

    def logout(self, session: str):
        with self.lock:
            self.sessions.pop(digest(session), None)
