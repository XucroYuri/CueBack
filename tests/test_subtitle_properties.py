"""Generated contracts for subtitle timing, ignored blocks, and verified files."""
from contextlib import closing
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cueback import catalog
from cueback.catalog import Catalog


class SubtitleProperties(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='cueback-subtitle-properties-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()

    def cues(self, data, duration=1000):
        file = self.base / 'fixture.srt'
        file.write_bytes(data)
        return list(catalog._cues(file, duration, catalog._signature(catalog._stat(file))))

    def test_generated_timestamps_clip_to_duration_and_preserve_long_zero_prefixes(self):
        for digit, prefix, decimal, duration, with_id in product(
                ('0', '٠', '０'), (0, 1, 20, 21, 650, 5000), ('.', ','),
                (0, 1, 1000, 2345), (False, True)):
            with self.subTest(digit=digit, prefix=prefix, decimal=decimal, duration=duration, with_id=with_id):
                zeros = digit * prefix
                start = f'{zeros}00:00:00{decimal}2'
                end = f'{zeros}00:00:02{decimal}1'
                timing = f'{start} --> {end} align:start'
                block = (['id'] if with_id else []) + [timing, '<i>窗口</i> &amp; 测试']
                expected = [(200, min(2100, duration), '窗口 & 测试')] if 200 < min(2100, duration) else []
                self.assertEqual(list(catalog._cue(block, duration)), expected)
                self.assertEqual(catalog._milliseconds(start, duration), min(200, duration))
                self.assertEqual(catalog._milliseconds(end, duration), min(2100, duration))

    def test_overlong_timestamps_cannot_abort_later_valid_subtitle_updates(self):
        root = self.base/'library'
        root.mkdir()
        (root/'movie.mp4').write_bytes(b'media')
        sidecar = root/'movie.srt'
        store = Catalog(self.base/'data')
        library = store.add_library(str(root))['id']
        sidecar.write_text('00:00.100 --> 00:00.900\nbaseline\n', encoding='utf-8')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            store.scan(library)
        self.assertEqual([row['evidence'] for row in store.search('baseline', [library], 5)], ['baseline'])
        huge = '9'*5000
        zeros = '٠'*5000
        sidecar.write_text(f'{huge}:00:00.000 --> {huge}:00:00.001\nignore outside film\n\n'
                           f'{zeros}:00:00.100 --> {huge}:00:00.000\nreplacement marker\n\n'
                           '00:00.200 --> 00:00.800\nlater marker\n', encoding='utf-8')
        with patch.object(catalog, '_duration_ms', return_value=1000):
            self.assertEqual(store.scan(library)['status'], 'ready')
        self.assertEqual(store.search('baseline', [library], 5), [])
        replacement, = store.search('replacement marker', [library], 5)
        later, = store.search('later marker', [library], 5)
        self.assertEqual((replacement['start_ms'], replacement['end_ms']), (100, 1000))
        self.assertEqual((later['start_ms'], later['end_ms']), (200, 800))

    def test_generated_ignored_headers_retain_subsequent_cues_across_encodings(self):
        timings = '00:00.100 --> 00:00.900'
        for header, encoding, newline, last_separator in product(
                ('WEBVTT', 'NOTE', 'STYLE', 'REGION'),
                ('utf-8', 'utf-8-sig', 'utf-16', 'gb18030'),
                ('\n', '\r\n', '\r'), ('', '\n')):
            with self.subTest(header=header, encoding=encoding, newline=repr(newline), suffix=repr(last_separator)):
                text = newline.join([f'{header} extra', timings, 'ignored dialogue', '',
                                     '1', timings, '<v narrator>保留 &amp; 窗口</v>']) + last_separator
                self.assertEqual(self.cues(text.encode(encoding)), [(100, 900, '保留 & 窗口')])

    def test_utf8_sampling_accepts_every_split_of_a_multibyte_character(self):
        prefix = b'NOTE fixture\n'
        timing = b'\n\n00:00.100 --> 00:00.900\n'
        for character in ('é', '雨', '🎥'):
            encoded = character.encode('utf-8')
            for split in range(1, len(encoded)):
                with self.subTest(character=character, split=split):
                    padding = 8192 - split - len(prefix) - len(timing)
                    data = prefix + b'x'*padding + timing + encoded + b' retained\n'
                    self.assertEqual(data[8192-split:8192-split+len(encoded)], encoded)
                    self.assertEqual(self.cues(data), [(100, 900, character + ' retained')])

    def test_ignored_cues_do_not_build_a_body_for_non_cues_or_out_of_range_intervals(self):
        for first, second in (('NOTE generated', None), ('cue identifier', 'not a timing'),
                              ('00:01.200 --> 00:01.900', None)):
            def rejected():
                yield first
                if second is not None:
                    yield second
                self.fail('The rejected cue should not consume its body')
            with self.subTest(first=first):
                self.assertEqual(list(catalog._cue(rejected(), 1000)), [])

    def test_parser_checks_file_identity_after_ignored_blocks(self):
        path = self.base/'fixture.vtt'
        path.write_text('NOTE ignored\ncomment\n\n00:00.100 --> 00:00.900\nkept\n', encoding='utf-8')
        signature = catalog._signature(catalog._stat(path))
        with closing(catalog._cues(path, 1000, signature)) as cues:
            self.assertEqual(next(cues), (100, 900, 'kept'))
            with path.open('ab') as output:
                output.write(b'\nchanged')
            with self.assertRaises(FileNotFoundError):
                next(cues)


if __name__ == '__main__':
    unittest.main()
