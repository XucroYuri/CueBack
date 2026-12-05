from __future__ import annotations

import ctypes
from contextlib import closing, contextmanager
from http.client import HTTPConnection, IncompleteRead
from http.cookiejar import CookieJar
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
import json
from random import Random
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from cueback import catalog, media
from cueback.access import digest
from cueback.server import Application, Server, byte_range


def windows_short_path(path):
    if os.name != 'nt':
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if not length or length >= len(buffer):
        return None
    short = Path(buffer.value)
    return short if os.path.normcase(str(short)) != os.path.normcase(str(path)) else None


class LocalServerTest(unittest.TestCase):
    def req(self,route,method='GET',body=None,headers=None,client=None):
        data=json.dumps(body).encode() if body is not None else None
        hdr={'Content-Type':'application/json'} if data else {}
        hdr.update(headers or {})
        return (client or self.client).open(Request(self.url+route,data=data,method=method,headers=hdr),timeout=15)


class ServerTests(LocalServerTest):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.media=self.root/'library'; self.media.mkdir()
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=24:duration=5',
                        '-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=5',
                        '-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(self.media/'scene.mp4')],check=True)
        (self.media/'scene.srt').write_text('1\n00:00:01,000 --> 00:00:03,000\n窗边的两人慢慢靠近\n',encoding='utf-8')
        self.app=Application(self.root/'data')
        self.server=Server(('127.0.0.1',0),self.app)
        self.thread=Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=self.server.public_url
        self.client=build_opener(HTTPCookieProcessor(CookieJar()))
        self.client.open(self.url+'/launch?'+urlencode({'ticket':self.app.access.ticket})).read()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.app.close();self.tmp.cleanup()

    def test_launch_is_one_use_and_host_and_origin_are_checked(self):
        self.assertEqual(self.req('/api/capabilities').status,200)
        with self.assertRaises(HTTPError) as personal_browse:
            self.req('/api/library-folders', 'POST', {})
        self.assertEqual(personal_browse.exception.code, 403)
        personal_browse.exception.close()
        with self.assertRaises(HTTPError) as raised:
            self.req('/api/libraries',client=build_opener())
        self.assertEqual(raised.exception.code,401); raised.exception.close()
        with self.assertRaises(HTTPError) as raised:
            self.req('/api/libraries','POST',{'path':str(self.media)},{'Origin':'http://evil.test'})
        self.assertEqual(raised.exception.code,403); raised.exception.close()
        with self.assertRaises(HTTPError) as raised:
            self.req('/api/capabilities',headers={'Host':'evil.test'})
        self.assertEqual(raised.exception.code,403); raised.exception.close()

    def test_rejects_parent_path_and_symlink_library(self):
        with self.assertRaises(HTTPError) as raised:
            self.req('/api/libraries','POST',{'path':str(self.media/'..'/'library')})
        self.assertEqual(raised.exception.code,400); raised.exception.close()
        link=self.root/'link';link.symlink_to(self.media, target_is_directory=True)
        if not link.is_symlink():
            self.skipTest('symlinks are unavailable')
        with self.assertRaises(HTTPError) as raised:
            self.req('/api/libraries','POST',{'path':str(link)})
        self.assertEqual(raised.exception.code,400); raised.exception.close()

    @unittest.skipUnless(os.name == 'nt', 'requires native Windows path handling')
    def test_windows_short_alias_library_is_accepted(self):
        long=self.root/'Long Windows Library Name 123';long.mkdir()
        short=windows_short_path(long)
        if short is None:
            self.skipTest('8.3 aliases are disabled on this volume')
        response=self.req('/api/libraries','POST',{'path':str(short)})
        self.assertEqual(response.status,201)
        library=json.load(response)['library']
        self.assertEqual(Path(library['path']),long.resolve())

    def test_real_video_search_preview_range_and_continuation(self):
        library=json.load(self.req('/api/libraries','POST',{'path':str(self.media)}))['library']
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            info=json.load(self.req('/api/libraries'))['libraries'][0]
            if info['status']!='scanning': break
            time.sleep(.05)
        self.assertEqual(info['status'],'ready',info)
        results=json.load(self.req('/api/search','POST',{'query':'慢慢靠近','library_ids':[library['id']]}))['results']
        self.assertTrue(results,results);clip=results[0];self.assertGreater(clip['end_ms'],clip['start_ms'])
        endpoint='/api/clips/'+clip['id']+'/prepare'
        while time.monotonic()<deadline:
            ready=json.load(self.req(endpoint,'POST',{}))
            if ready['state']!='preparing':break
            time.sleep(.1)
        self.assertEqual(ready['state'],'ready',ready)
        self.assertEqual(json.load(self.req(endpoint,'POST'))['state'],'ready')
        poster=self.req(clip['poster_url']).read()
        self.assertTrue(poster.startswith(b'\xff\xd8'),poster[:16])
        response=self.req(clip['preview_url'],headers={'Range':'bytes=0-15'})
        self.assertEqual(response.status,206);self.assertEqual(len(response.read()),16)
        self.assertTrue(response.headers['Content-Range'].startswith('bytes 0-15/'))
        movie=self.req(clip['preview_url']).read();self.assertGreater(len(movie),200)
        preview=self.root/'preview.mp4';preview.write_bytes(movie)
        v=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','json',str(preview)]))
        self.assertAlmostEqual(float(v['format']['duration']),(clip['end_ms']-clip['play_start_ms'])/1000,delta=.15)
        self.assertIsNotNone(clip['continue_url'])
        response=self.req(clip['continue_url']);self.assertEqual(response.headers['Content-Type'],'video/mp4');self.assertGreater(len(response.read(256)),100);response.close()
        manual = json.load(self.req('/api/clips/'+clip['id']+'/trim','POST',{'start_ms':1250,'end_ms':2500}))['clip']
        self.req('/api/favorites','POST',{'id':manual['id'],'saved':True}).read()
        self.assertIn(manual['id'],json.load(self.req('/api/favorites'))['ids'])
        saved = json.load(self.req('/api/favorites/clips'))
        self.assertEqual([item['id'] for item in saved['results']], [manual['id']])
        self.assertEqual(saved['unavailable'], 0)
        self.assertEqual(saved['results'][0]['play_start_ms'], 1250)
        with (self.media / 'scene.mp4').open('ab') as stream:
            stream.write(b'changed')
        saved = json.load(self.req('/api/favorites/clips'))
        self.assertEqual(saved['results'], [])
        self.assertEqual(saved['unavailable'], 1)

    def test_buffered_range_interruption_delivers_exactly_the_read_prefix(self):
        source = Path(catalog.__file__).with_name('web') / 'app.js'
        data = source.read_bytes()
        open_file = Path.open
        start, stop = 11, 19
        handler = self.server.RequestHandlerClass

        def open_interrupted(path, *args, **kwargs):
            stream = open_file(path, *args, **kwargs)
            if path == source:
                original_read = stream.read

                def read(count):
                    available = start + prefix - stream.tell()
                    if available > 0:
                        return original_read(min(count, available))
                    if eof:
                        return b''
                    raise FileNotFoundError('fixture read interrupted')

                stream.read = read
            return stream

        with patch.object(handler, 'protocol_version', 'HTTP/1.1'):
            for eof in (False, True):
                for prefix in range(stop - start):
                    with self.subTest(eof=eof, prefix=prefix), patch.object(Path, 'open', open_interrupted), \
                         closing(HTTPConnection(*self.server.server_address[:2], timeout=2)) as connection:
                        connection.request('GET', '/app.js', headers={'Range': f'bytes={start}-{stop-1}'})
                        with closing(connection.getresponse()) as response:
                            self.assertEqual((response.status, response.length), (206, stop - start))
                            with self.assertRaises(IncompleteRead) as interrupted:
                                response.read()
                            self.assertEqual(interrupted.exception.partial, data[start:start + prefix])

    def test_error_before_headers_are_flushed_replaces_staged_response_on_keepalive(self):
        handler = self.server.RequestHandlerClass
        send_header = handler.send_header

        def interrupt_headers(request, name, value):
            if name == 'Accept-Ranges':
                raise ValueError('fixture header interrupted')
            send_header(request, name, value)

        with patch.object(handler, 'protocol_version', 'HTTP/1.1'), \
             closing(HTTPConnection(*self.server.server_address[:2], timeout=2)) as connection:
            connection.request('HEAD', '/app.js')
            with closing(connection.getresponse()) as first:
                self.assertEqual((first.status, first.read()), (200, b''))
            original_socket = connection.sock
            with patch.object(handler, 'send_header', interrupt_headers):
                connection.request('GET', '/app.js', headers={'Range': 'bytes=0-7'})
                with closing(connection.getresponse()) as response:
                    self.assertEqual(response.status, 400)
                    self.assertEqual(len(response.headers.get_all('Content-Length')), 1)
                    self.assertEqual(json.load(response), {'error': '请求参数无效。'})
            connection.request('GET', '/app.js', headers={'Range': 'bytes=0-7'})
            with closing(connection.getresponse()) as final:
                self.assertEqual((final.status, len(final.read())), (206, 8))
            self.assertIsNotNone(original_socket)
            self.assertIs(connection.sock, original_socket)

    @unittest.skipUnless(hasattr(os, 'sendfile'), 'requires socket file transfer support')
    def test_large_source_ranges_use_the_verified_open_file(self):
        fixture = self.media.resolve() / 'large.mp4'
        data = Random(82).randbytes(5 * 1024**2 + 91)
        fixture.write_bytes(data)
        store = self.app.catalog
        library = store.add_library(str(self.media))['id']
        with patch.object(catalog, '_duration_ms', return_value=1000):
            store.scan(library)
        clip = next(item for item in store.search('', [library], 10) if item['title'] == 'large')
        route = f'/api/clips/{clip["id"]}/source'
        with closing(self.req(route, 'HEAD')) as response:
            tag = response.headers['ETag']

        send = socket.socket.sendfile
        calls = []

        def record(connection, stream, *, offset, count):
            self.assertEqual(Path(stream.name), fixture)
            calls.append((offset, count))
            return send(connection, stream, offset=offset, count=count)

        suffix = 4 * 1024**2
        cases = (
            ('GET', {}, 0, len(data), False, True),
            ('GET', {'Range': 'bytes=79-'}, 79, len(data), True, True),
            ('GET', {'Range': f'bytes=-{suffix}', 'If-Range': tag}, len(data)-suffix, len(data), True, True),
            ('GET', {'Range': 'bytes=7-26'}, 7, 27, True, False),
            ('GET', {'Range': 'bytes=7-26', 'If-Range': '"old"'}, 0, len(data), False, True),
            ('HEAD', {'Range': 'bytes=79-'}, 79, len(data), True, False),
        )
        with patch.object(socket.socket, 'sendfile', record):
            for method, headers, start, stop, partial, direct in cases:
                with self.subTest(method=method, headers=headers):
                    calls.clear()
                    with closing(self.req(route, method, headers=headers)) as response:
                        self.assertEqual(response.status, 206 if partial else 200)
                        self.assertEqual(response.headers['ETag'], tag)
                        self.assertEqual(int(response.headers['Content-Length']), stop-start)
                        self.assertEqual(response.headers.get('Content-Range'),
                                         f'bytes {start}-{stop-1}/{len(data)}' if partial else None)
                        self.assertEqual(response.read(), data[start:stop] if method == 'GET' else b'')
                    self.assertEqual(calls, [(start, stop-start)] if direct else [])

        def interrupt(connection, stream, *, offset, count):
            self.assertEqual(send(connection, stream, offset=offset, count=128), 128)
            raise OSError('fixture transfer interruption')

        with patch.object(socket.socket, 'sendfile', interrupt), closing(self.req(route)) as response:
            with self.assertRaises(IncompleteRead) as interrupted:
                response.read()
            self.assertEqual(interrupted.exception.partial, data[:128])

        parked = fixture.with_name('opened-fixture.mp4')
        self.assertEqual(fixture.resolve(strict=True), fixture)
        self.assertEqual(parked.resolve(), parked)
        self.assertFalse(parked.exists())

        def replace_path(connection, stream, *, offset, count):
            fixture.rename(parked)
            fixture.write_bytes(b'another file')
            return record(connection, stream, offset=offset, count=count)

        with patch.object(socket.socket, 'sendfile', replace_path), closing(self.req(route)) as response:
            self.assertEqual(response.read(), data)
        with self.assertRaises(HTTPError) as stale:
            self.req(route)
        self.assertEqual(stale.exception.code, 404)
        stale.exception.close()

    def test_continuation_retries_only_before_output(self):
        original = self.media / 'tail.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-stream_loop', '1',
                        '-i', str(self.media / 'scene.mp4'), '-c', 'copy', str(original)], check=True, timeout=15)
        store = self.app.catalog
        library = store.add_library(str(self.media))['id']
        store.scan(library)
        source = next(clip for clip in store.search('', [library], 5) if clip['title'] == 'tail')
        trimmed = store.create_manual_clip(source['id'], 1000, 7100)
        route = f'/api/clips/{trimmed["id"]}/continue'
        self.app.streams = BoundedSemaphore(1)

        def receive():
            try:
                with closing(self.req(route)) as response:
                    return response.status, response.read()
            except HTTPError as error:
                with closing(error):
                    return error.code, error.read()

        with patch.object(media, '_seek_preroll', return_value=None):
            status, expected = receive()
        self.assertEqual(status, 200)
        self.assertIn(b'ftyp', expected[:32])

        spawn, stop, preroll = subprocess.Popen, media._stop_continuation, media._seek_preroll
        initial_bytes = b'fixture output before the child fails'

        def interrupted_blocks(clip):
            yield initial_bytes
            raise FileNotFoundError('fixture stream interrupted')

        with patch('cueback.server.continuation_blocks', interrupted_blocks):
            self.assertEqual(receive(), (200, initial_bytes))
        self.assertTrue(self.app.streams.acquire(timeout=1))
        self.app.streams.release()
        cases = (
            ('retry', 200, [True, False], expected),
            ('both empty', 500, [True, False], None),
            ('conservative empty', 500, [False], None),
            ('already streaming', 200, [True], initial_bytes),
            ('changed source', 404, [True], None),
        )
        for scenario, code, expected_attempts, payload in cases:
            with self.subTest(scenario=scenario):
                attempts, children = [], []

                def launch(command, **options):
                    if command[-1] != 'pipe:1':
                        return spawn(command, **options)
                    fast = '-noaccurate_seek' in command
                    attempts.append(fast)
                    if fast or scenario in ('both empty', 'conservative empty'):
                        data = initial_bytes if scenario == 'already streaming' else b''
                        command = [sys.executable, '-B', '-c',
                                   f'import sys; sys.stdout.buffer.write({data!r}); sys.exit(77)']
                    proc = spawn(command, **options)
                    children.append(proc)
                    return proc

                def retire(proc):
                    stop(proc)
                    if scenario == 'changed source':
                        with original.open('ab') as stream:
                            stream.write(b'new source version')

                seek = (lambda *args: None) if scenario == 'conservative empty' else preroll
                with patch.object(media.subprocess, 'Popen', side_effect=launch), \
                     patch.object(media, '_seek_preroll', side_effect=seek), \
                     patch.object(media, '_stop_continuation', side_effect=retire):
                    status, body = receive()
                self.assertEqual((status, attempts), (code, expected_attempts))
                if payload is not None:
                    self.assertEqual(body, payload)
                else:
                    self.assertIn('error', json.loads(body))
                self.assertTrue(all(proc.returncode is not None and proc.stdout.closed for proc in children))
                self.assertTrue(self.app.streams.acquire(timeout=1))
                self.app.streams.release()

    def test_team_user_only_sees_granted_library_and_revocation(self):
        second=self.root/'second';second.mkdir()
        one=self.app.catalog.add_library(str(self.media));two=self.app.catalog.add_library(str(second))
        self.app.catalog.scan(one['id']);self.app.catalog.scan(two['id'])
        config=self.root/'team.json';token='a-secure-test-token'
        other_token = 'another-team-user'
        config.write_text(json.dumps({'roots':[str(self.root)],'users':[{'name':'writer','token_sha256':digest(token),'libraries':[one['id']]}, {'name':'reader','token_sha256':digest(other_token),'libraries':[one['id']]}]}))
        self.app.access.config=config
        team=build_opener(HTTPCookieProcessor(CookieJar()))
        self.req('/api/session','POST',{'token':token},client=team).read()
        libraries=json.load(self.req('/api/libraries',client=team))['libraries']
        self.assertEqual([row['id'] for row in libraries],[one['id']]);self.assertNotIn('path',libraries[0])
        results=json.load(self.req('/api/search','POST',{'query':'','library_ids':[one['id']]},client=team))['results']
        self.assertTrue(results)
        self.req('/api/favorites','POST',{'id':results[0]['id'],'saved':True},client=team).read()
        self.assertEqual(len(json.load(self.req('/api/favorites/clips',client=team))['results']),1)
        reader = build_opener(HTTPCookieProcessor(CookieJar()))
        self.req('/api/session','POST',{'token':other_token},client=reader).read()
        self.assertEqual(json.load(self.req('/api/favorites/clips',client=reader)),{'results':[],'unavailable':0})
        config.write_text(json.dumps({'roots':[str(second)],'users':[{'name':'writer','token_sha256':digest(token),'libraries':[one['id']]}]}))
        self.assertEqual(json.load(self.req('/api/libraries',client=team))['libraries'],[])
        self.assertEqual(json.load(self.req('/api/favorites/clips',client=team)),{'results':[],'unavailable':0})
        with self.assertRaises(HTTPError) as root_revoked:
            self.req(results[0]['source_url'],client=team)
        self.assertEqual(root_revoked.exception.code,404);root_revoked.exception.close()
        config.write_text(json.dumps({'roots':[str(self.root)],'users':[]}))
        with self.assertRaises(HTTPError) as raised:
            self.req(results[0]['source_url'],client=team)
        self.assertEqual(raised.exception.code,401); raised.exception.close()


class TeamDirectoryTests(LocalServerTest):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / '媒体'
        self.media.mkdir()
        self.child = self.media / '正片'
        self.child.mkdir()
        (self.child / '更深一层').mkdir()
        self.outside = self.root / '外部'
        self.outside.mkdir()
        self.config = self.root / 'team.json'
        self.users = [
            {'name': 'admin', 'libraries': ['*'], 'manage': True},
            {'name': 'viewer', 'libraries': []},
            {'name': 'scoped', 'libraries': [], 'manage': True},
            {'name': 'wildcard', 'libraries': ['*']},
        ]
        for user in self.users:
            user['token_sha256'] = digest(user['name'])
        self.configure(self.media)
        self.app = Application(self.root / 'data', self.config)
        self.server = Server(('127.0.0.1', 0), self.app)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = self.server.public_url

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.app.close()

    def configure(self, *roots):
        self.config.write_text(json.dumps({'roots': [str(root) for root in roots], 'users': self.users}), encoding='utf-8')

    def team_req(self, route, method='GET', body=None, role='admin', headers=None):
        return self.req(route, method, body, {'Authorization': 'Bearer ' + role, **(headers or {})}, build_opener())

    def folders(self, body=None):
        with self.team_req('/api/library-folders', 'POST', body or {}) as response:
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            return json.load(response)

    def forbidden(self, status, method, route, body=None, role='admin', headers=None):
        with self.assertRaises(HTTPError) as caught:
            self.team_req(route, method, body, role, headers)
        with caught.exception as response:
            self.assertEqual(response.code, status)
            self.assertNotIn(str(self.media), response.read().decode())

    def test_team_creation_capability_and_scoped_scan(self):
        endpoint = '/api/library-folders'
        self.forbidden(401, 'POST', endpoint, {}, 'invalid')
        self.forbidden(403, 'POST', endpoint, {}, headers={'Origin': 'https://example.test'})
        for role in ('viewer', 'scoped', 'wildcard'):
            with self.team_req('/api/capabilities', role=role) as response:
                caps = json.load(response)
            self.assertFalse(caps['can_manage'])
            self.assertEqual(caps['can_scan'], role == 'scoped')
            self.forbidden(403, 'POST', endpoint, {}, role)
            self.forbidden(403, 'POST', '/api/libraries', {'path': str(self.child)}, role)
        with self.team_req('/api/capabilities') as response:
            self.assertTrue(json.load(response)['can_manage'])
        root = self.folders()['folders'][0]
        self.assertEqual(root['path'], str(self.media))
        children = self.folders({'folder': root})['folders']
        self.assertEqual([folder['name'] for folder in children], ['正片'])
        with self.team_req('/api/libraries', 'POST', {'folder': children[0]}) as response:
            self.assertEqual(response.status, 201)
            library = json.load(response)['library']
        self.assertNotIn('path', library)
        self.users[2]['libraries'] = [library['id']]
        self.configure(self.media)
        with self.team_req('/api/libraries', role='scoped') as response:
            self.assertEqual([row['id'] for row in json.load(response)['libraries']], [library['id']])
        scan = '/api/libraries/' + library['id'] + '/scan'
        with self.team_req(scan, 'POST', role='scoped') as response:
            self.assertEqual(response.status, 202)
        self.forbidden(403, 'POST', scan, role='viewer')
        with self.team_req('/api/libraries', 'POST', {'path': str(self.child / '更深一层')}) as response:
            self.assertEqual(response.status, 201)

    def test_browse_bounds_and_exact_child_lookup(self):
        for index in range(61):
            (self.media / f'folder-{index:03}').mkdir()
        (self.media / '普通文件').write_text('本地测试', encoding='utf-8')
        root = self.folders()['folders'][0]
        page = self.folders({'folder': root})
        self.assertTrue(page['truncated'])
        names = {folder['name'] for folder in page['folders']}
        self.assertEqual(len(names), self.app.directories.page_size)
        self.assertNotIn('普通文件', names)
        self.assertNotIn('更深一层', names)
        omitted = next(name for name in (f'folder-{index:03}' for index in range(61)) if name not in names)
        found = self.folders({'folder': root, 'child': omitted})
        self.assertEqual(found['current']['name'], omitted)
        self.assertEqual(found['folders'], [])
        self.assertEqual(self.folders({'offset': self.app.directories.page_size})['folders'], [])
        for name in ('..', '../外部', '正片/更深一层', str(self.outside), '正片\\更深一层', 'a\0b'):
            self.forbidden(400, 'POST', '/api/library-folders', {'folder': root, 'child': name})
        self.forbidden(403, 'POST', '/api/library-folders', {'folder': {**root, 'path': str(self.outside)}})
        self.forbidden(409, 'POST', '/api/library-folders', {'folder': root, 'child': '已删除'})
        self.forbidden(409, 'POST', '/api/library-folders', {'folder': root, 'child': '普通文件'})

    def test_stale_folder_and_replaced_root_fail_closed(self):
        endpoint = '/api/library-folders'
        root = self.folders()['folders'][0]
        folder = self.folders({'folder': root})['folders'][0]
        self.child.rename(self.media / '旧正片')
        self.child.mkdir()
        self.forbidden(409, 'POST', endpoint, {'folder': folder})
        self.forbidden(409, 'POST', '/api/libraries', {'folder': folder})
        good = self.folders()['folders'][0]
        self.media.rename(self.root / '旧媒体')
        self.media.mkdir()
        (self.media / '替代内容').mkdir()
        self.assertEqual(self.folders()['folders'], [])
        self.assertEqual(self.folders()['unavailable'], 1)
        self.forbidden(409, 'POST', endpoint, {'folder': good})
        self.forbidden(409, 'POST', '/api/libraries', {'path': str(self.media / '替代内容')})
        self.configure(self.outside)
        self.forbidden(403, 'POST', endpoint, {'folder': good})

    def test_symlink_in_root_or_child_never_enters(self):
        link = self.media / '入口'
        try:
            link.symlink_to(self.outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlinks unavailable: {exc}')
        root = self.folders()['folders'][0]
        self.assertEqual([row['name'] for row in self.folders({'folder': root})['folders']], ['正片'])
        self.forbidden(409, 'POST', '/api/library-folders', {'folder': root, 'child': link.name})
        self.forbidden(409, 'POST', '/api/libraries', {'path': str(link)})
        self.configure(link)
        self.assertEqual(self.folders()['folders'], [])

    def test_swap_while_enumerating_discards_the_page(self):
        root = self.folders()['folders'][0]
        original = self.app.directories.list_children

        def change_path(path, directory, roots):
            if os.name == 'nt':
                self.assertRaises(OSError, self.media.rename, self.root / '旧媒体')
                return original(path, directory, roots)
            self.media.rename(self.root / '旧媒体')
            self.media.mkdir()
            (self.media / '替代内容').mkdir()
            return original(path, directory, roots)

        with patch.object(self.app.directories, 'list_children', side_effect=change_path):
            if os.name == 'nt':
                self.assertEqual([row['name'] for row in self.folders({'folder': root})['folders']], ['正片'])
            else:
                self.forbidden(409, 'POST', '/api/library-folders', {'folder': root})

    @unittest.skipIf(os.name == 'nt', 'Windows holds rename-blocking handles throughout directory registration')
    def test_directory_swap_during_registration_rolls_back(self):
        root = self.folders()['folders'][0]
        folder = self.folders({'folder': root})['folders'][0]
        original = self.app.directories.checked

        @contextmanager
        def swap_before_final_check(path, key=None):
            with original(path, key) as opened:
                yield opened
                self.child.rename(self.media / '旧正片')
                self.child.mkdir()

        with patch.object(self.app.directories, 'checked', swap_before_final_check):
            self.forbidden(409, 'POST', '/api/libraries', {'folder': folder})
        self.assertEqual(self.app.catalog.libraries(), [])
        self.assertFalse(self.app.queued)

    def test_switching_session_retires_the_previous_cookie(self):
        cookies = CookieJar()
        browser = build_opener(HTTPCookieProcessor(cookies))
        with self.req('/api/session', 'POST', {'token': 'admin'}, client=browser):
            pass
        old_cookie = next(iter(cookies))
        with self.req('/api/session', 'POST', {'token': 'viewer'}, client=browser):
            pass
        with self.req('/api/capabilities', client=browser) as response:
            self.assertFalse(json.load(response)['can_manage'])
        with self.assertRaises(HTTPError) as retired:
            self.req('/api/library-folders', 'POST', {}, headers={'Cookie': f'{old_cookie.name}={old_cookie.value}'}, client=build_opener())
        with retired.exception as response:
            self.assertEqual(response.status, 401)

    def test_directory_result_withheld_on_role_revocation(self):
        root = self.folders()['folders'][0]
        original = self.app.directories.list_children

        def revoke(path, directory, roots):
            page = original(path, directory, roots)
            self.users[0]['manage'] = False
            self.configure(self.media)
            return page

        with patch.object(self.app.directories, 'list_children', side_effect=revoke):
            self.forbidden(403, 'POST', '/api/library-folders', {'folder': root})

    def test_scan_failure_is_reported_and_retry_recovers(self):
        entered, proceed = Event(), Event()

        def fail_scan(library_id, **kwargs):
            entered.set()
            if not proceed.wait(10):
                raise RuntimeError('test timed out')
            raise RuntimeError('local test scan failure')

        def read_status():
            with self.team_req('/api/libraries') as response:
                return json.load(response)['libraries'][0]['status']

        def wait_status(expected):
            deadline = time.monotonic() + 5
            while (status := read_status()) != expected and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertEqual(status, expected)

        with patch.object(self.app.catalog, 'scan', side_effect=fail_scan):
            try:
                with self.team_req('/api/libraries', 'POST', {'path': str(self.child)}) as response:
                    library = json.load(response)['library']
                self.assertTrue(entered.wait(5))
                self.assertEqual(read_status(), 'scanning')
            finally:
                proceed.set()
            wait_status('error')
        with self.team_req(f"/api/libraries/{library['id']}/scan", 'POST') as response:
            self.assertEqual(response.status, 202)
        wait_status('ready')


class RangeTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(byte_range('bytes=0-15',100),(0,16,True))
        self.assertEqual(byte_range('bytes=-3',100),(97,100,True))
        self.assertEqual(byte_range('bytes=98-',100),(98,100,True))
        for invalid in ('bytes=100-','bytes=1-0','bytes=0-1,2-3','bytes=-0'):
            with self.assertRaises(ValueError):byte_range(invalid,100)


if __name__=='__main__': unittest.main()
