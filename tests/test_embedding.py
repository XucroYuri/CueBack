from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from itertools import product
import io
import json
import math
import os
import signal
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from cueback import embedding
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

    def test_rejects_unsupported_model_backend_before_loading(self):
        for backend in ('auto', '', 'CPU', None, [], 0):
            with self.subTest(backend=backend), patch.object(embedding, '_local_file') as file:
                with self.assertRaisesRegex(ValueError, 'cpu 或 gpu'):
                    embedding.make_encoder('missing.litertlm', backend=backend)
                file.assert_not_called()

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
        api.Backend = SimpleNamespace(CPU=SimpleNamespace, GPU=lambda: SimpleNamespace(gpu=True))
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
            self.assertEqual(baseline, embedding.make_encoder(first, backend='cpu').fingerprint)
            cpu = api.EmbeddingEngine.call_args.kwargs
            self.assertEqual(cpu['backend'].thread_count, embedding._CPU_THREADS)
            self.assertEqual(cpu['audio_backend'].thread_count, embedding._CPU_THREADS)
            self.assertIsNot(cpu['backend'], cpu['audio_backend'])
            self.assertFalse(hasattr(cpu['vision_backend'], 'thread_count'))
            gpu = embedding.make_encoder(first, backend='gpu').fingerprint
            configured = api.EmbeddingEngine.call_args.kwargs
            self.assertTrue(all(configured[name].gpu for name in ('backend', 'vision_backend', 'audio_backend')))
            self.assertNotEqual(gpu, baseline)
            self.assertTrue(gpu.startswith('embeddinggemma2-litert-gpu:'))
            self.assertTrue(baseline.startswith('embeddinggemma2-litert-cpu:'))
            self.assertEqual(gpu, embedding.make_encoder(second, backend='gpu').fingerprint)
            api.EmbeddingEngine.side_effect = RuntimeError('GPU unavailable')
            with self.assertRaisesRegex(embedding.EmbeddingError, 'GPU unavailable'):
                embedding.make_encoder(first, backend='gpu')
            self.assertEqual(api.EmbeddingEngine.call_args.kwargs['backend'].gpu, True)
            api.EmbeddingEngine.side_effect = None
            second.write_bytes(b'LITERTLMupdate')
            self.assertNotEqual(baseline, embedding.make_encoder(second).fingerprint)
            runtime.return_value = '0.20.1'
            self.assertNotEqual(baseline, embedding.make_encoder(first).fingerprint)
            runtime.return_value = '0.20.0'
            with patch.object(embedding, '_QUERY_PREFIX', 'updated '):
                self.assertNotEqual(baseline, embedding.make_encoder(first).fingerprint)

            model_state = embedding._file_state(first)
            changed_state = (*model_state[:-1], model_state[-1] + 1)
            for backend in ('cpu', 'gpu'):
                with self.subTest(changed_backend=backend), \
                     patch.object(embedding, '_file_state', side_effect=(model_state, model_state, changed_state)):
                    self.native.reset_mock()
                    with self.assertRaisesRegex(embedding.EmbeddingError, '权重在加载期间发生变化'):
                        embedding.make_encoder(first, backend=backend)
                    self.native.close.assert_called_once_with()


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

    def test_generated_dual_pipe_limits_preserve_bytes_and_error_precedence(self):
        emit = 'import sys; a,b,c=map(int,sys.argv[1:]); sys.stdout.buffer.write(b"v"*a); sys.stderr.buffer.write(b"d"*b); sys.exit(c)'
        limit, diagnostic_limit = 32 * 1024, 256 * 1024
        sizes = ((0, 0), (limit, 0), (0, diagnostic_limit), (limit, diagnostic_limit),
                 (limit + 1, 0), (0, diagnostic_limit + 1), (limit + 1, diagnostic_limit + 1))
        for (out, err), code in product(sizes, (0, 7)):
            with self.subTest(out=out, err=err, exit=code):
                command = [sys.executable, '-c', emit, str(out), str(err), str(code)]
                if out > limit or err > diagnostic_limit:
                    with self.assertRaisesRegex(embedding.EmbeddingError, '超过输出上限'):
                        embedding._run(command, '测试', limit)
                elif code:
                    with self.assertRaisesRegex(embedding.EmbeddingError, '退出码 7'):
                        embedding._run(command, '测试', limit)
                else:
                    self.assertEqual(embedding._run(command, '测试', limit), (b'v'*out, b'd'*err))

    def test_timeout_reaps_child_with_open_or_closed_pipes(self):
        create = subprocess.Popen
        for close in ('pass', 'os.close(1); os.close(2)'):
            started = []
            def remember(*args, **kwargs):
                process = create(*args, **kwargs)
                started.append(process)
                return process
            with self.subTest(close=close), patch.object(embedding, '_MEDIA_TIMEOUT_SECONDS', 0.35), \
                 patch.object(embedding.subprocess, 'Popen', side_effect=remember):
                command = [sys.executable, '-c', f'import os,time; {close}; time.sleep(4)']
                with self.assertRaisesRegex(embedding.EmbeddingError, '超时'):
                    embedding._run(command, '测试', 1024)
                process, = started
                self.assertIsNotNone(process.poll())
                self.assertTrue(process.stdout.closed and process.stderr.closed)

    @unittest.skipUnless(os.name == 'posix', 'Anonymous-pipe selectors require POSIX')
    def test_inherited_stdout_and_stderr_obey_deadline_without_leaking_threads(self):
        spawn = '''
import os, subprocess, sys
path, retained = sys.argv[1:]
for fd, mode in ((1, 'err'), (2, 'out')):
    if retained == mode:
        os.close(fd)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
with open(path, 'w') as out:
    out.write(str(child.pid))
'''
        for retained, wrapper_exits in product(('out', 'err', 'both'), (False, True)):
            with self.subTest(retained=retained, wrapper_exits=wrapper_exits), TemporaryDirectory() as folder:
                pidfile = Path(folder) / 'child.pid'
                parent = spawn + ('' if wrapper_exits else '\nimport time; time.sleep(10)')
                children = []
                before = {t.ident for t in threading.enumerate() if t.name.startswith('ThreadPoolExecutor')}
                create = subprocess.Popen
                def remember(*args, **kwargs):
                    process = create(*args, **kwargs)
                    children.append(process)
                    return process
                try:
                    with patch.object(embedding, '_MEDIA_TIMEOUT_SECONDS', 0.4), \
                         patch.object(embedding.subprocess, 'Popen', side_effect=remember):
                        started = monotonic()
                        with self.assertRaisesRegex(embedding.EmbeddingError, '超时'):
                            embedding._run([sys.executable, '-c', parent, str(pidfile), retained], '测试', 1024)
                        self.assertLess(monotonic() - started, 1.5)
                    self.assertTrue(pidfile.exists(), 'fixture must launch its inherited writer')
                    process, = children
                    self.assertIsNotNone(process.poll())
                    self.assertTrue(process.stdout.closed and process.stderr.closed)
                    self.assertEqual({t.ident for t in threading.enumerate() if t.name.startswith('ThreadPoolExecutor')}, before)
                finally:
                    if pidfile.exists():
                        child = int(pidfile.read_text())
                        if child > 1:
                            try:
                                os.kill(child, signal.SIGKILL)
                            except ProcessLookupError:
                                pass

    @unittest.skipUnless(os.name == 'posix', 'Anonymous-pipe selectors require POSIX')
    def test_inherited_writer_output_above_limit_takes_precedence_over_timeout(self):
        code = '''
import os, subprocess, sys
path = sys.argv[1]
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
with open(path, 'w') as out:
    out.write(str(child.pid))
os.write(1, b'x' * 4097)
'''
        with TemporaryDirectory() as folder:
            pidfile = Path(folder) / 'child.pid'
            try:
                with patch.object(embedding, '_MEDIA_TIMEOUT_SECONDS', 1):
                    started = monotonic()
                    with self.assertRaisesRegex(embedding.EmbeddingError, '超过输出上限'):
                        embedding._run([sys.executable, '-c', code, str(pidfile)], '测试', 4096)
                    self.assertLess(monotonic() - started, 0.8)
                self.assertTrue(pidfile.exists())
            finally:
                if pidfile.exists():
                    child = int(pidfile.read_text())
                    if child > 1:
                        try:
                            os.kill(child, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    @unittest.skipUnless(os.name == 'posix', 'Anonymous-pipe selectors require POSIX')
    def test_nonblocking_selector_tolerates_transient_interruptions(self):
        child = [sys.executable, '-c', 'import os; os.write(1,b"ok"); os.write(2,b"note")']
        original_select, original_read = embedding.selectors.DefaultSelector.select, os.read
        select_calls, read_calls = [], []
        def interrupted_select(selector, timeout=None):
            select_calls.append(timeout)
            if len(select_calls) == 1:
                raise InterruptedError('signal')
            return original_select(selector, timeout)
        def interrupted_read(fd, size):
            read_calls.append(fd)
            if len(read_calls) == 1:
                raise BlockingIOError('retry')
            return original_read(fd, size)
        process = subprocess.Popen(child, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with patch.object(embedding.selectors.DefaultSelector, 'select', autospec=True, side_effect=interrupted_select), \
                 patch.object(embedding.os, 'read', side_effect=interrupted_read):
                self.assertEqual(embedding._selected_pipes(process, 10, monotonic()+3), (b'ok', b'note'))
            self.assertEqual(process.wait(timeout=3), 0)
            self.assertGreaterEqual(len(select_calls), 2)
            self.assertGreaterEqual(len(read_calls), 2)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()

    @unittest.skipUnless(os.name == 'posix', 'Anonymous-pipe selectors require POSIX')
    def test_selector_registration_and_reads_clean_up_without_waiting_for_a_child(self):
        child_code = 'import time; time.sleep(10)'
        create = subprocess.Popen
        for fail_on in ('register-first', 'register-second', 'select', 'read'):
            with self.subTest(fail_on=fail_on):
                children = []
                def remember(*args, **kwargs):
                    process = create(*args, **kwargs)
                    children.append(process)
                    return process
                registered = 0
                def fail_registration(selector, fileobj, events, data=None):
                    nonlocal registered
                    registered += 1
                    if fail_on == f'register-{("first", "second")[registered - 1]}':
                        raise OSError('fixture registration failure')
                    return original_registration(selector, fileobj, events, data)
                original_registration = embedding.selectors.DefaultSelector.register
                command = [sys.executable, '-c', child_code if fail_on != 'read' else 'import os,time; os.write(1,b"x"); time.sleep(10)']
                def read_failure(fd, size):
                    if children and fd in (children[0].stdout.fileno(), children[0].stderr.fileno()):
                        raise OSError('fixture read failure')
                    return original_read(fd, size)
                original_read = os.read
                with patch.object(embedding.subprocess, 'Popen', side_effect=remember), \
                     patch.object(embedding.selectors.DefaultSelector, 'register', autospec=True, side_effect=fail_registration):
                    if fail_on == 'select':
                        fail = patch.object(embedding.selectors.DefaultSelector, 'select', side_effect=OSError('fixture select failure'))
                    elif fail_on == 'read':
                        fail = patch.object(embedding.os, 'read', side_effect=read_failure)
                    else:
                        fail = nullcontext()
                    with fail, self.assertRaisesRegex(embedding.EmbeddingError, 'fixture .* failure'):
                        embedding._run(command, '测试', 1024)
                process, = children
                self.assertIsNotNone(process.poll())
                self.assertTrue(process.stdout.closed and process.stderr.closed)

    def test_fallback_reader_preserves_limits_and_output(self):
        commands = [
            ([sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"out"); sys.stderr.buffer.write(b"err")'], (b'out', b'err')),
            ([sys.executable, '-c', 'print("x" * 20)'], None),
        ]
        with patch.object(embedding, '_PLATFORM', 'nt'):
            for command, expected in commands:
                with self.subTest(command=command):
                    if expected is None:
                        with self.assertRaisesRegex(embedding.EmbeddingError, '超过输出上限'):
                            embedding._run(command, '测试', 4)
                    else:
                        self.assertEqual(embedding._run(command, '测试', 4), expected)

    def test_pipe_reader_failure_reaps_child_before_joining(self):
        for name in ('stdout', 'stderr'):
            with self.subTest(pipe=name):
                process = Mock(stdout=object(), stderr=object())
                success, failure = Mock(), Mock()
                success.result.return_value = b''
                failure.result.side_effect = OSError('pipe read failed')
                readers = Mock()
                readers.submit.side_effect = (failure, success) if name == 'stdout' else (success, failure)

                @contextmanager
                def reader_group():
                    try:
                        yield readers
                    finally:
                        process.kill.assert_called_once()

                with patch.object(embedding.subprocess, 'Popen', return_value=nullcontext(process)), \
                     patch.object(embedding, 'ThreadPoolExecutor', return_value=reader_group()), \
                 patch.object(embedding, '_PLATFORM', 'nt'):
                    with self.assertRaisesRegex(embedding.EmbeddingError, 'pipe read failed'):
                        embedding._run(['ffmpeg'], '测试', 1024)
                process.wait.assert_not_called()
                process.kill.assert_called_once()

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
                     patch.object(embedding, 'ThreadPoolExecutor', return_value=reader_group()), \
                 patch.object(embedding, '_PLATFORM', 'nt'):
                    with self.assertRaisesRegex(RuntimeError, 'reader could not start'):
                        embedding._run(['ffmpeg'], '测试', 1024)
                process.wait.assert_not_called()
                process.kill.assert_called_once()

    def test_fallback_pool_construction_failure_reaps_once(self):
        process = Mock(stdout=object(), stderr=object())
        with patch.object(embedding.subprocess, 'Popen', return_value=nullcontext(process)), \
             patch.object(embedding, '_PLATFORM', 'nt'), \
             patch.object(embedding, 'ThreadPoolExecutor', side_effect=RuntimeError('worker init failed')):
            with self.assertRaisesRegex(RuntimeError, 'worker init failed'):
                embedding._run(['ffmpeg'], '测试', 1024)
        process.kill.assert_called_once()

    def test_fallback_wait_failure_reaps_once(self):
        process = Mock()
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        process.wait.side_effect = subprocess.TimeoutExpired(['fixture'], 1)
        stdout, stderr = Mock(), Mock()
        stdout.result.return_value, stderr.result.return_value = b'', b''
        pool = Mock()
        pool.__enter__ = Mock(return_value=pool)
        pool.__exit__ = Mock(return_value=False)
        pool.submit.side_effect = (stdout, stderr)
        with patch.object(embedding.subprocess, 'Popen', return_value=process), \
             patch.object(embedding, 'ThreadPoolExecutor', return_value=pool), patch.object(embedding, '_PLATFORM', 'nt'):
            with self.assertRaisesRegex(embedding.EmbeddingError, '超时'):
                embedding._run(['fixture'], '测试', 1024)
        process.kill.assert_called_once()

    def test_pipe_reads_and_process_exit_share_one_timeout_budget(self):
        process = Mock()
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        process.wait.return_value = 0
        stdout, stderr = Mock(), Mock()
        stdout.result.return_value, stderr.result.return_value = b'video', b''
        pool = Mock()
        pool.__enter__ = Mock(return_value=pool)
        pool.__exit__ = Mock(return_value=False)
        pool.submit.side_effect = (stdout, stderr)
        with patch.object(embedding.subprocess, 'Popen', return_value=process), \
             patch.object(embedding, 'ThreadPoolExecutor', return_value=pool), \
             patch.object(embedding, '_PLATFORM', 'nt'), \
             patch.object(embedding, 'monotonic', side_effect=(0, 1, 4, 7)), \
             patch.object(embedding, '_MEDIA_TIMEOUT_SECONDS', 10):
            self.assertEqual(embedding._run(['ffmpeg'], '测试', 1024), (b'video', b''))
        stdout.result.assert_called_once_with(timeout=9)
        stderr.result.assert_called_once_with(timeout=6)
        process.wait.assert_called_once_with(timeout=3)
        process.kill.assert_not_called()

    def test_generated_rgb_frame_bytes_survive_payload_assembly(self):
        unit = embedding._FRAME_BYTES
        pts = (12_345, 1_543_210, 2_012_345, 3_234_567)
        for count in (1, 2, len(pts)):
            with self.subTest(count=count):
                blocks = [bytes([i, i+3, 255-i]) * (unit // 3) for i in range(count)]
                output = b''.join(blocks)
                notices = b''.join(f'[Parsed_showinfo_0] n: {i} pts: {value} rest\n'.encode()
                                   for i, value in enumerate(pts[:count]))
                with patch.object(embedding, '_run', return_value=(output, notices)):
                    frames = embedding._frames(['ffmpeg'], 0, 4000)
                self.assertEqual(frames, [(f'00:{i:02d} ', embedding._PPM_HEADER + block)
                                          for i, block in enumerate(blocks)])
                self.assertTrue(all(type(frame) is bytes for _, frame in frames))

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
