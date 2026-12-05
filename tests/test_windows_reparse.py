"""Windows name-surrogate and path-component contracts, runnable on every host."""
from __future__ import annotations

import ctypes
import os
from pathlib import PureWindowsPath
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cueback import media


class FakeWindowsKernel:
    def __init__(self, tags):
        self.tags = tags
        self.opened = []
        self.closed = []
        self.tag_reads = []
        self.fail_basic = None
        self.fail_tag = None

    def open(self, path, *, reparse_point=False):
        assert reparse_point
        if self.tags.get(path) == 'open-failure':
            raise OSError('simulated open failure')
        self.opened.append(path)
        return path

    def GetFileInformationByHandle(self, path, output):
        if path == self.fail_basic:
            raise OSError('simulated metadata failure')
        record = self.tags.get(path, {})
        value = output._obj
        value.dwFileAttributes = (0x10 if record.get('directory', True) else 0)
        value.dwFileAttributes |= (0x400 if 'tag' in record else 0)
        value.dwVolumeSerialNumber = 0x1234
        value.nFileIndexHigh, value.nFileIndexLow = 0x987, 0x654
        value.nFileSizeHigh, value.nFileSizeLow = 0x123, 0x456
        value.ftCreationTime.dwLowDateTime = 9876
        value.ftLastWriteTime.dwHighDateTime, value.ftLastWriteTime.dwLowDateTime = 123, 456
        return 1

    def GetFileInformationByHandleEx(self, path, kind, output, size):
        if path == self.fail_tag:
            raise OSError('simulated tag-read failure')
        assert kind == 9 and size == ctypes.sizeof(media._FILE_ATTRIBUTE_TAG_INFO)
        self.tag_reads.append(path)
        output._obj.ReparseTag = self.tags[path]['tag']
        return 1

    def CloseHandle(self, path):
        self.closed.append(path)
        return 1


def inspect_windows_path(path, kernel, final_path=None):
    # PureWindowsPath supplies Windows lexical semantics without loading Win32 on non-Windows CI.
    with patch.object(media, 'Path', PureWindowsPath), patch.object(media.os.path, 'abspath', side_effect=os.fspath), \
         patch.object(media, '_windows_open', side_effect=kernel.open), \
         patch.object(media, '_kernel32', return_value=kernel), \
         patch.object(media, '_windows_final_path', side_effect=lambda p: final_path or p):
        return media._windows_path_metadata(path)


class WindowsReparseContracts(unittest.TestCase):
    def test_name_surrogate_bit_rejects_every_sample_and_keeps_non_links(self):
        # 0xA000001D is the WSL symbolic-link tag, absent from the old two-tag allowlist.
        tags = (0xA0000003, 0xA000000C, 0xA000001D, 0xA0000027, 0xA0001027,
                0x20000000, 0x20000001, 0xFFFFFFFF, 0x9000001A, 0x9000001C, 0x80000017, 0)
        for tag in tags:
            for directory in (False, True):
                for flagged in (False, True):
                    with self.subTest(tag=hex(tag), directory=directory, reparse=flagged):
                        key = PureWindowsPath('C:/sample')
                        descriptor = {'directory': directory}
                        if flagged:
                            descriptor['tag'] = tag
                        kernel = FakeWindowsKernel({key: descriptor})
                        with patch.object(media, '_kernel32', return_value=kernel):
                            if flagged and tag & 0x20000000:
                                with self.assertRaises(FileNotFoundError):
                                    media._windows_handle_metadata(key)
                            else:
                                info = media._windows_handle_metadata(key)
                                self.assertEqual(stat.S_ISDIR(info.st_mode), directory)
                                self.assertEqual(info.st_dev, 0x1234)
                                self.assertEqual(info.st_ino, (0x987 << 32) | 0x654)
                                self.assertEqual(info.st_size, (0x123 << 32) | 0x456)
                            self.assertEqual(kernel.tag_reads, [key] if flagged else [])

    def test_every_drive_and_unc_component_rejects_link_and_closes_handle(self):
        for original in ('C:/Long Library/子目录/scene.mp4', '//host/share/Long Library/子目录/scene.mp4'):
            path = PureWindowsPath(original)
            components = list(reversed((path, *path.parents)))
            for index, component in enumerate(components):
                for tag in (0xA0000003, 0xA000000C, 0xA000001D, 0xA0000027, 0x20000001):
                    with self.subTest(path=original, position=index, tag=hex(tag)):
                        kernel = FakeWindowsKernel({component: {'directory': component != path, 'tag': tag}})
                        with self.assertRaises(FileNotFoundError):
                            inspect_windows_path(path, kernel)
                        self.assertEqual(kernel.opened, components[:index + 1])
                        self.assertEqual(kernel.closed, kernel.opened)

    def test_long_name_and_cloud_components_keep_final_identity(self):
        path = PureWindowsPath('C:/LONGNA~1/片库/movie.mp4')
        canonical = PureWindowsPath('C:/Long Library Name/片库/movie.mp4')
        components = list(reversed((path, *path.parents)))
        kernel = FakeWindowsKernel({components[1]: {'tag': 0x9000001A}, path: {'directory': False}})
        info = inspect_windows_path(path, kernel, canonical)
        self.assertEqual(info.path, canonical)
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual((info.st_dev, info.st_ino, info.st_size),
                         (0x1234, (0x987 << 32) | 0x654, (0x123 << 32) | 0x456))
        self.assertEqual(kernel.opened, components)
        self.assertEqual(kernel.closed, components)

    @unittest.skipUnless(os.name == 'nt', 'requires native Windows filesystem APIs')
    def test_native_file_alias_matches_real_opened_handle(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory(prefix='cueback-native-alias-') as folder:
            directory = Path(folder).resolve() / 'Long Camera Folder 123'
            directory.mkdir()
            source = directory / 'Film Clip 123.mp4'
            source.write_bytes(b'clip')
            direct = media.inspect_path(source)
            alias = source.with_name(source.name.swapcase())
            if alias.exists():
                self.assertEqual(media.file_signature(media.inspect_path(alias)), media.file_signature(direct))
            with source.open('rb') as stream:
                self.assertEqual(media.file_signature(media.inspect_handle(stream)), media.file_signature(direct))
            reference = source.with_name('shortcut.mp4')
            try:
                reference.symlink_to(source)
            except OSError as exc:
                self.skipTest(f'Windows symbolic links unavailable: {exc}')
            with self.assertRaises(FileNotFoundError):
                media.inspect_path(reference)

    def test_component_and_metadata_errors_close_open_handles(self):
        path = PureWindowsPath('//host/share/folder/film.mp4')
        components = list(reversed((path, *path.parents)))
        for index, component in enumerate(components):
            for failure in ('open-failure', 'basic-failure', 'tag-failure', 'not-directory'):
                if failure == 'not-directory' and component == path:
                    continue
                with self.subTest(position=index, failure=failure):
                    record = {'tag': 0x9000001A}
                    if failure == 'open-failure':
                        record = 'open-failure'
                    elif failure == 'not-directory':
                        record['directory'] = False
                    kernel = FakeWindowsKernel({component: record})
                    if failure == 'basic-failure':
                        kernel.fail_basic = component
                    elif failure == 'tag-failure':
                        kernel.fail_tag = component
                    with self.assertRaises((OSError, FileNotFoundError)):
                        inspect_windows_path(path, kernel)
                    self.assertEqual(kernel.opened, components[:index + (failure != 'open-failure')])
                    self.assertEqual(kernel.closed, kernel.opened)


if __name__ == '__main__':
    unittest.main()
