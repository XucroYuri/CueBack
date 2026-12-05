from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from cueback import catalog, embedding
from cueback.media import INPUT_FORMATS, file_signature, inspect_path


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

    def test_pending_query_runs_between_scan_windows(self):
        first_started, finish_first, query_waiting, scan_waiting = (Event() for _ in range(4))
        calls = []

        def encode(**kwargs):
            calls.append('query' if isinstance(kwargs['contents'], str) else 'clip')
            if len(calls) == 1:
                first_started.set()
                if not finish_first.wait(5):
                    raise AssertionError('First window was not released')
            return SimpleNamespace(embedding=[1.0] * 768)

        wait = self.encoder._condition.wait

        def notify_waiter(timeout=None):
            if self.encoder._waiting_queries:
                query_waiting.set()
            else:
                scan_waiting.set()
            return wait(timeout)

        self.native.compute_embedding.side_effect = encode
        with TemporaryDirectory() as folder, ThreadPoolExecutor(3) as workers:
            path = Path(folder) / 'video.mkv'
            path.touch()
            with patch.object(embedding, '_streams', return_value=(0, None)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 patch.object(self.encoder._condition, 'wait', side_effect=notify_waiter):
                first = workers.submit(catalog._encode, self.encoder, 'encode_clip', path, 0, 16000)
                try:
                    self.assertTrue(first_started.wait(2))
                    next_window = workers.submit(catalog._encode, self.encoder, 'encode_clip', path, 8000, 24000)
                    self.assertTrue(scan_waiting.wait(2))
                    query = workers.submit(catalog._encode, self.encoder, 'encode_query', '测试查询')
                    self.assertTrue(query_waiting.wait(2))
                    self.assertEqual(calls, ['clip'])
                finally:
                    finish_first.set()
                for future in (first, next_window, query):
                    future.result(3)
        self.assertEqual(calls, ['clip', 'query', 'clip'])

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

    def test_pinned_processes_reuse_one_handle_and_rewind(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'video.mkv'
            path.write_bytes(b'source')
            calls, handles = [], []

            def position(options):
                if os.name == 'nt':
                    return options['stdin'].tell()
                return os.lseek(options['pass_fds'][0], 0, os.SEEK_CUR)

            def advance(options):
                if os.name == 'nt':
                    options['stdin'].seek(5)
                else:
                    os.lseek(options['pass_fds'][0], 5, os.SEEK_SET)

            def run(command, action, output_limit, **options):
                self.assertEqual(position(options), 0, action)
                calls.append((command, action))
                if os.name == 'nt':
                    handles.append(options['stdin'])
                else:
                    self.assertNotIn('stdin', options)
                    handles.append(options['pass_fds'][0])
                advance(options)
                if action == '探测媒体轨道':
                    data = json.dumps({'streams': [{'index': 0, 'codec_type': 'video'},
                                                   {'index': 1, 'codec_type': 'audio'}]}).encode()
                    return data, b''
                if action == '解码片段画面':
                    return b'\0' * embedding._FRAME_BYTES, b'[Parsed_showinfo_3 @ 0x1] n: 0 pts: 0 '
                return b'\0\0' * 100, b''

            with patch.object(embedding, '_run', side_effect=run):
                self.encoder.encode_clip(path, 0, 1000)

        self.assertEqual([action for _, action in calls],
                         ['探测媒体轨道', '解码片段画面', '解码片段音频'])
        if os.name == 'nt':
            self.assertTrue(handles[1] is handles[0] and handles[2] is handles[0])
        else:
            self.assertEqual(handles, [handles[0]] * 3)
        expected = embedding.WINDOWS_FD_INPUT if os.name == 'nt' else f'/dev/fd/{handles[0]}'
        for command, action in calls:
            with self.subTest(action=action):
                before = command[:command.index('-i')]
                self.assertEqual(command[command.index('-i') + 1], expected)
                self.assertEqual(before[before.index('-format_whitelist') + 1], INPUT_FORMATS)
                if os.name == 'nt':
                    self.assertEqual(before[before.index('-protocol_whitelist') + 1], 'fd')
                    self.assertEqual(before[before.index('-fd') + 1], '0')
                else:
                    self.assertEqual(before[before.index('-protocol_whitelist') + 1], 'file')
                    self.assertNotIn('-fd', before)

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

        self.assertEqual([action for _, action, _ in calls],
                         ['探测媒体轨道', '解码片段画面', '解码片段音频'])
        stdin = calls[0][2]['stdin']
        for command, action, options in calls:
            self.assertIs(options['stdin'], stdin)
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

    def test_subprocess_output_is_bounded(self):
        with self.assertRaisesRegex(embedding.EmbeddingError, '输出上限'):
            embedding._run([sys.executable, '-c', 'print("hi" * 10_000)'], '测试', 48)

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
