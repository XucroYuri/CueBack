from __future__ import annotations

import ctypes
from http.cookiejar import CookieJar
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
import json
import subprocess
import time
import unittest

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


class ServerTests(unittest.TestCase):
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

    def req(self,route,method='GET',body=None,headers=None,client=None):
        data=json.dumps(body).encode() if body is not None else None
        hdr={'Content-Type':'application/json'} if data else {}
        hdr.update(headers or {})
        return (client or self.client).open(Request(self.url+route,data=data,method=method,headers=hdr),timeout=15)

    def test_launch_is_one_use_and_host_and_origin_are_checked(self):
        self.assertEqual(self.req('/api/capabilities').status,200)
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


class RangeTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(byte_range('bytes=0-15',100),(0,16,True))
        self.assertEqual(byte_range('bytes=-3',100),(97,100,True))
        self.assertEqual(byte_range('bytes=98-',100),(98,100,True))
        for invalid in ('bytes=100-','bytes=1-0','bytes=0-1,2-3','bytes=-0'):
            with self.assertRaises(ValueError):byte_range(invalid,100)


if __name__=='__main__': unittest.main()
