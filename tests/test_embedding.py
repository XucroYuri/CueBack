from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from cueback import embedding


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

            def changed_audio(*args):
                path.write_bytes(b'changed')
                return b'wav'

            with patch.object(embedding, '_streams', return_value=(0, 1)), \
                 patch.object(embedding, '_frames', return_value=[('00:00 ', b'frame')]), \
                 patch.object(embedding, '_audio', side_effect=changed_audio):
                with self.assertRaisesRegex(embedding.EmbeddingError, '解码期间发生变化'):
                    self.encoder.encode_clip(path, 0, 1000)
            self.native.compute_embedding.assert_not_called()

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
