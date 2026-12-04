from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from cueback import catalog, embedding
from cueback.media import INPUT_FORMATS, file_signature, inspect_path, pin_source


def fake_api():
    return SimpleNamespace(
        EmbeddingOptions=SimpleNamespace,
        InputOverflowStrategy=SimpleNamespace(ERROR=2),
        Content=SimpleNamespace(ImageBytes=lambda data: ('image', data),
                                AudioBytes=lambda data: ('audio', data)),
    )


class EncoderTests(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.native.compute_embedding.return_value.embedding = [1.0] * 768
        self.encoder = embedding._Encoder(self.native, fake_api(), 'id', 'ffmpeg', 'ffprobe')

    def test_query_prefix_and_unit_vector(self):
        result = self.encoder.encode_query('  暖色灯光  ')
        self.assertEqual(len(result), 768)
        self.assertAlmostEqual(math.hypot(*result), 1.0, places=12)
        call = self.native.compute_embedding.call_args
        self.assertEqual(call.kwargs['contents'], 'task: search result | query: 暖色灯光')
        self.assertEqual(call.kwargs['options'].input_overflow_strategy, 2)

    def test_rejects_out_of_bounds_inputs_before_encoding(self):
        for query in ('', '  ', '\0', '中' * 513):
            with self.subTest(query_length=len(query)), self.assertRaises(ValueError):
                self.encoder.encode_query(query)
        for start, end in ((2, 2), (-1, 3), (0, 16001), (False, 1), (0.0, 1)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.encoder.encode_clip(Path('missing.mkv'), start, end)
        self.native.compute_embedding.assert_not_called()

    def test_rejects_bad_native_vectors(self):
        for vector in ([1.0], [0.0] * 768, [float('nan')] * 768, [float('inf')] * 768):
            self.native.compute_embedding.return_value.embedding = vector
            with self.assertRaises(embedding.EmbeddingError):
                self.encoder.encode_query('普通查询')

    def test_serializes_native_calls_and_closes(self):
        entered = Event()
        release = Event()
        second_started = Event()

        def paused(**kwargs):
            entered.set()
            if not release.wait(2):
                raise AssertionError('Timed out waiting for test to release inference')
            return SimpleNamespace(embedding=[1.0] * 768)

        def query_again():
            second_started.set()
            return self.encoder.encode_query('第二次')

        self.native.compute_embedding.side_effect = paused
        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(self.encoder.encode_query, '第一次')
            self.assertTrue(entered.wait(2))
            second = workers.submit(query_again)
            try:
                self.assertTrue(second_started.wait(2))
                self.assertEqual(self.native.compute_embedding.call_count, 1)
            finally:
                release.set()
            self.assertEqual(first.result(2), second.result(2))
        self.encoder.close()
        self.encoder.close()
        self.native.close.assert_called_once()
        with self.assertRaisesRegex(embedding.EmbeddingError, '已关闭'):
            self.encoder.encode_query('再次')

    def test_catalog_search_finishes_while_the_next_film_is_decoding(self):
        outputs = {'_streams': (0, 1), '_frames': [('00:00 ', b'frame')], '_audio': b'wav'}
        for stage in outputs:
            with self.subTest(stage=stage), TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                media = root / 'films'
                media.mkdir()
                for name in ('a.mp4', 'b.mp4'):
                    (media / name).write_bytes(name.encode())
                library = catalog.Catalog(root / 'data')
                library_id = library.add_library(str(media))['id']
                decoding, resume = Event(), Event()
                decoders = {name: Mock(return_value=value) for name, value in outputs.items()}

                def pause_second_film(*args, **kwargs):
                    if decoders[stage].call_count == 2:
                        decoding.set()
                        if not resume.wait(10):
                            raise TimeoutError('test did not release the second film')
                    return outputs[stage]

                decoders[stage].side_effect = pause_second_film
                self.native.compute_embedding.reset_mock()
                with patch.object(catalog, '_duration_ms', return_value=1000), \
                     patch.multiple(embedding, **decoders), ThreadPoolExecutor(2) as pool:
                    scan = pool.submit(library.scan, library_id, self.encoder)
                    try:
                        self.assertTrue(decoding.wait(5))
                        search = pool.submit(library.search, '红色画面', [library_id], 2, self.encoder)
                        hits = search.result(timeout=5)
                        self.assertEqual([(hit['title'], hit['kind']) for hit in hits], [('a', 'semantic')])
                        self.assertEqual(self.native.compute_embedding.call_count, 2)
                    finally:
                        resume.set()
                    self.assertEqual(scan.result(5)['status'], 'ready')
                self.assertEqual(library.generation(library_id, self.encoder.fingerprint)['missing_vectors'], 0)

    def test_clip_rechecks_the_decoded_source_after_waiting_for_query_inference(self):
        query_entered, clip_waiting, finish_query = Event(), Event(), Event()
        inference_lock = self.encoder._inference_lock

        class ObservedLock:
            def __enter__(self):
                if inference_lock.locked():
                    clip_waiting.set()
                inference_lock.acquire()

            def __exit__(self, *exc):
                inference_lock.release()

        def inference(*, contents, options):
            self.assertIsInstance(contents, str)
            query_entered.set()
            if not finish_query.wait(10):
                raise TimeoutError('test did not release query inference')
            return SimpleNamespace(embedding=[1.0] * 768)

        self.native.compute_embedding.side_effect = inference
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'video.mkv'
            path.write_bytes(b'source')
            with patch.object(self.encoder, '_inference_lock', ObservedLock()), \
                 patch.object(embedding, '_streams', return_value=(0, None)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 ThreadPoolExecutor(2) as pool:
                query = pool.submit(self.encoder.encode_query, '红色画面')
                try:
                    self.assertTrue(query_entered.wait(5))
                    clip = pool.submit(self.encoder.encode_clip, path, 0, 1000)
                    self.assertTrue(clip_waiting.wait(5))
                    path.write_bytes(b'changed during the inference wait')
                finally:
                    finish_query.set()
                self.assertEqual(len(query.result(5)), 768)
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    clip.result(5)
        self.assertEqual(self.native.compute_embedding.call_count, 1)

    def test_catalog_consumes_an_external_encoders_lazy_vector_under_lock(self):
        guard = Lock()

        def values():
            self.assertTrue(guard.locked())
            yield 1
            yield 0

        adapter = SimpleNamespace(encode_query=lambda _: values())
        with patch.object(catalog, '_lock_for', return_value=guard) as lock_for:
            self.assertEqual(catalog._encode(adapter, 'encode_query', 'fixture'), (1.0, 0.0))
        lock_for.assert_called_once_with(id(adapter))

    def test_clip_passes_ordered_frames_and_selected_audio(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'video.mkv'
            path.touch()
            with patch.object(embedding, '_streams', return_value=(2, 7)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'first'), ('00:01 ', b'second')]), \
                 patch.object(embedding, '_audio', return_value=b'wav') as audio:
                self.encoder.encode_clip(path, 2500, 4100)
            self.assertEqual(audio.call_args.args[1:], (7, 1600))
            self.assertEqual(audio.call_args.args[0][-4:-1], ['-ss', '2.500', '-i'])
            self.assertEqual(self.native.compute_embedding.call_args.kwargs['contents'], [
                '00:00 ', ('image', b'first'), '00:01 ', ('image', b'second'), ('audio', b'wav'),
            ])

    def test_only_absent_audio_track_skips_audio_extraction(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'video.mkv'
            path.touch()
            with patch.object(embedding, '_streams', return_value=(0, None)) as streams, \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 patch.object(embedding, '_audio', side_effect=embedding.EmbeddingError('broken audio')) as audio:
                self.encoder.encode_clip(path, 0, 1000)
                audio.assert_not_called()
                self.native.compute_embedding.reset_mock()
                streams.return_value = (0, 1)
                with self.assertRaisesRegex(embedding.EmbeddingError, 'broken audio'):
                    self.encoder.encode_clip(path, 0, 1000)
            self.native.compute_embedding.assert_not_called()

    def test_source_change_during_decode_rejects_the_clip(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'changing.mkv'
            path.touch()

            def changed_audio(*args, **kwargs):
                path.write_bytes(b'changed')
                return b'wav'

            with patch.object(embedding, '_streams', return_value=(0, 1)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 patch.object(embedding, '_audio', side_effect=changed_audio):
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder.encode_clip(path, 0, 1000)
            self.native.compute_embedding.assert_not_called()

    def test_pinned_decoders_overlap_with_independent_seek_positions(self):
        probe, picture, sound = '探测媒体轨道', '解码片段画面', '解码片段音频'
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / 'video.mkv'
            path.write_bytes(b'source')
            signature = file_signature(inspect_path(path))
            calls, handles = {}, {}
            audio_advanced, video_advanced = Event(), Event()

            def position(options, offset=0, origin=os.SEEK_CUR):
                if os.name == 'nt':
                    return options['stdin'].seek(offset, origin)
                return os.lseek(options['pass_fds'][0], offset, origin)

            def run(command, action, output_limit, **options):
                self.assertEqual(embedding._pinned_signature(options), signature)
                calls[action] = command
                if os.name == 'nt':
                    handles[action] = options['stdin']
                else:
                    self.assertNotIn('stdin', options)
                    handles[action] = options['pass_fds'][0]
                if action == picture:
                    self.assertTrue(audio_advanced.wait(5))
                self.assertEqual(position(options), 0, action)
                if action == probe:
                    position(options, 5, os.SEEK_SET)
                    data = json.dumps({'streams': [{'index': 0, 'codec_type': 'video'},
                                                   {'index': 1, 'codec_type': 'audio'}]}).encode()
                    return data, b''
                if action == picture:
                    position(options, 2, os.SEEK_SET)
                    video_advanced.set()
                    return b'\0' * embedding._FRAME_BYTES, b'[Parsed_showinfo_3 @ 0x1] n: 0 pts: 0 '
                position(options, 5, os.SEEK_SET)
                audio_advanced.set()
                self.assertTrue(video_advanced.wait(5))
                self.assertEqual(position(options), 5)
                return b'\0\0' * 100, b''

            with patch.object(embedding, '_run', side_effect=run):
                self.encoder.encode_clip(path, 0, 1000)

        self.assertEqual(calls.keys(), {probe, picture, sound})
        self.assertEqual(handles[probe], handles[picture])
        self.assertNotEqual(handles[sound], handles[picture])
        for action, command in calls.items():
            with self.subTest(action=action):
                expected = embedding.WINDOWS_FD_INPUT if os.name == 'nt' else f'/dev/fd/{handles[action]}'
                before = command[:command.index('-i')]
                self.assertEqual(command[command.index('-i') + 1], expected)
                self.assertEqual(before[before.index('-format_whitelist') + 1], INPUT_FORMATS)
                if os.name == 'nt':
                    self.assertEqual(before[before.index('-protocol_whitelist') + 1], 'fd')
                    self.assertEqual(before[before.index('-fd') + 1], '0')
                else:
                    self.assertEqual(before[before.index('-protocol_whitelist') + 1], 'file')
                    self.assertNotIn('-fd', before)

    def test_stream_probe_is_reused_for_verified_catalog_windows_only(self):
        with TemporaryDirectory() as folder:
            first = Path(folder).resolve() / 'first.mkv'
            second = Path(folder).resolve() / 'second.mkv'
            first.write_bytes(b'first revision')
            second.write_bytes(b'second film')
            first_sig, second_sig = (file_signature(inspect_path(path)) for path in (first, second))
            selections = [(3, 7)] * 5 + [(0, None)]
            with patch.object(embedding, '_streams', side_effect=selections) as streams, \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]) as frames, \
                 patch.object(embedding, '_audio', return_value=b'wav') as audio:
                def stored(path, signature):
                    return self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=signature)

                self.assertEqual(stored(first, first_sig), stored(first, first_sig))
                self.assertEqual(streams.call_count, 1)
                self.encoder.encode_clip(first, 0, 1000)
                self.encoder.encode_clip(first, 0, 1000)
                self.assertEqual(streams.call_count, 3)
                stored(first, first_sig)
                self.assertEqual(streams.call_count, 3)
                stored(second, second_sig)
                stored(first, first_sig)
                self.assertEqual(streams.call_count, 5)
                first.write_bytes(b'first replacement revision')
                changed_sig = file_signature(inspect_path(first))
                self.assertNotEqual(first_sig, changed_sig)
                stored(first, changed_sig)
                self.assertEqual(streams.call_count, 6)
                self.assertEqual([call.args[1] for call in frames.call_args_list], [3] * 7 + [0])
                self.assertEqual([call.args[1] for call in audio.call_args_list], [7] * 7)
                before = self.native.compute_embedding.call_count
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    stored(first, first_sig)
                self.assertEqual(self.native.compute_embedding.call_count, before)
                self.encoder.close()
                self.assertIsNone(self.encoder._stream_probe_cache)

    def test_probe_cache_never_commits_failed_or_inflight_revisions(self):
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / 'changing.mkv'
            path.write_bytes(b'original')
            sig = file_signature(inspect_path(path))
            with patch.object(embedding, '_streams', side_effect=[embedding.EmbeddingError('probe failed'), (0, None)]) as streams, \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]):
                with self.assertRaisesRegex(embedding.EmbeddingError, 'probe failed'):
                    self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=sig)
                self.assertIsNone(self.encoder._stream_probe_cache)
                self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=sig)
                self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=sig)
                self.assertEqual(streams.call_count, 2)

            # A revision that changes during probing cannot seed a new entry.
            path.write_bytes(b'new revision')
            sig = file_signature(inspect_path(path))

            def change_during_probe(*args, **kwargs):
                path.write_bytes(b'changed while probing')
                return 0, None

            with patch.object(embedding, '_streams', side_effect=change_during_probe), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]):
                before = self.native.compute_embedding.call_count
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=sig)
                self.assertEqual(self.native.compute_embedding.call_count, before)
                self.assertIsNone(self.encoder._stream_probe_cache)

            sig = file_signature(inspect_path(path))

            def change_during_inference(**kwargs):
                path.write_bytes(b'changed after decoding and before final verification')
                return SimpleNamespace(embedding=[1.0] * 768)

            with patch.object(embedding, '_streams', return_value=(0, None)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 patch.object(self.native, 'compute_embedding', side_effect=change_during_inference):
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=sig)
                self.assertIsNone(self.encoder._stream_probe_cache)

    def test_different_paths_with_identical_file_identity_never_share_probe(self):
        with TemporaryDirectory() as folder:
            first = Path(folder).resolve() / 'first.mkv'
            second = Path(folder).resolve() / 'hardlink.mkv'
            first.write_bytes(b'hardlinked')
            try:
                os.link(first, second)
            except OSError as exc:
                self.skipTest(f'hard links unavailable: {exc}')
            self.assertEqual(file_signature(inspect_path(first)), file_signature(inspect_path(second)))
            with patch.object(embedding, '_streams', return_value=(0, None)) as streams, \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]):
                for path in (first, second, second, first):
                    self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=file_signature(inspect_path(path)))
                self.assertEqual(streams.call_count, 3)

    def test_catalog_rejects_a_change_before_its_first_handle_signature(self):
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / 'film.mkv'
            path.write_bytes(b'catalog revision')
            signature = file_signature(inspect_path(path))
            inspect_pinned = embedding._pinned_signature
            first_read = True

            def change_before_read(options):
                nonlocal first_read
                if first_read:
                    path.write_bytes(b'bytes changed after the initial pin check')
                    first_read = False
                return inspect_pinned(options)

            with patch.object(embedding, '_pinned_signature', side_effect=change_before_read), \
                 patch.object(embedding, '_streams', return_value=(0, None)) as probe, \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]):
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder._encode_clip_for_catalog(path, 0, 1000, expected_file_sig=signature)
                probe.assert_not_called()
                self.native.compute_embedding.assert_not_called()

    def test_catalog_method_checks_the_expected_file_signature(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'video.mkv'
            path.write_bytes(b'source')
            with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                self.encoder._encode_clip_for_catalog(
                    path, 0, 1000, expected_file_sig='wrong')
        self.native.compute_embedding.assert_not_called()

    def test_source_swap_after_open_never_sends_replacement_to_model(self):
        try:
            ffmpeg = embedding.executable('ffmpeg')
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'source.mkv'
            outside = Path(folder) / 'outside.mkv'
            for path, color in ((source, 'red'), (outside, 'blue')):
                subprocess.run([
                    ffmpeg, '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                    f'color={color}:s=96x64:r=2:d=2', '-c:v', 'mpeg4',
                    '-threads', '1', str(path),
                ], check=True, capture_output=True, timeout=15)
            expected = file_signature(inspect_path(source))
            original_streams = embedding._streams
            original_frames = embedding._frames
            decoded = []
            swapped = False

            def swap_then_probe(ffprobe, pinned, **options):
                nonlocal swapped
                if not swapped:
                    try:
                        source.rename(Path(folder) / 'saved.mkv')
                        source.symlink_to(outside)
                    except OSError as exc:
                        self.skipTest(f'cannot replace the pinned path: {exc}')
                    swapped = True
                return original_streams(ffprobe, pinned, **options)

            def record_frames(command, stream, duration, **options):
                frames = original_frames(command, stream, duration, **options)
                decoded.extend(frames)
                return frames

            with patch.object(embedding, '_streams', side_effect=swap_then_probe), \
                 patch.object(embedding, '_frames', side_effect=record_frames):
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder._encode_clip_for_catalog(
                        source, 0, 1000, expected_file_sig=expected)

        self.assertTrue(swapped)
        image = decoded[0][1]
        start = len(embedding._PPM_HEADER) + (192 * embedding._FRAME_SIZE + 192) * 3
        red, green, blue = image[start:start + 3]
        self.assertGreater(red, 160)
        self.assertLess(blue, 80)
        self.native.compute_embedding.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'requires Windows fd protocol')
    def test_windows_fd_transport_covers_probe_video_and_audio(self):
        try:
            ffmpeg = embedding.executable('ffmpeg')
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'windows.mkv'
            subprocess.run([
                ffmpeg, '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                'color=red:s=128x96:r=4:d=3', '-f', 'lavfi', '-i',
                'sine=f=440:r=16000:d=3', '-c:v', 'mpeg4',
                '-c:a', 'pcm_s16le', str(path),
            ], check=True, capture_output=True, timeout=15)
            calls = []
            original_run = embedding._run

            def record(command, action, output_limit, **options):
                calls.append((command, action, options))
                return original_run(command, action, output_limit, **options)

            with patch.object(embedding, '_run', side_effect=record):
                self.encoder.encode_clip(path, 250, 1500)

        handles = {action: options['stdin'] for _, action, options in calls}
        self.assertEqual(handles.keys(), {'探测媒体轨道', '解码片段画面', '解码片段音频'})
        self.assertIs(handles['探测媒体轨道'], handles['解码片段画面'])
        self.assertIsNot(handles['解码片段音频'], handles['解码片段画面'])
        for command, _, _ in calls:
            before = command[:command.index('-i')]
            self.assertEqual(before[before.index('-protocol_whitelist') + 1], 'fd')
            self.assertEqual(before[before.index('-format_whitelist') + 1], INPUT_FORMATS)
            self.assertEqual(before[before.index('-fd') + 1], '0')
            self.assertEqual(command[command.index('-i') + 1], 'fd:')
        parts = self.native.compute_embedding.call_args.kwargs['contents']
        with wave.open(io.BytesIO(parts[-1][1])) as wav:
            self.assertEqual(wav.getnframes(), 20_000)

    def test_fingerprint_uses_content_runtime_and_preprocessing(self):
        api = fake_api()
        api.ModelInfo = Mock()
        info = api.ModelInfo.return_value = Mock()
        info.__enter__ = Mock(return_value=SimpleNamespace(
            embedding=SimpleNamespace(dimension=768),
            input_modalities=SimpleNamespace(text=True, vision=True, audio=True),
        ))
        info.__exit__ = Mock(return_value=None)
        api.EmbeddingEngine = Mock(return_value=self.native)
        api.Backend = SimpleNamespace(CPU=SimpleNamespace)
        with TemporaryDirectory() as folder, patch.dict(sys.modules, litert_lm=api), \
             patch.object(embedding, 'version', return_value='0.20.0') as runtime, \
             patch.object(embedding, 'executable', side_effect=lambda name: name), \
             patch.object(embedding, '_run', return_value=(b'ffmpeg version', b'')):
            first = Path(folder) / 'first.litertlm'
            second = Path(folder) / 'copy.litertlm'
            first.write_bytes(b'LITERTLMweight')
            second.write_bytes(first.read_bytes())
            baseline = embedding.make_encoder(first).fingerprint
            self.assertEqual(baseline, embedding.make_encoder(second).fingerprint)
            second.write_bytes(b'LITERTLMupdate')
            self.assertNotEqual(baseline, embedding.make_encoder(second).fingerprint)
            runtime.return_value = '0.20.1'
            self.assertNotEqual(baseline, embedding.make_encoder(first).fingerprint)
            runtime.return_value = '0.20.0'
            with patch.object(embedding, '_QUERY_PREFIX', 'updated '):
                self.assertNotEqual(baseline, embedding.make_encoder(first).fingerprint)


class DecodeTests(unittest.TestCase):
    def test_selects_video_excluding_cover_art_and_reports_audio(self):
        data = {'streams': [
            {'index': 0, 'codec_type': 'video', 'disposition': {'attached_pic': 1}},
            {'index': 1, 'codec_type': 'audio'},
            {'index': 2, 'codec_type': 'video', 'disposition': {'attached_pic': 0}},
        ]}
        with patch.object(embedding, '_run', return_value=(json.dumps(data).encode(), b'')):
            self.assertEqual(embedding._streams('ffprobe', Path('video.mkv')), (2, 1))

    def test_missing_or_broken_audio_is_explicit_for_declared_track(self):
        for output in ((b'', b''), (b'\0\0', b'Decode error')):
            with patch.object(embedding, '_run', return_value=output), self.assertRaises(embedding.EmbeddingError):
                embedding._audio(['ffmpeg'], 1, 1000)
        with patch.object(embedding, '_run', return_value=(b'\0\0' * 320, b'')):
            sample = embedding._audio(['ffmpeg'], 1, 20)
        with wave.open(io.BytesIO(sample)) as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 16000))
            self.assertEqual(wav.readframes(320), b'\0\0' * 320)

    def test_reader_start_failure_kills_decoder_before_joining_readers(self):
        for started in (0, 1):
            with self.subTest(started=started):
                process = Mock(stdout=object(), stderr=object())
                workers = Mock()
                workers.submit.side_effect = [Mock()] * started + [RuntimeError('reader could not start')]

                @contextmanager
                def reader_group():
                    try:
                        yield workers
                    finally:
                        process.kill.assert_called_once()

                with patch.object(embedding.subprocess, 'Popen', return_value=nullcontext(process)), \
                     patch.object(embedding, 'ThreadPoolExecutor', return_value=reader_group()):
                    with self.assertRaisesRegex(RuntimeError, 'reader could not start'):
                        embedding._run(['ffmpeg'], '测试', 1024)
                process.wait.assert_not_called()

    def test_subprocess_output_is_bounded(self):
        with self.assertRaisesRegex(embedding.EmbeddingError, '输出上限'):
            embedding._run([sys.executable, '-c', 'print("hi" * 10_000)'], '测试', 48)

    def test_parallel_decode_preserves_samples_for_variable_rate_and_delayed_audio(self):
        try:
            ffmpeg, ffprobe = embedding.executable('ffmpeg'), embedding.executable('ffprobe')
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve() / 'variable.mkv'
            subprocess.run([
                ffmpeg, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                'testsrc2=size=192x108:rate=24000/1001:duration=7.5',
                '-itsoffset', '0.425', '-f', 'lavfi', '-i', 'sine=frequency=547:sample_rate=48000:duration=7.3',
                '-vf', "select='eq(n,0)+not(mod(n,7))'", '-fps_mode', 'vfr',
                '-c:v', 'libx264', '-threads', '1', '-g', '60', '-bf', '2', '-c:a', 'aac', str(source),
            ], check=True, capture_output=True, timeout=15)
            native = Mock()
            native.compute_embedding.return_value.embedding = [1.0] * 768
            encoder = embedding._Encoder(native, fake_api(), 'id', ffmpeg, ffprobe)
            identity = {'path': str(source), 'file_sig': file_signature(inspect_path(source))}
            for start, end in ((0, 1000), (227, 2211), (4012, 7113)):
                with self.subTest(start=start, end=end):
                    with pin_source(identity) as (pinned, options):
                        video, audio = embedding._streams(ffprobe, pinned['path'], **options)
                        frames = embedding._frames(embedding._decode_command(ffmpeg, pinned['path'], start, 'info'),
                                                   video, end - start, **options)
                        wav = embedding._audio(embedding._decode_command(ffmpeg, pinned['path'], start, 'error'),
                                               audio, end - start, **options)
                    expected = [part for stamp, frame in frames for part in (stamp, ('image', frame))]
                    expected.append(('audio', wav))
                    encoder._encode_clip_for_catalog(source, start, end, expected_file_sig=identity['file_sig'])
                    self.assertEqual(native.compute_embedding.call_args.kwargs['contents'], expected)
                    native.compute_embedding.reset_mock()

    def test_real_ffmpeg_uses_the_requested_interval(self):
        try:
            ffmpeg, ffprobe = embedding.executable('ffmpeg'), embedding.executable('ffprobe')
        except RuntimeError as exc:
            self.skipTest(str(exc))
        with TemporaryDirectory() as folder:
            video = Path(folder) / 'test.mkv'
            subprocess.run([
                ffmpeg, '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=red:s=128x96:r=4:d=3',
                '-f', 'lavfi', '-i', 'sine=f=440:r=16000:d=3', '-threads:v', '1',
                '-c:v', 'mpeg4', '-c:a', 'pcm_s16le', str(video),
            ], check=True, capture_output=True, timeout=15)
            content = SimpleNamespace(ImageBytes=lambda b: ('image', b), AudioBytes=lambda b: ('audio', b))
            api = SimpleNamespace(EmbeddingOptions=SimpleNamespace, InputOverflowStrategy=SimpleNamespace(ERROR=2),
                                  Content=content)
            native = Mock()
            native.compute_embedding.return_value.embedding = [1.0] * 768
            encoder = embedding._Encoder(native, api, 'id', ffmpeg, ffprobe)
            encoder.encode_clip(video, 250, 1500)
            parts = native.compute_embedding.call_args.kwargs['contents']
            self.assertEqual(parts[::2][:2], ['00:00 ', '00:01 '])
            self.assertEqual(parts[1][1][:len(embedding._PPM_HEADER)], embedding._PPM_HEADER)
            self.assertEqual(parts[-1][0], 'audio')
            with wave.open(io.BytesIO(parts[-1][1])) as wav:
                self.assertEqual(wav.getnframes(), 20_000)


if __name__ == '__main__':
    unittest.main()
