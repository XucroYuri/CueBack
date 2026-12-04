"""Optional real-weight integration test with a license-free generated pair."""
from __future__ import annotations

from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from cueback.server import Application, Server


@unittest.skipUnless(os.environ.get('CUEBACK_TEST_MODEL'), 'set CUEBACK_TEST_MODEL to run the real embedding model')
class ModelAPITest(unittest.TestCase):
    def test_chinese_visual_query_with_no_subtitles(self):
        from cueback.embedding import make_encoder
        with TemporaryDirectory(prefix='cueback-model-test-') as tmp:
            root = Path(tmp)
            media = root / 'media'
            media.mkdir()
            # Source filenames intentionally contain no query terms.
            filters = (
                'color=c=red:s=320x180:r=24:d=2',
                'color=c=blue:s=320x180:r=24:d=2',
            )
            for number, source in enumerate(filters):
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', source,
                                '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', str(media / f'asset-{number}.mp4')], check=True)
            encoder = make_encoder(Path(os.environ['CUEBACK_TEST_MODEL']))
            usearch = os.environ.get('CUEBACK_TEST_USEARCH') == '1'
            app = Application(root / 'data', encoder=encoder, vector_index=usearch)
            used_candidates = []
            if usearch:
                index = app.candidate_index
                retrieve = index.window_ids

                def record(*args):
                    result = retrieve(*args)
                    used_candidates.append(result)
                    return result

                binding = patch.object(index, 'window_ids', side_effect=record)
                binding.start()
                self.addCleanup(binding.stop)
            server = Server(('127.0.0.1', 0), app)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = build_opener(HTTPCookieProcessor(CookieJar()))

            def request(path, data=None):
                body = json.dumps(data).encode() if data is not None else None
                req = Request(server.public_url + path, data=body,
                              headers={'Content-Type': 'application/json'} if body else {})
                with client.open(req, timeout=60) as response:
                    if response.headers.get_content_type() == 'application/json':
                        return json.load(response)
                    return response.read()

            try:
                request('/launch?' + urlencode({'ticket': app.access.ticket}))
                cap = request('/api/capabilities')
                self.assertTrue(cap['model_enabled'])
                self.assertTrue(cap['model_fingerprint'])
                library = request('/api/libraries', {'path': str(media)})['library']
                deadline = time.monotonic() + 100
                while time.monotonic() < deadline:
                    info = request('/api/libraries')['libraries'][0]
                    if info['status'] not in ('queued', 'scanning'):
                        break
                    time.sleep(.2)
                self.assertEqual(info['status'], 'ready', info)
                self.assertEqual(info['asset_count'], 2)
                for query, name in [('纯红色画面', 'asset-0'), ('纯蓝色画面', 'asset-1')]:
                    hits = request('/api/search', {'query': query, 'library_ids': [library['id']], 'limit': 2})['results']
                    self.assertTrue(hits, query)
                    self.assertEqual(hits[0]['title'], name, [(h['title'], h['evidence']) for h in hits])
                    self.assertEqual(hits[0]['kind'], 'semantic')
                if usearch:
                    self.assertEqual(len(used_candidates), 2)
                    self.assertTrue(all(candidate is not None and len(candidate) == 2
                                        for candidate in used_candidates))
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                app.close()


if __name__ == '__main__':
    unittest.main()
