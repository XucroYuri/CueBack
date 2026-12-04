"""Optional real-weight integration test with a license-free generated pair."""
from __future__ import annotations

from pathlib import Path
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from tests.http_fixture import LocalServerTest


@unittest.skipUnless(os.environ.get('CUEBACK_TEST_MODEL'), 'set CUEBACK_TEST_MODEL to run the real embedding model')
class ModelAPITest(LocalServerTest):
    request_timeout = 60

    def json_request(self, path, data=None):
        with self.req(path, 'GET' if data is None else 'POST', data) as response:
            self.assertEqual(response.headers.get_content_type(), 'application/json')
            return json.load(response)

    def test_chinese_visual_query_with_no_subtitles(self):
        from cueback.embedding import make_encoder
        media = self.root / 'media'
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
        self.start_server(encoder=encoder, vector_index=usearch)
        used_candidates = []
        if usearch:
            index = self.app.candidate_index
            retrieve = index.window_ids

            def record(*args):
                result = retrieve(*args)
                used_candidates.append(result)
                return result

            binding = patch.object(index, 'window_ids', side_effect=record)
            binding.start()
            self.addCleanup(binding.stop)

        cap = self.json_request('/api/capabilities')
        self.assertTrue(cap['model_enabled'])
        self.assertTrue(cap['model_fingerprint'])
        library = self.json_request('/api/libraries', {'path': str(media)})['library']
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            info = self.json_request('/api/libraries')['libraries'][0]
            if info['status'] not in ('queued', 'scanning'):
                break
            time.sleep(.2)
        self.assertEqual(info['status'], 'ready', info)
        self.assertEqual(info['asset_count'], 2)
        for query, name in [('纯红色画面', 'asset-0'), ('纯蓝色画面', 'asset-1')]:
            hits = self.json_request('/api/search', {'query': query, 'library_ids': [library['id']], 'limit': 2})['results']
            self.assertTrue(hits, query)
            self.assertEqual(hits[0]['title'], name, [(h['title'], h['evidence']) for h in hits])
            self.assertEqual(hits[0]['kind'], 'semantic')
        if usearch:
            self.assertEqual(len(used_candidates), 2)
            self.assertTrue(all(candidate is not None and len(candidate) == 2
                                for candidate in used_candidates))


if __name__ == '__main__':
    unittest.main()
