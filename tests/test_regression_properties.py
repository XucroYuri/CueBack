"""Generated contracts for release packaging, media identity, and scan intervals."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from decimal import Decimal
from email.message import Message
from fractions import Fraction
from http.cookiejar import CookieJar
from io import BytesIO
from itertools import permutations
import hashlib
import http.client
import json
import math
import os
import socket
import struct
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote, urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

try:
    from hypothesis import example, given, settings, strategies as st
    import yaml
    import z3
except ImportError as exc:
    raise unittest.SkipTest('install requirements-properties.txt to run the property suite') from exc

from cueback import catalog, embedding, media
from cueback.access import Access, Principal, digest
from cueback.grants import _fingerprint as policy_fingerprint
from cueback.catalog import Catalog
from cueback.media import file_signature, inspect_handle, inspect_path, pin_source
from cueback.server import APIError, Application, Handler, Server, byte_range, full_manager, valid_directory_path

ROOT = Path(__file__).resolve().parents[1]


def _team_config(root, token):
    config = root / 'team.json'
    config.write_text(json.dumps({'roots': [], 'users': [
        {'name': 'admin', 'token_sha256': digest(token), 'libraries': ['*'], 'manage': True},
    ]}), encoding='utf-8')
    return config


@contextmanager
def _serving(app):
    with closing(app), Server(('127.0.0.1', 0), app) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def _request(server, method, path, body=None, headers=None):
    fields = dict(headers or {})
    if body is not None:
        fields['Content-Type'] = 'application/json'
        body = json.dumps(body).encode()
    with closing(http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)) as conn:
        conn.request(method, path, body, fields)
        with conn.getresponse() as response:
            return response.status, response.headers, response.read()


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
                metadata = Mock(side_effect=[original, changed])
                with patch.object(catalog, 'inspect_handle', metadata), patch.object(media, 'inspect_handle', metadata), \
                     self.assertRaises(FileNotFoundError):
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

    def test_the_last_window_is_not_padded_to_sixteen_seconds(self):
        duration = z3.Int('duration')
        last = z3.If(duration > 16_000, duration - 16_000, 0)
        length = duration - last
        solver = z3.Solver()
        solver.add(duration > 0)
        solver.add(z3.Not(z3.And(
            length >= 1, length <= 16_000,
            length == z3.If(duration < 16_000, duration, 16_000))))
        self.assertEqual(solver.check(), z3.unsat)
        self.assertEqual(list(catalog._windows(1_000)), [(0, 1_000)])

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


_STREAM_TICKS = st.tuples(st.sampled_from((3, 7, 24, 1000, 48000, 90000)),
                          st.integers(-100_000, 100_000), st.integers(1, 1_000_000))


class StreamDurationContracts(unittest.TestCase):
    def probe_duration(self, streams, start):
        payload = {'streams': streams, 'format': {'start_time': start, 'format_name': 'mov'}}
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve() / 'fixture.mp4'
            source.touch()
            with patch.object(catalog, 'executable', return_value='ffprobe'), \
                 patch.object(catalog.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(payload))):
                return catalog._duration_ms(source)

    @given(video=_STREAM_TICKS, audio=_STREAM_TICKS, report_origin=st.booleans())
    @example(video=(3, 22, 12), audio=(48000, 352000, 192000), report_origin=True)
    def test_exact_stream_origin_survives_container_rounding(self, video, audio, report_origin):
        streams = [dict(codec_type=kind, time_base=f'1/{rate}', start_pts=pts, duration_ts=ticks)
                   for kind, (rate, pts, ticks) in (('video', video), ('audio', audio))]
        streams += [dict(codec_type='video', disposition={'attached_pic': 1}, time_base='1/1',
                         start_pts=-500_000, duration_ts=1_000_000)]
        starts = [Fraction(pts, rate) for rate, pts, _ in (video, audio)]
        stops = [Fraction(pts + ticks, rate) for rate, pts, ticks in (video, audio)]
        origin = min(starts)
        ticks_at_microseconds = round(origin * 1_000_000)
        rounded = format(Decimal(ticks_at_microseconds).scaleb(-6), 'f') if report_origin else None
        self.assertEqual(self.probe_duration(streams, rounded), math.ceil(1000 * (max(stops) - origin)))

    def test_rounded_origin_can_add_a_millisecond_before_the_pts_fix(self):
        milliseconds = z3.Int('exact_milliseconds')
        earlier_by_seconds = z3.Real('earlier_by_seconds')
        rounded_length = z3.ToReal(milliseconds) + 1000 * earlier_by_seconds
        solver = z3.Solver()
        solver.add(milliseconds > 0, earlier_by_seconds > 0, earlier_by_seconds <= z3.Q(1, 1_000_000),
                   -z3.ToInt(-rounded_length) != milliseconds + 1)
        self.assertEqual(solver.check(), z3.unsat)

        stream = dict(codec_type='video', time_base='1/3', start_pts=22, duration_ts=12)
        rounded = '7.333333'
        old_duration = math.ceil(1000 * (Fraction(34, 3) - Fraction(rounded)))
        self.assertEqual(old_duration, 4001)
        self.assertEqual(self.probe_duration([stream], rounded), 4000)

    def test_container_origin_outside_one_microsecond_is_kept(self):
        stream = dict(codec_type='video', time_base='1/1000000', start_pts=7_000_000, duration_ts=4_000_000)
        self.assertEqual(self.probe_duration([stream], '6.999999'), 4000)
        self.assertEqual(self.probe_duration([stream], '6.999998'), 4001)

    @given(rate=st.sampled_from((4, 8, 10, 20, 25, 40)), frame_count=st.integers(4, 300),
           omitted_tail_frames=st.integers(1, 3))
    @example(rate=4, frame_count=44, omitted_tail_frames=2)
    def test_vfr_metadata_ends_one_tick_after_the_last_presentation(self, rate, frame_count,
                                                                  omitted_tail_frames):
        # The supplied stream duration includes one tick for the last sparse presentation.
        endpoint = 1000 * frame_count // rate

        def duration(last_frame):
            stream = dict(codec_type='video', time_base=f'1/{rate}', start_pts=0, duration_ts=last_frame + 1)
            return self.probe_duration([stream], '0.000000')

        self.assertEqual(duration(frame_count - 1), endpoint)
        self.assertEqual(duration(frame_count - 1 - omitted_tail_frames),
                         endpoint - (1000 // rate) * omitted_tail_frames)


class FastSeekContracts(unittest.TestCase):
    @given(first_ms=st.integers(min_value=0, max_value=100_000_000),
           format_name=st.sampled_from(('mov,mp4,m4a', ' mj2 ', 'matroska,webm', 'mpegts')),
           origin=st.sampled_from(('0.000000', '5.000000', '-0.041667', 'N/A')))
    @example(first_ms=1999, format_name='mov,mp4,m4a', origin='0.000000')
    @example(first_ms=2001, format_name='mov,mp4,m4a', origin='0.000000')
    def test_fast_and_conservative_seek_arguments_reach_the_requested_time(self, first_ms, format_name, origin):
        clip = {'path': 'fixture.mp4'}
        info = {'format_name': format_name, 'start_time': origin}
        with patch.object(media, '_probe_format', return_value=info) as probe:
            preroll = media._seek_preroll(clip, {}, first_ms)
        if first_ms < 2000:
            probe.assert_not_called()
        else:
            probe.assert_called_once()
        fast_path = (first_ms >= 2000 and format_name in ('mov,mp4,m4a', ' mj2 ') and origin == '0.000000')
        self.assertEqual(preroll is not None, fast_path)
        with patch.object(media, 'executable', return_value='ffmpeg'):
            command = media.conversion(clip, first_ms, seek_preroll_ms=preroll)
        offsets = [i for i, argument in enumerate(command) if argument == '-ss']
        milliseconds = [1000 * Fraction(command[i + 1]) for i in offsets]
        self.assertEqual(sum(milliseconds), first_ms)
        input_position = command.index('-i')
        if fast_path:
            before, after = offsets
            self.assertLess(before, input_position)
            self.assertGreater(after, input_position)
            self.assertGreaterEqual(milliseconds[0], 1000)
            self.assertEqual(milliseconds[0] % 1000, 0, 'input seek must start on a whole second')
            self.assertTrue(1000 <= milliseconds[1] < 2000)
        else:
            only, = offsets
            self.assertGreater(only, input_position)

    def test_whole_second_rebasing_preserves_the_24_fps_frame_grid(self):
        milliseconds = z3.Int('seek_milliseconds')
        on_grid = (24 * milliseconds) % 1000 == 0
        solver = z3.Solver()
        solver.add(milliseconds >= 0, on_grid != (milliseconds % 125 == 0))
        self.assertEqual(solver.check(), z3.unsat)
        solver = z3.Solver()
        solver.add(milliseconds >= 0, milliseconds % 1000 == 0, z3.Not(on_grid))
        self.assertEqual(solver.check(), z3.unsat)
        # A fixed one-second preroll can preserve the sum while shifting the frame grid.
        naive_seek = 2001 - 1000
        self.assertNotEqual(Fraction(24 * naive_seek, 1000).denominator, 1)


def _rank(lexical, similarity):
    """Same arithmetic as the SQL ORDER BY in catalog._ranked_rows."""
    if lexical > 0:
        return lexical + 0.9 * max(0.0, 0.0 if similarity is None else similarity)
    return 0.9 * similarity


class RankingContracts(unittest.TestCase):
    def test_exact_phrase_outranks_every_visual_only_hit(self):
        supported, visual = z3.Reals('supported visual')
        exact = 1 + z3.Q(9, 10) * z3.If(supported > 0, supported, 0)
        lone = z3.Q(9, 10) * visual
        solver = z3.Solver()
        solver.add(supported >= -1, supported <= 1, visual > 0, visual <= 1, exact <= lone)
        self.assertEqual(solver.check(), z3.unsat)
        scorer = catalog._lexical_scorer('窗边的两人')
        self.assertEqual(scorer('窗边的两人靠近'), 1.0)

    def test_partial_lexical_hit_can_rank_below_a_visual_match(self):
        # The full phrase is absent, so one of two terms scores 0.375. A lone
        # visual match of cosine 0.9 scores 0.81 and therefore ranks higher.
        self.assertEqual(catalog._lexical_scorer('blue train')('blue platform'), 0.375)
        self.assertLess(_rank(0.375, None), _rank(0.0, 0.9))

    def test_negative_similarity_cannot_lower_a_lexical_hit(self):
        lexical, similarity = z3.Reals('lexical similarity')
        supported = z3.If(similarity > 0, similarity, 0)
        score = lexical + z3.Q(9, 10) * supported
        lowered = z3.Solver()
        lowered.add(lexical > 0, lexical <= 1, similarity >= -1, similarity <= 1, score < lexical)
        self.assertEqual(lowered.check(), z3.unsat)
        self.assertEqual(_rank(1.0, -1.0), 1.0)
        self.assertLess(_rank(0.0, -1.0), 0.0)

    def test_retained_windows_need_not_be_pairwise_disjoint(self):
        # Half-overlap suppression does not imply disjoint intervals.
        self.assertFalse(catalog._overlaps(9_000, 19_000, ((0, 10_000),)))
        self.assertTrue(catalog._overlaps(5_000, 15_000, ((0, 10_000),)))

    def test_overlap_rule_is_symmetric_and_keeps_nested_intervals(self):
        a0, a1, b0, b1 = z3.Ints('a0 a1 b0 b1')

        def overlaps(x0, x1, y0, y1):
            overlap = z3.If(x1 < y1, x1, y1) - z3.If(x0 > y0, x0, y0)
            shorter = z3.If(x1 - x0 < y1 - y0, x1 - x0, y1 - y0)
            return 2 * overlap >= shorter

        solver = z3.Solver()
        solver.add(a0 < a1, b0 < b1, overlaps(a0, a1, b0, b1) != overlaps(b0, b1, a0, a1))
        self.assertEqual(solver.check(), z3.unsat)
        nested = z3.Solver()
        nested.add(a0 <= b0, b1 <= a1, b0 < b1, z3.Not(overlaps(a0, a1, b0, b1)))
        self.assertEqual(nested.check(), z3.unsat)

    @given(a=st.integers(0, 50_000), b=st.integers(1, 50_000),
           c=st.integers(0, 50_000), d=st.integers(1, 50_000))
    def test_overlap_implementation_matches_the_integer_rule(self, a, b, c, d):
        start, end = a, a + b
        left, right = c, c + d
        overlap = min(end, right) - max(start, left)
        expected = overlap > 0 and 2 * overlap >= min(end - start, right - left)
        self.assertEqual(catalog._overlaps(start, end, ((left, right),)), expected)

    def test_overlap_relation_is_not_transitive(self):
        self.assertTrue(catalog._overlaps(5, 15, ((0, 10),)))
        self.assertTrue(catalog._overlaps(10, 20, ((5, 15),)))
        self.assertFalse(catalog._overlaps(10, 20, ((0, 10),)))

    def test_preview_preroll_is_at_most_three_seconds(self):
        start = z3.Int('start')
        play = z3.If(start >= 3000, start - 3000, 0)
        bounds = z3.Solver()
        bounds.add(start >= 0, z3.Or(play < 0, play > start, start - play > 3000))
        self.assertEqual(bounds.check(), z3.unsat)
        shorter = z3.Solver()
        shorter.add(start >= 0, start - play < 3000)
        self.assertEqual(shorter.check(), z3.sat)
        row = {'kind': 'window', 'start_ms': 1000, 'end_ms': 2000, 'duration_ms': 5000,
               'id': 'clip', 'library_id': 'library', 'asset_id': 'asset',
               'revision': 'revision', 'title': 'title', 'evidence': 'window'}
        self.assertEqual(catalog._result(row)['play_start_ms'], 0)


class SearchScopeContracts(unittest.TestCase):
    def test_catalog_does_not_encode_before_any_vector_exists(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'media'
            media.mkdir()
            (media / 'scene.mp4').write_bytes(b'not a decoded movie')
            library = Catalog(root / 'data')
            library_id = library.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                self.assertEqual(library.scan(library_id)['asset_count'], 1)
            encoder = Mock(fingerprint='no-vectors')
            hits = library.search('scene', [library_id], 5, encoder)
            encoder.encode_query.assert_not_called()
            self.assertTrue(hits)

    def test_empty_library_list_means_none_in_catalog_and_all_over_http(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'media'
            media.mkdir()
            app = Application(root / 'data')
            library_id = app.catalog.add_library(str(media))['id']
            with _serving(app) as server:
                client = build_opener(HTTPCookieProcessor(CookieJar()))
                with client.open(server.public_url + '/launch?' + urlencode({'ticket': app.access.ticket}), timeout=5) as page:
                    self.assertEqual(page.status, 200)
                with patch.object(app.catalog, 'search', return_value=[]) as search:
                    request = Request(server.public_url + '/api/search',
                                      data=json.dumps({'query': '蓝色', 'library_ids': []}).encode(),
                                      headers={'Content-Type': 'application/json'})
                    with client.open(request, timeout=5) as response:
                        self.assertEqual(response.status, 200)
                self.assertEqual(search.call_args.args[1], [library_id])
            encoder = Mock(fingerprint='unused')
            self.assertEqual(Catalog(root / 'data').search('蓝色', [], 5, encoder), [])
            encoder.encode_query.assert_not_called()

    def test_duplicate_ids_search_once_but_unknown_ids_differ_by_api(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            (media / 'scene.mp4').write_bytes(b'scope-fixture')
            token = 'scope-token'
            config = root / 'team.json'
            config.write_text(json.dumps({'roots': [str(media)], 'users': [
                {'name': 'owner', 'token_sha256': digest(token), 'libraries': ['*'], 'manage': True},
                {'name': 'none', 'token_sha256': digest('no-library-token'), 'libraries': []},
            ]}), encoding='utf-8')
            app = Application(root / 'data', config)
            library_id = app.catalog.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                app.catalog.scan(library_id)
            self.assertEqual(len(app.catalog.search('', [library_id, library_id], 5)), 1)
            with self.assertRaises(KeyError):
                app.catalog.search('', ['missing-library'], 5)
            with _serving(app) as server:
                status, _, payload = _request(server, 'POST', '/api/search', {'query': '', 'library_ids': [library_id]},
                                              {'Authorization': 'Bearer no-library-token'})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(payload)['results'], [])


class LexicalScoreContracts(unittest.TestCase):
    def test_nonempty_scores_stay_between_zero_and_one(self):
        covered, total = z3.Ints('covered total')
        partial = z3.Q(3, 4) * z3.ToReal(covered) / z3.ToReal(total)
        bounds = z3.Solver()
        bounds.add(total >= 1, covered >= 0, covered <= total,
                   z3.Or(partial < 0, partial > z3.Q(3, 4)))
        self.assertEqual(bounds.check(), z3.unsat)
        phrase = z3.Solver()
        phrase.add(z3.Q(3, 4) >= 1)
        self.assertEqual(phrase.check(), z3.unsat)

    @given(query=st.text(max_size=12), title=st.text(max_size=24))
    @example(query='blue train', title='blue training')
    @example(query='ＢＬＵＥ　Ｔｒａｉｎ', title='Ablue  training')
    def test_generated_scores_match_the_proven_cases(self, query, title):
        score = catalog._lexical_scorer(query)(title)
        phrase = catalog._normalized(query)
        if not phrase:
            self.assertEqual(score, 1.0)
        elif phrase in catalog._normalized(title):
            self.assertEqual(score, 1.0)
        else:
            self.assertGreaterEqual(score, 0.0)
            self.assertLessEqual(score, 0.75)

    def test_equal_title_hits_use_clip_id_to_break_ties_at_the_limit(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            folders = [root / name for name in ('a', 'b', 'c')]
            for folder in folders:
                folder.mkdir()
                (folder / 'blue training.mp4').write_bytes(folder.name.encode())

            builds = []
            for build, order in enumerate((folders, folders[::-1])):
                library = Catalog(root / f'data-{build}')
                ids = [library.add_library(str(folder))['id'] for folder in order]
                with patch('cueback.catalog._duration_ms', return_value=1000):
                    for library_id in ids:
                        library.scan(library_id)
                expected = sorted(library.search('', [library_id], 1)[0]['id'] for library_id in ids)
                self.assertEqual(len(set(expected)), 3)
                builds.append(expected)
                for scope in permutations(ids):
                    with self.subTest(build=build, scope=scope):
                        hits = library.search('Blue Train', list(scope), 2)
                        self.assertEqual([hit['kind'] for hit in hits], ['title', 'title'])
                        self.assertEqual([hit['id'] for hit in hits], expected[:2])
            self.assertEqual(builds[0], builds[1])

    def test_blank_scorer_matches_everything_but_search_does_not_use_it(self):
        self.assertEqual(catalog._lexical_scorer('   ')('任意片名'), 1.0)
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'media'
            media.mkdir()
            (media / 'scene.mp4').write_bytes(b'fixture')
            library = Catalog(root / 'data')
            library_id = library.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                library.scan(library_id)
            encoder = Mock(fingerprint='blank-query')
            hits = library.search('   ', [library_id], 5, encoder)
            encoder.encode_query.assert_not_called()
            self.assertEqual([hit['kind'] for hit in hits], ['window'])


def _candidate(**values):
    values.setdefault('library_id', 'library')
    values.setdefault('revision', 'revision')
    values.setdefault('title', 'title')
    values.setdefault('duration_ms', 60_000)
    values.setdefault('evidence', 'window')
    values.setdefault('kind', 'window')
    values.setdefault('lex', 0)
    values.setdefault('similarity', 1)
    return values


class ResultBoundContracts(unittest.TestCase):
    def test_clamped_cosine_stays_inside_the_unit_interval(self):
        dot = z3.Real('dot')
        clamped = z3.If(dot > 1, z3.RealVal(1), z3.If(dot < -1, z3.RealVal(-1), dot))
        outside = z3.Solver()
        outside.add(z3.Or(clamped < -1, clamped > 1))
        self.assertEqual(outside.check(), z3.unsat)

    def test_float32_rounding_can_exceed_one_before_clamping(self):
        value = 1 / 20_000
        stored = struct.unpack('<2f', struct.pack('<2f', value, math.sqrt(1 - value * value)))
        raw = math.fsum(item * item for item in stored)
        self.assertGreater(raw, 1.0)
        self.assertEqual(min(1.0, max(-1.0, raw)), 1.0)

    def test_overlap_removal_keeps_a_later_lower_ranked_window(self):
        rows = [
            _candidate(id='high', asset_id='film', start_ms=0, end_ms=10_000),
            _candidate(id='middle', asset_id='film', start_ms=5_000, end_ms=15_000),
            _candidate(id='later', asset_id='film', start_ms=20_000, end_ms=30_000),
        ]
        with patch('cueback.catalog._current_path', return_value=Path('scene.mp4')):
            selected = catalog._select_results(rows, '', 2)
        self.assertEqual([row['id'] for row in selected], ['high', 'later'])

    def test_one_asset_keeps_only_its_highest_ranked_overlapping_hit(self):
        rows = [
            _candidate(id='best', asset_id='film', start_ms=0, end_ms=10_000, similarity=0.9),
            _candidate(id='worse', asset_id='film', start_ms=1_000, end_ms=11_000, similarity=0.2),
            _candidate(id='other-film', asset_id='other', start_ms=0, end_ms=10_000, similarity=0.8),
        ]
        with patch('cueback.catalog._current_path', return_value=Path('scene.mp4')):
            selected = catalog._select_results(rows, 'query', 5)
        self.assertEqual([row['id'] for row in selected], ['best', 'other-film'])

    @given(limit=st.integers(1, 5),
           starts=st.lists(st.integers(0, 40_000), min_size=1, max_size=8),
           widths=st.lists(st.integers(1, 16_000), min_size=1, max_size=8))
    def test_selected_count_and_remaining_windows_obey_the_overlap_rule(self, limit, starts, widths):
        count = min(len(starts), len(widths))
        rows = [_candidate(id=f'clip-{index}', asset_id='film', start_ms=starts[index],
                           end_ms=starts[index] + widths[index]) for index in range(count)]
        with patch('cueback.catalog._current_path', return_value=Path('scene.mp4')):
            selected = catalog._select_results(rows, '', limit)
        self.assertLessEqual(len(selected), limit)
        ranges = [(row['start_ms'], row['end_ms']) for row in selected]
        for index, (start, end) in enumerate(ranges):
            self.assertFalse(catalog._overlaps(start, end, ranges[:index]))


def _manual_range_accepted(start, end, duration):
    try:
        catalog._manual_range(start, end, duration)
    except ValueError:
        return False
    return True


class ManualRangeContracts(unittest.TestCase):
    def test_accepted_ranges_have_exact_integer_bounds(self):
        start, end, duration = z3.Ints('start end duration')
        length = end - start
        accepted = z3.And(start >= 0, end >= 0, length >= 1, end <= duration, length <= 120_000)
        outside = z3.Solver()
        outside.add(accepted, z3.Not(z3.And(
            start >= 0, start < end, end <= duration, length >= 1, length <= 120_000)))
        self.assertEqual(outside.check(), z3.unsat)
        impossible = z3.Solver()
        impossible.add(duration < 1, accepted)
        self.assertEqual(impossible.check(), z3.unsat)

    def test_a_film_longer_than_two_minutes_cannot_be_one_manual_clip(self):
        self.assertFalse(_manual_range_accepted(0, 120_001, 120_001))
        self.assertTrue(_manual_range_accepted(0, 120_000, 120_001))
        with self.assertRaises(ValueError):
            catalog._manual_range(True, 2, 10)

    @given(start=st.integers(-10, 130_000), length=st.integers(-5, 130_000),
           extra=st.integers(0, 20_000))
    def test_generated_ranges_match_the_integer_predicate(self, start, length, extra):
        end = start + length
        duration = max(start, end, 0) + extra
        expected = (type(start) is int and type(end) is int and start >= 0 and end >= 0
                    and end - start >= 1 and end <= duration and end - start <= 120_000)
        self.assertEqual(_manual_range_accepted(start, end, duration), expected)


class AccessContracts(unittest.TestCase):
    def test_access_is_exactly_one_of_three_grants(self):
        wildcard, listed, workspace = z3.Bools('wildcard listed workspace')
        allowed = z3.Or(wildcard, listed, workspace)
        missing = z3.Solver()
        missing.add(wildcard, z3.Not(allowed))
        self.assertEqual(missing.check(), z3.unsat)
        extra = z3.Solver()
        extra.add(z3.Not(wildcard), z3.Not(listed), z3.Not(workspace), allowed)
        self.assertEqual(extra.check(), z3.unsat)

    def test_empty_grants_do_not_mean_every_library(self):
        user = Principal('editor', (), False)
        self.assertFalse(user.allows('library-a'))
        self.assertFalse(full_manager(user))
        scoped_admin = Principal('scoped-admin', ('library-a',), True)
        self.assertTrue(scoped_admin.allows('library-a'))
        self.assertFalse(scoped_admin.allows('library-b'))
        self.assertFalse(full_manager(scoped_admin))

    @given(library=st.text(min_size=1, max_size=24))
    def test_wildcard_allows_every_generated_library(self, library):
        admin = Principal('admin', ('*',), True)
        self.assertTrue(admin.fixed(library))
        self.assertTrue(admin.allows(library))
        self.assertTrue(full_manager(admin))
        delegated = Principal('editor', (), False, {library: 'root-key'})
        self.assertTrue(delegated.allows(library))
        self.assertFalse(delegated.allows(library + '-other'))
        self.assertFalse(full_manager(delegated))

    def test_a_media_root_allows_descendants_but_not_siblings(self):
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            allowed = base / 'allowed'
            child = allowed / 'child'
            sibling = base / 'sibling'
            child.mkdir(parents=True)
            sibling.mkdir()
            config = base / 'team.json'
            config.write_text(json.dumps({'roots': [str(allowed)], 'users': []}), encoding='utf-8')
            access = Access(config, base / 'grants.sqlite3')
            access.grant_root(child)
            access.grant_root(allowed)
            with self.assertRaises(PermissionError):
                access.grant_root(sibling)
            with self.assertRaises(PermissionError):
                access.grant_root(base)


class PolicyFingerprintContracts(unittest.TestCase):
    def test_dictionary_key_order_does_not_change_policy(self):
        first = {'b': 1, 'a': {'z': 2, 'y': 3}}
        second = {'a': {'y': 3, 'z': 2}, 'b': 1}
        self.assertEqual(policy_fingerprint(first), policy_fingerprint(second))
        self.assertEqual(len(policy_fingerprint(first)), 64)

    def test_list_order_changes_policy_even_when_the_set_is_equal(self):
        forward = {'users': [{'name': 'a', 'libraries': ['one', 'two']},
                             {'name': 'b', 'libraries': ['one']}]}
        reverse = {'users': [{'name': 'b', 'libraries': ['one']},
                             {'name': 'a', 'libraries': ['two', 'one']}]}
        self.assertNotEqual(policy_fingerprint(forward), policy_fingerprint(reverse))


class TokenContracts(unittest.TestCase):
    def test_digest_uses_exact_utf8_bytes(self):
        self.assertEqual(digest('Exact-Token'), hashlib.sha256(b'Exact-Token').hexdigest())
        self.assertEqual(len(digest('令牌')), 64)
        self.assertNotEqual(digest('Exact-Token'), digest('exact-token'))
        self.assertNotEqual(digest('Exact-Token'), digest('Exact-Token '))

    @given(token=st.text(min_size=1, max_size=80))
    def test_appending_a_space_changes_every_generated_digest(self, token):
        self.assertEqual(digest(token), digest(token))
        self.assertNotEqual(digest(token), digest(token + ' '))

    def test_case_whitespace_and_reuse_do_not_authenticate(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'Exact-Token'
            access = Access(_team_config(root, token), root / 'grants.sqlite3')
            self.assertIsNotNone(access.login(token))
            self.assertIsNone(access.login('exact-token'))
            self.assertIsNone(access.login(token + ' '))
            self.assertIsNone(access.login('x' * 4097))
            self.assertIsNone(access.login(True))
            personal = Access(None)
            ticket = personal.ticket
            self.assertIsNotNone(personal.login(ticket, launch=True))
            self.assertIsNone(personal.login(ticket, launch=True))

    def test_login_rejects_an_oversized_body_before_creating_a_session(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'login-token'
            app = Application(root / 'data', _team_config(root, token))
            with _serving(app) as server:
                self.assertEqual(_request(server, 'POST', '/api/session', {'token': 'x' * 70_000})[0], 413)
                self.assertEqual(_request(server, 'GET', '/api/session?token=' + token)[0], 401)
                self.assertEqual(_request(server, 'POST', '/api/session', {'token': ''})[0], 401)
                self.assertEqual(app.access.sessions, {})

    def test_logout_removes_only_the_cookie_session(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'logout-token'
            app = Application(root / 'data', _team_config(root, token))
            with _serving(app) as server:
                def login():
                    status, headers, _ = _request(server, 'POST', '/api/session', {'token': token})
                    self.assertEqual(status, 200)
                    return {'Cookie': headers['Set-Cookie'].split(';', 1)[0]}

                def capabilities(headers):
                    return _request(server, 'GET', '/api/capabilities', headers=headers)[0]

                first, second = login(), login()
                self.assertNotEqual(first, second)
                self.assertEqual((capabilities(first), capabilities(second)), (200, 200))
                status, headers, _ = _request(server, 'POST', '/api/logout', {}, first)
                self.assertEqual(status, 200)
                self.assertNotIn('Set-Cookie', headers)
                self.assertEqual(capabilities(first), 401)
                self.assertEqual(capabilities(second), 200)
                self.assertEqual(capabilities({'Authorization': 'Bearer ' + token}), 200)

    def test_a_launch_ticket_is_one_use_and_not_a_bearer_token(self):
        with TemporaryDirectory() as temp:
            app = Application(Path(temp).resolve() / 'data')
            ticket = app.access.ticket
            launch = '/launch?' + urlencode({'ticket': ticket})
            with _serving(app) as server:
                self.assertEqual(_request(server, 'POST', '/api/session', {'token': ticket})[0], 401)
                self.assertEqual(app.access.ticket, ticket)
                self.assertEqual(_request(server, 'GET', '/api/capabilities',
                                          headers={'Authorization': 'Bearer ' + ticket})[0], 401)
                self.assertEqual(_request(server, 'GET', '/launch?ticket=wrong&ticket=' + quote(ticket))[0], 401)
                self.assertEqual(app.access.ticket, ticket)
                status, headers, _ = _request(server, 'GET', launch)
                self.assertEqual(status, 303)
                self.assertEqual(headers['Location'], '/')
                cookie = headers['Set-Cookie'].split(';', 1)[0]
                self.assertIsNone(app.access.ticket)
                self.assertEqual(_request(server, 'GET', launch)[0], 401)
                self.assertEqual(_request(server, 'GET', '/api/capabilities', headers={'Cookie': cookie})[0], 200)

    def test_cross_site_writes_are_rejected_before_login(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'origin-fixture'
            app = Application(root / 'data', _team_config(root, token))
            with _serving(app) as server:
                def login(headers):
                    return _request(server, 'POST', '/api/session', {'token': token}, headers)[0]

                other = {'Origin': 'http://other.example'}
                self.assertEqual(login(other), 403)
                self.assertEqual(login({'Origin': server.public_url, 'Sec-Fetch-Site': 'cross-site'}), 403)
                self.assertEqual(app.access.sessions, {})
                self.assertEqual(login({'Origin': server.public_url, 'Sec-Fetch-Site': 'same-origin'}), 200)
                self.assertEqual(_request(server, 'GET', '/api/capabilities', headers=other)[0], 401)

    def test_a_fifth_concurrent_login_is_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'slot-token'
            app = Application(root / 'data', _team_config(root, token))
            with _serving(app) as server:
                entered, release = Barrier(5, timeout=5), Event()
                authenticate = app.access.login

                def paused_login(value):
                    entered.wait()
                    if not release.wait(5):
                        raise TimeoutError('login fixture was not released')
                    return authenticate(value)

                def login():
                    return _request(server, 'POST', '/api/session', {'token': token})[0]

                with patch.object(app.access, 'login', side_effect=paused_login), ThreadPoolExecutor(4) as pool:
                    attempts = [pool.submit(login) for _ in range(4)]
                    try:
                        entered.wait()
                        self.assertEqual(login(), 429)
                        self.assertEqual(app.access.sessions, {})
                    finally:
                        release.set()
                    self.assertEqual([attempt.result() for attempt in attempts], [200] * 4)
                self.assertEqual(len(app.access.sessions), 4)
                self.assertEqual(login(), 200)

    def test_a_session_lasts_exactly_twenty_four_hours(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'session-token'
            access = Access(_team_config(root, token), root / 'grants.sqlite3')
            now = 1_000_000
            with patch('cueback.access.time.monotonic', return_value=now):
                session = access.login(token)
            self.assertIsNotNone(session)
            expiry = now + 24 * 3600
            with patch('cueback.access.time.monotonic', return_value=expiry - 0.001):
                self.assertEqual(access.session(session).name, 'admin')
            with patch('cueback.access.time.monotonic', return_value=expiry):
                self.assertIsNone(access.session(session))

    def test_hex_case_is_normalized_but_duplicate_case_is_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'Config-Token'
            hashed = digest(token)
            config = root / 'team.json'
            config.write_text(json.dumps({'roots': [str(root)], 'users': [
                {'name': 'admin', 'token_sha256': hashed.upper(), 'libraries': ['*'], 'manage': True},
            ]}), encoding='utf-8')
            access = Access(config, root / 'grants.sqlite3')
            self.assertEqual(access.settings()['users'][0]['token_sha256'], hashed)
            self.assertIsNotNone(access.login(token))
            config.write_text(json.dumps({'roots': [str(root)], 'users': [
                {'name': 'one', 'token_sha256': hashed, 'libraries': []},
                {'name': 'two', 'token_sha256': hashed.upper(), 'libraries': []},
            ]}), encoding='utf-8')
            with self.assertRaises(RuntimeError):
                Access(config, root / 'other-grants.sqlite3')
            for body in (
                {'roots': [str(root)], 'users': [
                    {'name': 'admin', 'token_sha256': hashed, 'libraries': [], 'manage': 1}]},
                {'roots': ['films'], 'users': [
                    {'name': 'admin', 'token_sha256': hashed, 'libraries': []}]},
            ):
                config.write_text(json.dumps(body), encoding='utf-8')
                with self.subTest(roots=body['roots']), self.assertRaises(RuntimeError):
                    Access(config, root / 'rejected-grants.sqlite3').settings()

    def test_the_oldest_session_is_removed_at_the_4096_cap(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            token = 'capacity-token'
            access = Access(_team_config(root, token), root / 'grants.sqlite3')
            with patch('cueback.access.time.monotonic', return_value=1_000):
                sessions = [access.login(token) for _ in range(4096)]
                self.assertEqual(len(access.sessions), 4096)
                newest = access.login(token)
                self.assertEqual(len(access.sessions), 4096)
                self.assertIsNone(access.session(sessions[0]))
                self.assertEqual(access.session(sessions[1]).name, 'admin')
                self.assertEqual(access.session(newest).name, 'admin')


class DispatchGuardContracts(unittest.TestCase):
    def test_json_body_validation_depends_on_declared_length_and_media_type(self):
        def parse(payload, length=None, media_type=None, *, unique_keys=False):
            headers = Message()
            if length is not None:
                headers['Content-Length'] = str(length)
            if media_type is not None:
                headers['Content-Type'] = media_type
            request = SimpleNamespace(headers=headers, rfile=BytesIO(payload))
            return Handler.body(request, unique_keys=unique_keys)

        self.assertEqual(parse(b''), {})
        for payload, media_type, expected in ((b'{}', None, 415), (b'{}', 'text/plain', 415),
                                              (b'{}', 'application/json-patch', 415),
                                              (b'', 'text/plain', 415), (b'', 'application/json', 413)):
            with self.subTest(payload=payload, media_type=media_type):
                with self.assertRaises(APIError) as error:
                    parse(payload, len(payload), media_type)
                self.assertEqual(error.exception.status, expected)
        for media_type in ('application/json; charset=utf-8', 'APPLICATION/JSON'):
            with self.subTest(media_type=media_type):
                self.assertEqual(parse(b'{"count":2}', 11, media_type), {'count': 2})
        repeated = b'{"count":1,"count":2}'
        self.assertEqual(parse(repeated, len(repeated), 'application/json'), {'count': 2})
        with self.assertRaises(ValueError):
            parse(repeated, len(repeated), 'application/json', unique_keys=True)

    def test_head_reports_the_get_length_and_sends_no_page_bytes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for mode, config in [('personal', None), ('team', _team_config(root, 'header-fixture'))]:
                with self.subTest(mode=mode), _serving(Application(root / mode, config)) as server:
                    status, get_headers, page = _request(server, 'GET', '/')
                    self.assertEqual(status, 200)
                    self.assertIn(b'CueBack', page)
                    # A HEAD-aware HTTP client discards the body even if the handler writes it.
                    with socket.create_connection(server.server_address, timeout=5) as peer:
                        peer.sendall(f'HEAD / HTTP/1.0\r\nHost: {server.origin.netloc}\r\nConnection: close\r\n\r\n'.encode('ascii'))
                        with peer.makefile('rb') as stream:
                            self.assertEqual(stream.readline().split()[1], b'200')
                            headers = http.client.parse_headers(stream)
                            self.assertEqual(stream.read(), b'')
                    self.assertEqual(int(headers['Content-Length']), len(page))
                    self.assertEqual(headers['ETag'], get_headers['ETag'])
                    self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                    self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
                    self.assertEqual(headers['Cache-Control'], 'private, no-store')
                    self.assertEqual(headers['Cross-Origin-Resource-Policy'], 'same-origin')
                    policy = headers['Content-Security-Policy']
                    self.assertIn("frame-ancestors 'none'", policy)
                    self.assertIn("object-src 'none'", policy)
                    self.assertEqual('http://ipc.localhost' in policy, mode == 'personal')
                    if mode == 'team':
                        self.assertIn("connect-src 'self';", policy)


class FavoriteScopeContracts(unittest.TestCase):
    def test_revoking_library_access_hides_and_blocks_a_saved_clip(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            (media / 'scene.mp4').write_bytes(b'favorite-fixture')
            token = 'editor-token'
            config = root / 'team.json'

            def team(libraries):
                config.write_text(json.dumps({'roots': [str(media)], 'users': [
                    {'name': 'owner', 'token_sha256': digest(token), 'libraries': libraries},
                    {'name': 'other', 'token_sha256': digest('other-token'), 'libraries': ['*']},
                ]}), encoding='utf-8')

            team(['*'])
            app = Application(root / 'data', config)
            library_id = app.catalog.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                app.catalog.scan(library_id)
            clip_id = app.catalog.search('', [library_id], 1)[0]['id']
            team([library_id])
            with _serving(app) as server:
                owner = {'Authorization': 'Bearer ' + token}
                other = {'Authorization': 'Bearer other-token'}

                def favorites(headers):
                    status, _, payload = _request(server, 'GET', '/api/favorites', headers=headers)
                    self.assertEqual(status, 200)
                    return json.loads(payload)['ids']

                self.assertEqual(_request(server, 'POST', '/api/favorites', {'id': clip_id, 'saved': True}, owner)[0], 200)
                self.assertEqual(favorites(owner), [clip_id])
                self.assertEqual(favorites(other), [])
                team([])
                self.assertEqual(favorites(owner), [])
                self.assertEqual(_request(server, 'GET', f'/api/clips/{clip_id}/source', headers=owner)[0], 404)


class SubtitleContracts(unittest.TestCase):
    def test_retained_cues_stay_inside_the_film(self):
        start, raw_end, duration = z3.Ints('start raw_end duration')
        end = z3.If(raw_end < duration, raw_end, duration)
        retained = z3.And(start >= 0, raw_end >= 0, duration >= 0, start < end)
        outside = z3.Solver()
        outside.add(retained, z3.Not(z3.And(start >= 0, start < end, end <= duration)))
        self.assertEqual(outside.check(), z3.unsat)

    def test_late_markup_and_header_cues_are_not_preserved_verbatim(self):
        duration = 2_000
        kept = list(catalog._cue(['00:00:01,000 --> 00:00:09,000', '窗边'], duration))
        self.assertEqual(kept, [(1_000, duration, '窗边')])
        self.assertEqual(list(catalog._cue(['00:00:02,000 --> 00:00:03,000', '片尾之后'], duration)), [])
        self.assertEqual(list(catalog._cue(['00:00:00,000 --> 00:00:01,000', '<i></i>'], duration)), [])
        combined = ['WEBVTT', '00:00:00,500 --> 00:00:01,000', '同一块里的字幕']
        self.assertEqual(list(catalog._cue(combined, duration)), [])

    def test_one_fraction_digit_means_tenths_not_milliseconds(self):
        self.assertEqual(catalog._milliseconds('00:00:01.5'), 1_500)
        self.assertNotEqual(catalog._milliseconds('00:00:01.5'), 1_005)


class LibraryIdentityContracts(unittest.TestCase):
    def test_identifier_is_a_stable_sha256(self):
        first = catalog._id('library', '/影片')
        self.assertEqual(first, catalog._id('library', '/影片'))
        self.assertEqual(len(first), 64)
        self.assertNotEqual(first, catalog._id('library', '/影片/子目录'))

    def test_unicode_normalization_and_posix_case_do_not_share_an_identifier(self):
        composed = unicodedata.normalize('NFC', 'café')
        decomposed = unicodedata.normalize('NFD', 'café')
        self.assertNotEqual(composed, decomposed)
        self.assertNotEqual(catalog._id('library', composed), catalog._id('library', decomposed))
        if os.name != 'nt':
            self.assertEqual(os.path.normcase('Library'), 'Library')
            self.assertNotEqual(
                catalog._id('library', os.path.normcase('/Library')),
                catalog._id('library', os.path.normcase('/library')),
            )

    def test_registering_one_directory_twice_keeps_one_identifier(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'films'
            root.mkdir()
            library = Catalog(Path(temp).resolve() / 'data')
            first = library.add_library(str(root))
            second = library.add_library(str(root))
            self.assertEqual(first['id'], second['id'])
            self.assertEqual(library.libraries()[0]['id'], first['id'])


def _attachments(root):
    return {movie.name: [item.name for item in sidecars] for movie, sidecars in catalog._walk(root)}


class SubtitleAttachmentContracts(unittest.TestCase):
    def test_a_language_suffix_attaches_to_the_longest_existing_stem(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name in ('film.mp4', 'film.en.mp4', 'film.en.srt', 'film.srt', 'notes.srt'):
                (root / name).write_bytes(b'fixture')
            attached = _attachments(root)
            self.assertEqual(attached['film.en.mp4'], ['film.en.srt'])
            self.assertEqual(attached['film.mp4'], ['film.srt'])
            self.assertNotIn('notes.srt', attached['film.mp4'] + attached['film.en.mp4'])

    def test_a_sidecar_does_not_cross_directories_or_shorter_prefixes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / 'film.mp4').write_bytes(b'fixture')
            nested = root / 'film'
            nested.mkdir()
            (nested / 'film.srt').write_bytes(b'fixture')
            self.assertEqual(_attachments(root)['film.mp4'], [])
            self.assertEqual(_attachments(root), {'film.mp4': []})

    def test_extension_matching_ignores_case_but_not_unknown_types(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name in ('Film.MP4', 'Film.VTT', 'notes.txt', 'archive.mp4.bak'):
                (root / name).write_bytes(b'fixture')
            self.assertEqual(_attachments(root), {'Film.MP4': ['Film.VTT']})


class PathBoundaryContracts(unittest.TestCase):
    def test_parent_segments_are_rejected_before_normalization(self):
        parent = Path('/films/../private')
        self.assertFalse(valid_directory_path(parent))
        self.assertEqual(parent.resolve(), Path('/private').resolve())
        with self.assertRaises(FileNotFoundError):
            catalog._current_path({'relpath': '../private.mp4', 'root': '/films',
                                   'file_sig': 'unused'})

    def test_a_name_containing_dots_is_not_a_parent_segment(self):
        accepted = Path('/films/episode..1')
        self.assertTrue(valid_directory_path(accepted))
        self.assertNotIn('..', accepted.parts)
        self.assertFalse(valid_directory_path(Path('films/episode..1')))


class ClipIdentityContracts(unittest.TestCase):
    def test_clip_identity_changes_when_any_component_changes(self):
        base = catalog._id('asset', 'revision', 'window', 0, 16_000)
        self.assertEqual(base, catalog._id('asset', 'revision', 'window', 0, 16_000))
        for parts in (('other', 'revision', 'window', 0, 16_000),
                      ('asset', 'next', 'window', 0, 16_000),
                      ('asset', 'revision', 'subtitle', 0, 16_000),
                      ('asset', 'revision', 'window', 1, 16_000),
                      ('asset', 'revision', 'window', 0, 16_001)):
            self.assertNotEqual(base, catalog._id(*parts))

    def test_rewriting_a_file_retires_the_previous_clip_id(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            source = media / 'scene.mp4'
            source.write_bytes(b'first-bytes')
            library = Catalog(root / 'data')
            library_id = library.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                library.scan(library_id)
                old = library.search('', [library_id], 1)[0]['id']
                source.write_bytes(b'replaced-bytes')
                library.scan(library_id)
                new = library.search('', [library_id], 1)[0]['id']
            self.assertNotEqual(old, new)
            with self.assertRaises(KeyError):
                library.resolve(old)
            self.assertEqual(library.resolve(new)['revision'],
                             hashlib.sha256(b'replaced-bytes').hexdigest())


class SearchLimitContracts(unittest.TestCase):
    def test_http_forwards_at_most_two_hundred_results(self):
        limit = z3.Int('limit')
        forwarded = z3.If(limit < 200, limit, 200)
        solver = z3.Solver()
        solver.add(limit >= 1)
        solver.add(z3.Not(z3.And(forwarded >= 1, forwarded <= 200, forwarded <= limit)))
        self.assertEqual(solver.check(), z3.unsat)

    def test_catalog_limit_and_http_limit_are_different(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            for index in range(3):
                (media / f'scene-{index}.mp4').write_bytes(f'film-{index}'.encode())
            app = Application(root / 'data')
            library_id = app.catalog.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                app.catalog.scan(library_id)
            self.assertEqual(len(app.catalog.search('', [library_id], 3)), 3)
            with _serving(app) as server:
                status, headers, _ = _request(server, 'GET', '/launch?' + urlencode({'ticket': app.access.ticket}))
                self.assertEqual(status, 303)
                cookie = {'Cookie': headers['Set-Cookie'].split(';', 1)[0]}
                with patch.object(app.catalog, 'search', return_value=[]) as search:
                    self.assertEqual(_request(server, 'POST', '/api/search', {'query': '', 'limit': 1000}, cookie)[0], 200)
                    self.assertEqual(search.call_args.args[2], 200)
                    for body in ({'query': 'x' * 2049, 'limit': 1}, {'query': '蓝色', 'limit': True}):
                        with self.subTest(body=body):
                            self.assertEqual(_request(server, 'POST', '/api/search', body, cookie)[0], 400)
                    search.assert_called_once()


class HostAllowlistContracts(unittest.TestCase):
    def test_only_ipv4_loopback_also_accepts_localhost(self):
        with TemporaryDirectory() as temp:
            app = Application(Path(temp).resolve() / 'data')
            server = Server(('127.0.0.1', 0), app, 'HTTP://Media.Example:9/')
            try:
                port = server.server_address[1]
                self.assertEqual(server.public_url, 'HTTP://Media.Example:9')
                self.assertIn(f'127.0.0.1:{port}', server.hosts)
                self.assertIn(f'localhost:{port}', server.hosts)
                self.assertIn('media.example:9', server.hosts)
                self.assertNotIn(f'127.0.0.2:{port}', server.hosts)
            finally:
                server.server_close()
                app.close()


class ScanQueueContracts(unittest.TestCase):
    @settings(max_examples=32, deadline=None)
    @given(requests=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=16))
    @example(requests=[0, 1, 1, 0, 2, 2])
    def test_pending_scan_requests_run_once_in_first_submission_order(self, requests):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with closing(Application(root / 'data')) as app:
                libraries = {}
                for index in dict.fromkeys(requests):
                    path = root / f'films-{index}'
                    path.mkdir()
                    libraries[index] = app.catalog.add_library(str(path))['id']
                first = libraries[requests[0]]
                entered, release = Event(), Event()
                calls = []

                def blocked(library_id, **_scan_options):
                    calls.append(library_id)
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError('test did not release the scan worker')

                with patch.object(app.catalog, 'scan', side_effect=blocked):
                    try:
                        app.scan(first)
                        self.assertTrue(entered.wait(5))
                        for index in requests[1:]:
                            app.scan(libraries[index])
                        self.assertEqual(calls, [first])
                    finally:
                        release.set()
                    app.executor.submit(lambda: None).result(timeout=5)
                    expected = list(libraries.values())
                    self.assertEqual(calls, expected)
                    app.scan(first)
                    app.executor.submit(lambda: None).result(timeout=5)
                    self.assertEqual(calls, expected + [first])


class SymlinkContracts(unittest.TestCase):
    def test_linked_files_and_directories_never_enter_the_catalog(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            library_dir = root / 'library'
            outside = root / 'outside'
            library_dir.mkdir()
            outside.mkdir()
            hidden = outside / 'secret.mp4'
            hidden.write_bytes(b'secret-bytes')
            nested = outside / 'nested'
            nested.mkdir()
            (nested / 'inside.mp4').write_bytes(b'inside')
            try:
                (library_dir / 'secret.mp4').symlink_to(hidden)
                (library_dir / 'nested').symlink_to(nested, target_is_directory=True)
            except OSError:
                self.skipTest('symlinks are unavailable')
            (library_dir / 'local.mp4').write_bytes(b'local-bytes')
            library = Catalog(root / 'data')
            library_id = library.add_library(str(library_dir))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                state = library.scan(library_id)
            titles = [row['title'] for row in library.search('', [library_id], 5)]
            self.assertEqual((state['asset_count'], titles), (1, ['local']))
            with self.assertRaises(ValueError):
                library.add_library(str(library_dir / 'nested'))


class FileSignatureContracts(unittest.TestCase):
    def test_signature_contains_all_five_identity_fields(self):
        with TemporaryDirectory() as temp:
            source = Path(temp).resolve() / 'scene.mp4'
            source.write_bytes(b'identity-bytes')
            info = inspect_path(source)
            fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            self.assertEqual(file_signature(info), ':'.join(map(str, fields)))
            self.assertEqual(len(fields), 5)
            self.assertNotIn(None, fields)

    def test_replacing_bytes_changes_the_signature_and_rejects_the_old_pin(self):
        with TemporaryDirectory() as temp:
            source = Path(temp).resolve() / 'scene.mp4'
            source.write_bytes(b'first-version')
            old = file_signature(inspect_path(source))
            clip = {'path': str(source), 'file_sig': old}
            with pin_source(clip) as (_, options):
                descriptor = options['pass_fds'][0] if os.name != 'nt' else options['stdin'].fileno()
                with os.fdopen(os.dup(descriptor), 'rb') as pinned:
                    self.assertEqual(file_signature(inspect_handle(pinned)), old)
            source.write_bytes(b'replaced-version-with-more-bytes')
            self.assertNotEqual(file_signature(inspect_path(source)), old)
            with self.assertRaises(FileNotFoundError):
                with pin_source(clip):
                    pass


class RootIdentityContracts(unittest.TestCase):
    def test_root_key_is_only_the_device_and_inode(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'films'
            root.mkdir()
            info = inspect_path(root, directory=True)
            self.assertEqual(catalog._root_key(info), f'{info.st_dev}:{info.st_ino}')
            self.assertEqual(catalog._root_key(inspect_path(root, directory=True)),
                             catalog._root_key(info))

    def test_same_pathname_does_not_inherit_a_replaced_directory(self):
        with TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / 'films'
            root.mkdir()
            (root / 'original.mp4').write_bytes(b'original')
            library = Catalog(base / 'data')
            library_id = library.add_library(str(root))['id']
            with patch('cueback.catalog._duration_ms', return_value=1000):
                library.scan(library_id)
                old = library.search('', [library_id], 1)[0]['id']
            root.rename(base / 'previous-films')
            root.mkdir()
            (root / 'replacement.mp4').write_bytes(b'replacement')
            with patch('cueback.catalog._duration_ms', return_value=1000):
                state = library.scan(library_id)
            self.assertEqual(state['status'], 'offline')
            self.assertEqual(state['asset_count'], 1)
            self.assertEqual(library.search('', [library_id], 5), [])
            self.assertNotEqual(catalog._root_key(inspect_path(root, directory=True)),
                                catalog._root_key(inspect_path(base / 'previous-films', directory=True)))
            with self.assertRaises(FileNotFoundError):
                library.resolve(old)


class ByteRangeContracts(unittest.TestCase):
    def test_an_open_range_reads_through_the_last_byte(self):
        start, size = z3.Ints('start size')
        accepted = z3.And(size >= 1, start >= 0, start < size)
        outside = z3.Solver()
        outside.add(accepted, z3.Not(z3.And(start >= 0, start < size, size - start >= 1)))
        self.assertEqual(outside.check(), z3.unsat)
        first, stop, partial = byte_range('bytes=0-', 100)
        self.assertEqual((first, stop, partial), (0, 100, True))

    def test_http_end_is_inclusive_but_python_stop_is_exclusive(self):
        start, stop, partial = byte_range('bytes=0-0', 100)
        self.assertEqual((start, stop, partial), (0, 1, True))
        with self.assertRaises(ValueError):
            byte_range('bytes=100-100', 100)


class _VectorEncoder:
    def __init__(self, vector):
        self.vector = vector

    def encode_query(self, text):
        return self.vector


class VectorContracts(unittest.TestCase):
    def test_nonzero_finite_vectors_normalize_to_unit_length(self):
        values = [z3.Real(f'v{index}') for index in range(3)]
        scale = z3.Real('scale')
        norm = z3.Real('norm')
        scaled = [value / scale for value in values]
        solver = z3.Solver()
        solver.add(*(z3.And(value > -100, value < 100) for value in values))
        solver.add(z3.Or(*(value != 0 for value in values)))
        largest = values[0]
        for value in values[1:]:
            largest = z3.If(z3.Abs(value) > z3.Abs(largest), value, largest)
        solver.add(scale == z3.Abs(largest), scale > 0)
        solver.add(norm > 0)
        solver.add(norm * norm == z3.Sum(*(item * item for item in scaled)))
        solver.add(z3.Not(z3.And(norm >= 1, norm <= z3.Sqrt(len(values)))))
        self.assertEqual(solver.check(), z3.unsat)

    def test_zero_nan_and_text_vectors_are_rejected(self):
        for vector in ((), [0, 0], [float('nan'), 1], [float('inf'), 1], '12'):
            with self.subTest(vector=vector):
                with self.assertRaises(catalog.ModelError):
                    catalog._encode(_VectorEncoder(vector), 'encode_query', '蓝色')
        unit = catalog._encode(_VectorEncoder([3, 4]), 'encode_query', '蓝色')
        self.assertAlmostEqual(math.hypot(*unit), 1.0)


class VectorPublicationContracts(unittest.TestCase):
    def test_a_failed_film_publishes_no_partial_vectors(self):
        class FailOnSecond:
            fingerprint = 'publish-test'

            def encode_clip(self, path, start, end):
                if path.stem == 'b' and start:
                    raise RuntimeError('second window failed')
                return [1, 0]

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            for name in ('a.mp4', 'b.mp4'):
                (media / name).write_bytes(name.encode())
            library = Catalog(root / 'data')
            library_id = library.add_library(str(media))['id']
            with patch('cueback.catalog._duration_ms', return_value=24_000):
                with self.assertRaises(catalog.ModelError):
                    library.scan(library_id, FailOnSecond())
            with closing(library._connect()) as db:
                rows = db.execute('''SELECT a.relpath, count(v.clip_id)
                                     FROM assets a JOIN clips c ON c.asset_id=a.id
                                     LEFT JOIN vectors v ON v.clip_id=c.id
                                     GROUP BY a.relpath ORDER BY a.relpath''').fetchall()
            self.assertEqual([tuple(row) for row in rows], [('a.mp4', 2), ('b.mp4', 0)])
            self.assertEqual(library.libraries()[0]['status'], 'error')


class GenerationContracts(unittest.TestCase):
    def test_only_catalog_membership_changes_advance_the_generation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            media = root / 'films'
            media.mkdir()
            (media / 'scene.mp4').write_bytes(b'generation-fixture')
            library = Catalog(root / 'data')
            library_id = library.add_library(str(media))['id']
            before = library.generation(library_id, 'unused')['library_generation']
            self.assertEqual(before, 1)
            with closing(library._connect()) as db:
                db.execute('UPDATE libraries SET name=?, scan_token=? WHERE id=?',
                           ('renamed', 'token', library_id))
                db.commit()
            self.assertEqual(library.generation(library_id, 'unused')['library_generation'], before)
            with closing(library._connect()) as db:
                try:
                    db.execute('INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)',
                               ('asset', library_id, 'scene.mp4', 'scene', 'revision', 'sig', 'subs', 1000))
                    raise RuntimeError('rollback')
                except RuntimeError:
                    db.rollback()
            self.assertEqual(library.generation(library_id, 'unused')['library_generation'], before)
            with patch('cueback.catalog._duration_ms', return_value=1000):
                library.scan(library_id)
            after = library.generation(library_id, 'unused')['library_generation']
            self.assertGreater(after, before)
