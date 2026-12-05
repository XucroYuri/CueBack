"""Team account endpoints for Handler. Call login before, and dispatch after, authentication."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import re
import secrets
import time

from .accounts import AccountError, checked_name, hash_password, summary, verify_password


_TEAM_ACTION = re.compile(r'/api/team/accounts/([A-Za-z0-9_]+)/(?P<action>reset|disable|enable)')
_REVOKE = re.compile(r'/api/account/keys/([A-Za-z0-9_]+)/revoke')
_CLIP_READ = re.compile(r'/api/clips/[\w-]+(?:/(?:poster|preview))?')
_PREPARE = re.compile(r'/api/clips/[\w-]+/prepare')


def _fields(body, required=(), optional=()):
    if not set(required).issubset(body) or set(body).difference(required, optional):
        raise ValueError('请求字段无效。')


def _method(handler, *allowed):
    if handler.command not in allowed:
        raise AccountError(405, '请求方法无效。')


@contextmanager
def _login_slot(handler, identity):
    if not handler.app.login_slots.acquire(blocking=False):
        raise AccountError(429, '登录请求过多，请稍后重试。')
    try:
        handler.app.access.attempts.check(identity)
        yield
    finally:
        handler.app.login_slots.release()


def _bad_login(handler, identity):
    handler.app.access.attempts.failed(identity)
    time.sleep(0.25)
    raise AccountError(401, '连接凭证无效。')


def login(handler):
    """Handle POST /api/session after Handler's same-origin and host checks."""
    access = handler.app.access
    try:
        body = handler.body(unique_keys=True)
        is_token = set(body) == {'token'}
        if not is_token:
            _fields(body, ('name', 'password'))
        identity = ('token', handler.client_address[0]) if is_token else ('password', str(body['name'])[:64])
        with _login_slot(handler, identity):
            session = access.login(body['token']) if is_token else access.login_password(body['name'], body['password'])
            if not session:
                _bad_login(handler, identity)
        access.logout(handler.session_key())
        handler.reply(200, {'ok': True}, handler.session_header(session))
    except AccountError as exc:
        handler.reply(exc.status, {'error': str(exc)})


def _key_allowed(method, route):
    if method in ('GET', 'HEAD'):
        return (route in ('/api/capabilities', '/api/libraries', '/api/favorites', '/api/favorites/clips')
                or _CLIP_READ.fullmatch(route) is not None)
    return method == 'POST' and (route in ('/api/search', '/api/browse') or _PREPARE.fullmatch(route) is not None)


def _authorize(user, admin):
    if user.source == 'personal' or user.auth_kind == 'key':
        raise PermissionError()
    if admin and not (user.manage and '*' in user.libraries):
        raise PermissionError()


@contextmanager
def _transaction(handler, user, *, admin=False, write=False):
    access = handler.app.access
    _authorize(user, admin)

    def recheck(settings):
        current = handler.principal(settings)
        if (current.account_id, current.auth_kind, current.generation) != (user.account_id, user.auth_kind, user.generation):
            raise AccountError(401, '连接凭证已失效。')
        _authorize(current, admin)

    with access.accounts.transaction(access.settings, write=write) as (db, settings):
        recheck(settings)
        yield db, settings['users']
        # The file, the session and the on-disk credential can change independently.
        latest = access.settings()
        recheck(latest)
        if latest != settings:
            raise AccountError(409, '团队权限已更新，请重试。')


def _row(users, account_id):
    for row in users:
        if row['id'] == account_id:
            return row
    raise KeyError()


def _password_for_admin(body):
    temporary = secrets.token_urlsafe(18) if 'password' not in body else None
    return hash_password(temporary if temporary is not None else body['password']), temporary


def _team(handler, user, action=None, target=None):
    store = handler.app.access.accounts
    _method(handler, *(('POST',) if action else ('GET', 'POST')))
    write = handler.command == 'POST'
    encoded, temporary, name = None, None, None
    if write:
        body = handler.body(unique_keys=True)
        if action is None:
            _fields(body, ('name',), ('password',))
            name = checked_name(body['name'])
            encoded, temporary = _password_for_admin(body)
        elif action == 'reset':
            _fields(body, optional=('password',))
            encoded, temporary = _password_for_admin(body)
        else:
            _fields(body)
    with _transaction(handler, user, admin=True, write=write) as (db, users):
        if not write:
            result = {'accounts': [summary(row, store.state(db, row)) for row in users]}
        else:
            if action is None:
                if any(row['name'] == name for row in users):
                    raise AccountError(409, '用户名已存在。')
                row = store.create(db, name, encoded)
            else:
                row = _row(users, target)
                if row['source'] != 'local':
                    raise PermissionError()
                if action == 'reset':
                    store.change_password(db, target, encoded, reset=True)
                else:
                    store.set_enabled(db, target, action == 'enable')
            result = {'account': summary(row, store.state(db, row))}
            if temporary is not None:
                result['temporary_password'] = temporary
    handler.reply(201 if write and action is None else 200, result)


def _password(handler, user):
    _method(handler, 'POST')
    if user.auth_kind not in ('password', 'token_session'):
        raise PermissionError()
    access = handler.app.access
    store = access.accounts
    body = handler.body(unique_keys=True)
    _fields(body, ('password',), ('current_password',))
    identity = ('change', user.account_id)
    with _login_slot(handler, identity):
        # A legacy token already proves ownership. Password sessions must verify the current password.
        if user.auth_kind == 'password' or 'current_password' in body:
            with _transaction(handler, user) as (db, users):
                state = store.state(db, _row(users, user.account_id))
            if not verify_password(body.get('current_password'), state.password_hash):
                _bad_login(handler, identity)
        encoded = hash_password(body['password'])
        with _transaction(handler, user, write=True) as (db, users):
            row = _row(users, user.account_id)
            store.change_password(db, user.account_id, encoded, reset=False)
            state = store.state(db, row)
    # Bind the new cookie to the exact committed generation, even if another request already reset it.
    access.logout(handler.session_key())
    session = access.new_session(replace(user, auth_kind='password', generation=state.generation))
    handler.reply(200, {'account': summary(row, state)}, handler.session_header(session))


def _keys(handler, user, key_id=None):
    store = handler.app.access.accounts
    _method(handler, *(('POST',) if key_id else ('GET', 'POST')))
    write = handler.command == 'POST'
    if write:
        body = handler.body(unique_keys=True)
        _fields(body, () if key_id else ('name',))
    status = 200
    with _transaction(handler, user, write=write) as (db, _):
        if key_id:
            store.revoke_key(db, user.account_id, key_id)
            result = {'ok': True}
        elif write:
            result = store.issue_key(db, user.account_id, checked_name(body['name']))
            status = 201
        else:
            result = {'keys': store.list_keys(db, user.account_id)}
    handler.reply(status, result)


def dispatch(handler, route, user) -> bool:
    """Enforce the API key allowlist and serve account routes. True means a reply was sent."""
    if user.auth_kind == 'key' and not _key_allowed(handler.command, route):
        raise PermissionError()
    team = route == '/api/team/accounts' or route.startswith('/api/team/accounts/')
    if not team and route != '/api/account' and not route.startswith('/api/account/'):
        return False
    if handler.app.access.accounts is None:
        raise PermissionError()
    try:
        _authorize(user, team)
        action = _TEAM_ACTION.fullmatch(route)
        revoke = _REVOKE.fullmatch(route)
        if team and route == '/api/team/accounts':
            _team(handler, user)
        elif action:
            _team(handler, user, action=action['action'], target=action[1])
        elif route == '/api/account':
            _method(handler, 'GET')
            with _transaction(handler, user) as (db, users):
                row = _row(users, user.account_id)
                account = summary(row, handler.app.access.accounts.state(db, row))
            handler.reply(200, {'account': account})
        elif route == '/api/account/password':
            _password(handler, user)
        elif route == '/api/account/keys' or revoke:
            _keys(handler, user, revoke[1] if revoke else None)
        else:
            raise KeyError()
    except AccountError as exc:
        handler.reply(exc.status, {'error': str(exc)})
    return True
