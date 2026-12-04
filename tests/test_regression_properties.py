"""Generated contracts for release packaging, media identity, and scan intervals."""
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

try:
    from hypothesis import example, given, settings, strategies as st
    import yaml
    import z3
except ImportError as exc:
    raise unittest.SkipTest('install requirements-properties.txt to run the property suite') from exc

from cueback import catalog, embedding
from cueback.media import file_signature, inspect_handle, inspect_path, pin_source
from cueback.server import byte_range

ROOT = Path(__file__).resolve().parents[1]


class HistoricalRegressions(unittest.TestCase):
    def test_each_mac_installer_matrix_row_retains_the_application_bundle(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/desktop.yml').read_text(encoding='utf-8'))
        for job in ('bundle', 'team-bundle'):
            matrix = workflow['jobs'][job]['strategy']['matrix']['include']
            apple = [row for row in matrix if row['target'].endswith('-apple-darwin')]
            self.assertTrue({'aarch64-apple-darwin', 'x86_64-apple-darwin'} <= {r['target'] for r in apple})
            for row in apple:
                with self.subTest(job=job, target=row['target']):
                    self.assertTrue({'app', 'dmg'} <= set(row['bundle'].split(',')))
                    self.assertTrue(row['artifact'].endswith('*.dmg'))

    @settings(max_examples=32, deadline=None)
    @given(name=st.text(alphabet='abcXYZ09片段é🎥', min_size=1, max_size=12), data=st.binary(max_size=4096))
    def test_path_handle_hash_and_model_agree_on_media_revision(self, name, data):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / ('clip-' + name + '.mp4')
            source.write_bytes(data)
            expected = file_signature(inspect_path(source))
            self.assertEqual(catalog._media_hash(source, expected), hashlib.sha256(data).hexdigest())
            with pin_source({'path': str(source), 'file_sig': expected}) as (clip, options):
                self.assertEqual(embedding._pinned_signature(options), expected)
                if os.name == 'nt':
                    self.assertEqual(clip['path'], embedding.WINDOWS_FD_INPUT)
                    self.assertEqual(file_signature(inspect_handle(options['stdin'])), expected)
                    self.assertEqual(options['stdin'].read(), data)
                else:
                    self.assertEqual(Path(clip['path']).read_bytes(), data)
                embedding._rewind_source(options)
            if os.name == 'nt':
                alias = source.with_name(source.name.swapcase())
                if alias.exists():  # Windows directories can also have per-directory case sensitivity.
                    self.assertEqual(file_signature(inspect_path(alias)), expected)
            fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
            original = inspect_path(source)
            for field in fields:
                changed = SimpleNamespace(**{key: getattr(original, key) + (key == field) for key in fields})
                with patch.object(catalog, 'inspect_handle', side_effect=[original, changed]), self.assertRaises(FileNotFoundError):
                    catalog._media_hash(source, expected)
            source.write_bytes(data + b'!')
            with self.assertRaises(FileNotFoundError):
                catalog._media_hash(source, expected)
            encoder = embedding._Encoder(Mock(), Mock(), 'fixture', 'ffmpeg', 'ffprobe')
            with patch.object(embedding, '_streams') as probe, self.assertRaises(embedding.EmbeddingError):
                encoder._encode_clip_for_catalog(source, 0, 1000, expected_file_sig=expected)
            probe.assert_not_called()


class IntervalContracts(unittest.TestCase):
    @given(duration=st.integers(min_value=1, max_value=8_000_000))
    @example(duration=15999)
    @example(duration=16000)
    @example(duration=16001)
    @example(duration=24001)
    def test_windows_match_the_closed_form(self, duration):
        last = max(0, duration - 16000)
        count = (last + 7999) // 8000
        expected = [(8000*i, 8000*i + 16000) for i in range(count)] + [(last, duration)]
        self.assertEqual(list(catalog._windows(duration)), expected)

    def test_window_geometry_has_no_integer_counterexample(self):
        # Match range(0, last, 8000) followed by (last, duration).
        duration, i = z3.Ints('duration i')
        last = z3.If(duration > 16000, duration - 16000, 0)
        count = (last + 7999) / 8000
        start = lambda k: z3.If(k < count, k * 8000, last)
        end = lambda k: z3.If(k < count, k * 8000 + 16000, duration)
        solver = z3.Solver()
        solver.add(duration > 0, i >= 0, i <= count)
        properties = [start(0) == 0, end(count) == duration,
                      start(i) >= 0, start(i) < end(i), end(i) <= duration,
                      end(i) - start(i) <= 16000,
                      z3.Implies(i < count, z3.And(start(i) < start(i+1), start(i+1) <= end(i)))]
        solver.add(z3.Not(z3.And(*properties)))
        self.assertEqual(solver.check(), z3.unsat)

    @given(size=st.integers(1, 100_000), a=st.integers(0, 200_000), b=st.integers(0, 200_000))
    def test_http_ranges_match_python_half_open_intervals(self, size, a, b):
        for header, left, right in ((f'bytes={a}-{b}', a, min(size, b+1)),
                                    (f'bytes={a}-', a, size),
                                    (f'bytes=-{b}', max(0, size-b), size)):
            if left < right:
                self.assertEqual(byte_range(header, size), (left, right, True))
            else:
                with self.assertRaises(ValueError):
                    byte_range(header, size)
