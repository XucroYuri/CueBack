"""Verified catalog metadata probes can supply the first model track selection."""
from __future__ import annotations

from collections import OrderedDict
from itertools import product
from pathlib import Path
import json
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cueback import catalog, embedding, media


def _api():
    return SimpleNamespace(EmbeddingOptions=SimpleNamespace,
                           InputOverflowStrategy=SimpleNamespace(ERROR=2),
                           Content=SimpleNamespace(ImageBytes=lambda data: ('image', data),
                                                   AudioBytes=lambda data: ('audio', data)))


def _probe(*, padding=0, indexed=True):
    data = {'format': {'format_name': 'mov', 'start_time': '0', 'duration': '2', 'padding': 'x' * padding},
            'streams': [{'codec_type': 'video', 'start_time': '0', 'duration': '2',
                         'disposition': {'attached_pic': 0}},
                        {'codec_type': 'audio', 'start_time': '0', 'duration': '2'}]}
    if indexed:
        for position, stream in enumerate(data['streams']):
            stream['index'] = position
    return SimpleNamespace(stdout=json.dumps(data).encode(), stderr=b'', returncode=0)


class SharedTrackProbeTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory(prefix='cueback-track-')
        self.addCleanup(self.folder.cleanup)
        base = Path(self.folder.name).resolve()
        self.path = base / 'film.mp4'
        self.path.write_bytes(b'synthetic media')
        self.tool = base / 'ffprobe'
        self.tool.write_bytes(b'synthetic executable identity')
        self.signature = media.file_signature(media.inspect_path(self.path))
        self.native = Mock()
        self.native.compute_embedding.return_value.embedding = [1.0] * 768
        self.encoder = embedding._Encoder(self.native, _api(), 'test-fingerprint',
                                          'ffmpeg', str(self.tool))
        self.addCleanup(self.encoder.close)
        self.cache = OrderedDict()
        self.tracks = patch.object(media, '_track_cache', self.cache)
        self.tracks.start()
        self.addCleanup(self.tracks.stop)

    def duration(self, result, *, fallback=None, shared=True):
        responses = [result] if fallback is None else [result, fallback]
        model_ffprobe = str(self.tool) if shared else None
        with patch.object(catalog, 'executable', return_value=str(self.tool)), \
             patch.object(catalog.subprocess, 'run', side_effect=responses) as process:
            duration = catalog._duration_ms(self.path, expected_file_sig=self.signature, model_ffprobe=model_ffprobe)
        self.assertEqual(duration, 2000)
        return process.call_args_list

    def encode(self, *, catalog_window=True):
        with patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
             patch.object(embedding, '_audio', return_value=b'wav'), \
             patch.object(embedding, '_streams', return_value=(0, 1)) as probe:
            if catalog_window:
                vector = self.encoder._encode_clip_for_catalog(self.path, 0, 1000,
                                                               expected_file_sig=self.signature)
            else:
                vector = self.encoder.encode_clip(self.path, 0, 1000)
        self.assertEqual(len(vector), 768)
        return probe.call_count

    def test_verified_duration_supplies_one_catalog_probe_once(self):
        calls = self.duration(_probe())
        self.assertEqual(len(calls), 1)
        command = calls[0].args[0]
        self.assertIn('-max_alloc', command)
        self.assertIn('-max_streams', command)
        self.assertIn('stream=index,codec_type', command[command.index('-show_entries') + 1])
        self.assertEqual(len(self.cache), 1)
        self.assertEqual(self.encode(catalog_window=False), 1)
        self.assertEqual(len(self.cache), 1)
        self.assertEqual(self.encode(), 0)
        self.assertEqual(len(self.cache), 0)

    def test_only_shared_model_probe_uses_extended_metadata(self):
        calls = self.duration(_probe(), shared=False)
        self.assertEqual(len(calls), 1)
        self.assertNotIn('-max_streams', calls[0].args[0])
        self.assertEqual(self.cache, {})
        self.assertEqual(self.encode(), 1)

    def test_track_order_preserves_first_video_and_audio(self):
        key = media._track_probe_key(self.path, self.signature, str(self.tool))
        for order in product(('video', 'cover', 'audio', 'subtitle'), repeat=4):
            streams = [{'index': index, 'codec_type': 'video' if kind == 'cover' else kind,
                        'disposition': {'attached_pic': int(kind == 'cover')}} for index, kind in enumerate(order)]
            with self.subTest(order=order):
                media._remember_tracks(key, {'streams': streams})
                selection = media._take_tracks(self.path, self.signature, str(self.tool))
                if 'video' in order:
                    self.assertEqual(selection, (order.index('video'), order.index('audio') if 'audio' in order else None))
                else:
                    self.assertIsNone(selection)

    def test_large_and_missing_track_responses_keep_independent_probe(self):
        for result in (_probe(padding=33000), _probe(indexed=False)):
            with self.subTest(length=len(result.stdout)):
                self.duration(result)
                self.assertEqual(len(self.cache), 0)
        self.assertEqual(self.encode(), 1)

    def test_failed_or_truncated_probe_retries_unrestricted_duration(self):
        truncated = json.dumps({'streams': [{'codec_type': 'audio'}] * 64}).encode()
        for returncode in (0, 1):
            with self.subTest(returncode=returncode):
                failure = SimpleNamespace(returncode=returncode, stdout=truncated, stderr=b'too many streams')
                calls = self.duration(failure, fallback=_probe(indexed=False))
                self.assertEqual(len(calls), 2)
                self.assertIn('-max_streams', calls[0].args[0])
                self.assertNotIn('-max_streams', calls[1].args[0])
                command = calls[1].args[0]
                self.assertNotIn('stream=index,codec_type', command[command.index('-show_entries') + 1])
                self.assertEqual(self.cache, {})
        self.assertEqual(self.encode(), 1)

    def test_path_revision_tool_and_inflight_change_reject_stale_tracks(self):
        sibling = self.path.with_name('hardlink.mp4')
        try:
            os.link(self.path, sibling)
        except OSError as exc:
            self.skipTest(f'hard links unavailable: {exc}')
        self.signature = media.file_signature(media.inspect_path(self.path))
        self.duration(_probe())
        key, = self.cache
        self.assertIsNone(media._take_tracks(sibling, self.signature, str(self.tool)))
        self.assertEqual(self.cache[key], (0, 1))
        self.tool.write_bytes(b'changed ffprobe')
        self.assertIsNone(media._take_tracks(self.path, self.signature, str(self.tool)))
        self.assertEqual(self.cache[key], (0, 1))
        self.path.write_bytes(b'new revision')
        with self.assertRaises(catalog.CatalogError):
            self.duration(_probe())
        self.assertIsNone(media._take_tracks(self.path, media.file_signature(media.inspect_path(self.path)),
                                              str(self.tool)))

    def test_changed_file_while_metadata_probe_runs_cannot_seed_cache(self):
        def change(_command, **_options):
            self.path.write_bytes(b'replaced during probe')
            return _probe()
        with patch.object(catalog, 'executable', return_value=str(self.tool)), \
             patch.object(catalog.subprocess, 'run', side_effect=change):
            with self.assertRaises(catalog.CatalogError):
                catalog._duration_ms(self.path, expected_file_sig=self.signature, model_ffprobe=str(self.tool))
        self.assertEqual(self.cache, {})


if __name__ == '__main__':
    unittest.main()
