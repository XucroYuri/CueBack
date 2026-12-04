"""Persistent, opt-in library grants for the team workbench."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3


class StaleGrants(Exception):
    pass


def _fingerprint(value):
    canonical = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode('ascii')).hexdigest()


class WorkspaceGrants:
    def __init__(self, path: Path):
        self.path = path
        with closing(self._connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS grants (
                    name TEXT NOT NULL, credential TEXT NOT NULL, library TEXT NOT NULL, root_key TEXT NOT NULL,
                    PRIMARY KEY (name, credential, library)
                );
                CREATE INDEX IF NOT EXISTS grants_library ON grants(library);
                CREATE TABLE IF NOT EXISTS policy (
                    id INTEGER PRIMARY KEY CHECK (id = 1), signature TEXT NOT NULL, epoch TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revisions (library TEXT PRIMARY KEY, version INTEGER NOT NULL);
            ''')

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _reconcile(db, users):
        # Re-enabling an identity after an observed opt-out requires a fresh grant.
        fixed = {(row['name'], row['token_sha256']): set(row['libraries'])
                 for row in users if row.get('workspace_grants')}
        obsolete = []
        for name, credential, library in db.execute('SELECT name, credential, library FROM grants'):
            libraries = fixed.get((name, credential))
            if libraries is None or library in libraries or '*' in libraries:
                obsolete.append((name, credential, library))
        db.executemany('DELETE FROM grants WHERE name=? AND credential=? AND library=?', obsolete)

    @contextmanager
    def transaction(self, read_settings, *, write=False):
        with closing(self._connect()) as db, db:
            def snapshot(immediate):
                db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
                settings = read_settings()
                return settings, _fingerprint(settings), db.execute('SELECT signature FROM policy WHERE id=1').fetchone()

            settings, signature, prior = snapshot(write)
            if not write and prior != (signature,):
                # Another process may have changed either source while we waited for the writer.
                db.rollback()
                settings, signature, prior = snapshot(True)
            if prior != (signature,):
                self._reconcile(db, settings['users'])
                db.execute('INSERT OR REPLACE INTO policy VALUES (1, ?, ?)', (signature, secrets.token_hex(16)))
            yield db, settings

    @staticmethod
    def libraries(db, name, credential):
        return dict(db.execute('SELECT library, root_key FROM grants WHERE name=? AND credential=?', (name, credential)))

    @staticmethod
    def _revision(db, library, root_key):
        epoch, version = db.execute('''SELECT epoch, coalesce((SELECT version FROM revisions WHERE library=?), 0)
                                       FROM policy WHERE id=1''', (library,)).fetchone()
        return _fingerprint((library, root_key, epoch, version))

    def members(self, db, users, library, root_key, request=None, *, validate_only=False):
        revision = self._revision(db, library, root_key)
        members, editable = [], {}
        for row in users:
            name = row['name']
            fixed = library in row['libraries'] or '*' in row['libraries']
            mutable = not fixed and row.get('workspace_grants', False)
            members.append({'name': name, 'access': 'fixed' if fixed else 'none', 'editable': mutable})
            if mutable:
                editable[name] = row['token_sha256']

        if request is None:
            selected = {name for name, credential in db.execute('SELECT name, credential FROM grants WHERE library=? AND root_key=?',
                                                                (library, root_key)) if editable.get(name) == credential}
        else:
            if (set(request) != {'revision', 'granted'} or not isinstance(request['revision'], str)
                    or not request['revision'].strip() or not isinstance(request['granted'], list)
                    or not all(isinstance(name, str) and name for name in request['granted'])):
                raise ValueError('成员访问参数无效。')
            if request['revision'] != revision:
                raise StaleGrants()
            selected = set(request['granted'])
            if len(selected) != len(request['granted']) or not selected.issubset(editable):
                raise ValueError('只能提交不重复的可编辑成员。')
            if not validate_only:
                db.execute('DELETE FROM grants WHERE library=?', (library,))
                db.executemany('INSERT INTO grants(name, credential, library, root_key) VALUES (?, ?, ?, ?)',
                               ((name, editable[name], library, root_key) for name in selected))
                db.execute('''INSERT INTO revisions VALUES (?, 1) ON CONFLICT(library)
                              DO UPDATE SET version=version+1''', (library,))
                revision = self._revision(db, library, root_key)

        for member in members:
            if member['name'] in selected:
                member['access'] = 'granted'
        return {'revision': revision, 'members': members}
