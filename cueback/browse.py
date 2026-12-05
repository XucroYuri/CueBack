"""Scope-bound catalog cursors and the HTTP browse response."""
import base64
import hmac
import json


def validate_options(library_ids, limit):
    if not isinstance(library_ids, (list, tuple)) or not all(isinstance(key, str) for key in library_ids):
        raise ValueError('请按 ID 列表指定片库。')
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('每页影片数量须为 1 至 200 之间的整数。')


def _signature(secret, library_ids, position):
    message = json.dumps([1, sorted(set(library_ids)), position], separators=(',', ':')).encode('ascii')
    return hmac.digest(secret, message, 'sha256').hex()


def next_cursor(secret, library_ids, last):
    key = json.dumps([last['title'], last['asset_id']], ensure_ascii=False, separators=(',', ':'))
    position = base64.urlsafe_b64encode(key.encode('utf-8')).decode('ascii')
    return position + '.' + _signature(secret, library_ids, position)


def cursor_position(secret, library_ids, cursor):
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor.isascii() or len(cursor) > 8192:
        raise ValueError('浏览游标无效。')
    position, separator, signature = cursor.partition('.')
    if not separator or not hmac.compare_digest(_signature(secret, library_ids, position), signature):
        raise ValueError('浏览游标与当前片库范围不匹配。')
    # Only a position issued by this catalog in the effective authorized scope reaches SQL.
    return json.loads(base64.urlsafe_b64decode(position))


def browse_page(handler, user):
    request = handler.body(unique_keys=True)
    if request.keys() - {'library_ids', 'limit', 'cursor'}:
        raise ValueError('浏览参数无效。')
    ids, limit = request.get('library_ids', []), request.get('limit', 60)
    validate_options(ids, limit)
    requested = set(ids)

    def scope_for(principal):
        allowed = {row['id'] for row in handler.allowed_libraries(principal)}
        return sorted(allowed & requested if requested else allowed)

    scope = scope_for(user)
    clips, cursor = handler.app.catalog.browse(scope, limit, request.get('cursor'))
    current = handler.principal()
    if user.account_id != current.account_id or scope_for(current) != scope:
        raise PermissionError()
    return handler.reply(200, {'results': [handler.result(clip) for clip in clips], 'next_cursor': cursor})
