"""Run with python -m unittest discover -s tests -p test_catalog.py."""
import ctypes
import os
import re
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import cueback.catalog as catalog
from cueback.catalog import Catalog, CatalogError, ModelError
from cueback.media import executable


RESULT_KEYS = {"id", "library_id", "asset_id", "revision", "title", "start_ms", "end_ms",
               "play_start_ms", "duration_ms", "evidence", "kind"}


def windows_short_path(path):
    if os.name != "nt":
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    if not length or length >= len(buffer):
        return None
    short = Path(buffer.value)
    return short if os.path.normcase(str(short)) != os.path.normcase(str(path)) else None


def movie(path, seconds, *, color="red", offset=0, rate=4, filters=()):
    subprocess.run([
        executable("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi",
        "-i", f"color=c={color}:s=32x32:r={rate}:d={seconds}", *filters,
        "-c:v", "mpeg4", "-threads", "1", "-output_ts_offset", str(offset), str(path),
    ], check=True, timeout=20)
    return path


class TestEncoder:
    """Deterministic injected vectors. No model downloads or inference dependencies."""
    __test__ = False
    fingerprint = "test-v1"

    def __init__(self, clip_vector=None):
        self.clip_vector = clip_vector or (lambda path, start: [3, 4])
        self.clips = []
        self.queries = []

    def encode_clip(self, path, start_ms, end_ms):
        if not isinstance(path, Path):
            raise TypeError("encode_clip expects a Path")
        self.clips.append((path.stem, start_ms, end_ms))
        return self.clip_vector(path, start_ms)

    def encode_query(self, text):
        self.queries.append(text)
        return [1, 0]


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "第一片库"
        self.root.mkdir()
        self.data = self.base / "data"
        self.catalog = Catalog(self.data)
        self.library = self.catalog.add_library(str(self.root))
        self.lid = self.library["id"]

    def hits(self, query="", encoder=None, limit=20):
        return self.catalog.search(query, [self.lid], limit, encoder)

    @unittest.skipUnless(os.name == "nt", "requires native Windows path handling")
    def test_windows_short_and_case_aliases_share_the_canonical_library(self):
        long = self.base / "Long Windows Library Name 123"
        long.mkdir()
        short = windows_short_path(long)
        if short is None:
            self.skipTest("8.3 aliases are disabled on this volume")
        movie(long / "clip.mp4", "2")
        for candidate in (short, Path(str(long).upper())):
            with self.subTest(candidate=candidate):
                library = self.catalog.add_library(str(candidate))
                self.assertEqual(Path(library["path"]), long)
                self.assertEqual(library["id"], catalog._id("library", os.path.normcase(str(long))))
                state = self.catalog.scan(library["id"])
                self.assertEqual((state["status"], state["asset_count"]), ("ready", 1))

    @unittest.skipUnless(os.name == "nt", "requires native Windows path handling")
    def test_windows_rejects_a_junction_in_any_path_component(self):
        target = self.base / "junction-target"
        nested = target / "nested"
        nested.mkdir(parents=True)
        link = self.base / "junction-link"
        created = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                 capture_output=True, text=True)
        if created.returncode:
            self.skipTest(f"junctions unavailable: {created.stderr or created.stdout}")

        def remove_junction():
            try:
                os.rmdir(link)
            except OSError:
                pass

        self.addCleanup(remove_junction)
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(link))
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(link / "nested"))

    def test_root_swap_between_staging_and_publication(self):
        movie(self.root / 'original.mp4', '2')
        self.catalog.scan(self.lid)
        old = self.hits()[0]['id']
        original_root_info = catalog._root_info
        calls = 0
        def replace_during_scan(root):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.root.rename(self.base / 'removed')
                self.root.mkdir()
                movie(self.root / 'new.mp4', '2')
            return original_root_info(root)
        with patch.object(catalog, '_root_info', side_effect=replace_during_scan):
            state = self.catalog.scan(self.lid)
        self.assertEqual(state['status'], 'offline')
        self.assertEqual(state['asset_count'], 1)
        with self.assertRaises(FileNotFoundError): self.catalog.resolve(old)

    def test_replaced_nonempty_root_cannot_inherit_library(self):
        movie(self.root / 'original.mp4', '2')
        self.catalog.scan(self.lid)
        old = self.hits()[0]['id']
        self.root.rename(self.base / 'offline-root')
        self.root.mkdir()
        movie(self.root / 'different.mp4', '2')
        updated = self.catalog.scan(self.lid)
        self.assertEqual(updated['status'], 'offline')
        self.assertEqual(updated['asset_count'], 1)
        self.assertEqual(self.hits(), [])
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(old)

    def test_real_duration_windows_srt_vtt_and_browse(self):
        long = movie(self.root / "站台微光.mkv", "25.5", offset=5)
        short = movie(self.root / "Rain Window.mp4", "5.25", offset=3)
        (self.root / "站台微光.zh-Hans.SRT").write_bytes((
            "1\r\n00:00:12,345 --> 00:00:13,750\r\n<i>月光</i>\r\n照进窗前。\r\n\r\n"
            "2\r\n00:00:26,000 --> 00:00:27,000\r\n越界对白\r\n").encode("utf-16"))
        (self.root / "站台微光.vtt").write_text(
            "WEBVTT\n\nNOTE 导演备注\n00:04.000 --> 00:05.000\n秘密备注\n\n"
            "片尾编号\n00:24.750 --> 00:30.250 align:start\n<v 主演>片尾 &amp; 落幕</v>", encoding="utf-8-sig")
        encoder = TestEncoder()
        lib = self.catalog.scan(self.lid, encoder)
        self.assertEqual(set(lib), {"id", "name", "path", "status", "asset_count", "clip_count"})
        self.assertEqual((lib["status"], lib["asset_count"], lib["clip_count"]), ("ready", 2, 6))
        self.assertEqual([t[1:] for t in encoder.clips if t[0] == long.stem],
                         [(0, 16000), (8000, 24000), (9500, 25500)])
        self.assertEqual([t[1:] for t in encoder.clips if t[0] == short.stem], [(0, 5250)])
        browse = self.hits("  ", encoder)
        self.assertEqual([r["title"] for r in browse], [short.stem, long.stem])
        self.assertEqual(encoder.queries, [])
        self.assertTrue(all(r["kind"] == "window" and r["start_ms"] == 0 for r in browse))
        self.assertEqual(self.hits("ＲＡＩＮ")[0]["kind"], "title")
        cue, = self.hits("月光")
        self.assertEqual(set(cue), RESULT_KEYS)
        self.assertEqual((cue["evidence"], cue["kind"]), ("月光 照进窗前。", "subtitle"))
        self.assertEqual((cue["start_ms"], cue["end_ms"], cue["play_start_ms"], cue["duration_ms"]),
                         (12345, 13750, 9345, 25500))
        for key in ("id", "asset_id", "library_id", "revision"):
            self.assertRegex(cue[key], re.compile(r"^[A-Za-z0-9_-]+$"))
        resolved = self.catalog.resolve(cue["id"])
        self.assertTrue(resolved.pop('file_sig'))
        self.assertEqual(resolved, {**cue, "path": str(long)})
        tail, = self.hits("落幕")
        self.assertEqual((tail["evidence"], tail["start_ms"], tail["end_ms"]), ("片尾 & 落幕", 24750, 25500))
        self.assertEqual(self.hits("秘密备注"), [])
        self.assertEqual(self.hits("越界对白"), [])

    def test_variable_frame_timestamps_and_nonzero_origin(self):
        # Five presentations at 0, 0.25, 1, 2.25, 4 seconds, plus one 0.25 s frame duration.
        movie(self.root / "节奏.mp4", "1.25", offset=7,
              filters=("-vf", "setpts=N*N", "-fps_mode", "vfr"))
        self.catalog.scan(self.lid)
        clip, = self.hits()
        self.assertEqual((clip["start_ms"], clip["end_ms"], clip["duration_ms"]), (0, 4250, 4250))

    def test_fractional_stream_origin_uses_exact_pts(self):
        movie(self.root / "三分之一.mp4", "4", offset="7.333333", rate=3,
              filters=("-video_track_timescale", "3", "-movie_timescale", "3"))
        self.catalog.scan(self.lid)
        clip, = self.hits()
        self.assertEqual(clip["duration_ms"], 4000)

    def test_persistence_subtitle_edits_and_source_replacement(self):
        source = movie(self.root / "长镜头.mp4", "4.5")
        sub = source.with_suffix(".srt")
        sub.write_text("1\n00:00:01,250 --> 00:00:02,250\n准备开拍\n", encoding="utf-8")
        encoder = TestEncoder()
        self.catalog.scan(self.lid, encoder)
        original, = self.hits()
        old_cue, = self.hits("开拍")
        self.catalog = Catalog(self.data)
        self.assertEqual(self.catalog.add_library(str(self.root))["id"], self.lid)
        self.assertEqual(self.hits(), [original])
        with patch("cueback.catalog._duration_ms", side_effect=AssertionError("unnecessary ffprobe")):
            self.catalog.scan(self.lid, encoder)
            os.utime(source, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns + 2_000_000))
            self.catalog.scan(self.lid, encoder)
            self.assertEqual(self.hits(), [original])
            sub.write_text("1\n00:00:03,000 --> 00:00:04,000\n拍摄结束\n", encoding="utf-8")
            self.catalog.scan(self.lid, encoder)
        self.assertEqual(len(encoder.clips), 1)
        self.assertEqual(self.hits("开拍"), [])
        self.assertEqual(self.hits("结束")[0]["revision"], original["revision"])
        with self.assertRaises(KeyError):
            self.catalog.resolve(old_cue["id"])
        movie(source, "2.0", color="blue")
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(original["id"])
        self.assertEqual(self.hits(), [])
        self.catalog.scan(self.lid, encoder)
        updated, = self.hits()
        self.assertEqual(updated["asset_id"], original["asset_id"])
        self.assertNotEqual(updated["revision"], original["revision"])
        self.assertNotEqual(updated["id"], original["id"])
        self.assertEqual(len(encoder.clips), 2)
        with self.assertRaises(KeyError):
            self.catalog.resolve(original["id"])
        source.unlink()
        status = self.catalog.scan(self.lid)
        self.assertEqual((status["asset_count"], status["clip_count"]), (0, 0))

    def test_isolation_offline_retention_and_symlink_substitution(self):
        other = self.base / "其他库"
        other.mkdir()
        oid = self.catalog.add_library(str(other))["id"]
        prefix = self.root / "下层"
        prefix.mkdir()
        inside = movie(prefix / "本库.mp4", "2")
        outside = movie(other / "隔壁.mp4", "2", color="blue")
        (other / "隔壁.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n隔壁台词\n", encoding="utf-8")
        try:
            (self.root / "外部文件.mp4").symlink_to(outside)
            (self.root / "外部目录").symlink_to(other, target_is_directory=True)
            inside.with_suffix(".srt").symlink_to(other / "隔壁.srt")
            (self.root / "循环.mp4").symlink_to(self.root / "循环.mp4")
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.catalog.add_library(str(self.root / "外部目录"))
        self.assertEqual(self.catalog.scan(self.lid)["clip_count"], 1)
        self.catalog.scan(oid)
        clip, = self.hits()
        self.assertEqual(clip["title"], "本库")
        self.assertEqual(self.hits("隔壁"), [])
        self.assertEqual(self.catalog.search("隔壁台词", [oid], 10)[0]["library_id"], oid)
        self.assertEqual(self.catalog.search("", [], 10), [])
        parked = self.base / "暂时离线"
        self.root.rename(parked)
        for empty_mountpoint in (False, True):
            if empty_mountpoint:
                self.root.mkdir()
            state = self.catalog.scan(self.lid)
            self.assertEqual((state["status"], state["asset_count"], state["clip_count"]), ("offline", 1, 1))
            self.assertEqual(self.hits(), [])
            with self.assertRaises(FileNotFoundError):
                self.catalog.resolve(clip["id"])
        self.root.rmdir()
        parked.rename(self.root)
        self.assertEqual(self.catalog.scan(self.lid)["status"], "ready")
        self.assertEqual(self.hits(), [clip])
        # The original file remains physically present behind a new symlink ancestor.
        saved = self.base / "原目录"
        prefix.rename(saved)
        prefix.symlink_to(saved, target_is_directory=True)
        with self.assertRaises(FileNotFoundError):
            self.catalog.resolve(clip["id"])
        self.assertEqual(self.hits(), [])
        self.assertEqual(self.catalog.scan(self.lid)["asset_count"], 0)

    def test_bad_file_and_interrupted_directory_walk_preserve_other_assets(self):
        bad = self.root / "01-broken.mp4"
        bad.write_bytes(b"not video")
        movie(self.root / "02-good.mp4", "2")
        movie(self.root / "03-good.mp4", "2")
        with self.assertRaises(CatalogError):
            self.catalog.scan(self.lid)
        status, = self.catalog.libraries()
        self.assertEqual((status["status"], status["asset_count"]), ("error", 2))
        self.assertEqual(len(self.hits()), 2)
        bad.unlink()
        self.catalog.scan(self.lid)

        def interrupted(root):
            yield root / "02-good.mp4", []
            raise PermissionError("unreadable subtree")

        with patch("cueback.catalog._walk", interrupted), self.assertRaises(CatalogError):
            self.catalog.scan(self.lid)
        self.assertEqual(len(self.hits()), 2)
        self.assertEqual(self.catalog.scan(self.lid)["status"], "ready")

    def test_fused_semantic_ranking_keeps_distinct_events_and_enforces_scope(self):
        other = self.base / "其他库"
        other.mkdir()
        oid = self.catalog.add_library(str(other))["id"]
        for directory, stem in ((self.root, "长片"), (self.root, "短片"), (other, "隐私素材")):
            (directory / (stem + ".mp4")).write_bytes(stem.encode())
        (self.root / "长片.srt").write_text("1\n00:00:00,500 --> 00:00:01,750\n又失约了\n\n"
                                            "2\n00:00:34,050 --> 00:00:35,125\n又失约了\n", encoding="utf-8")

        def encode(path, start):
            if path.stem == "长片":
                return {0: [1, 2], 8000: [1, 4], 32000: [8, 0]}.get(start, [0, 2])
            return [6, 8] if path.stem == "短片" else [1, 0]

        encoder = TestEncoder(encode)
        with patch("cueback.catalog._duration_ms", lambda path: 48000 if path.stem == "长片" else 6000):
            self.catalog.scan(self.lid, encoder)
            self.catalog.scan(oid, encoder)
        self.assertEqual(self.hits("两人缓慢靠拢"), [])
        semantic = self.hits("两人缓慢靠拢", encoder)
        self.assertEqual([(r["title"], r["start_ms"]) for r in semantic], [("长片", 32000), ("短片", 0), ("长片", 0)])
        self.assertTrue(all(r["kind"] == "semantic" and "余弦" in r["evidence"] for r in semantic))
        fused = self.hits("失约", encoder)
        self.assertEqual([(r["kind"], r["start_ms"]) for r in fused[:2]], [("subtitle", 34050), ("subtitle", 500)])
        self.assertNotIn(32000, [r["start_ms"] for r in fused])
        self.assertTrue(all(r["library_id"] == self.lid for r in fused))
        self.assertEqual(self.hits("失约", encoder, limit=1), fused[:1])
        fresh = TestEncoder()
        fresh.fingerprint = "new-revision"
        self.assertEqual(self.hits("两人缓慢靠拢", fresh), [])
        self.assertEqual([r["kind"] for r in self.hits("失约", fresh)], ["subtitle", "subtitle"])
        self.assertEqual(Catalog(self.data).search("两人缓慢靠拢", [self.lid], 20, encoder), semantic)

    def test_model_failure_rolls_back_only_that_films_vectors(self):
        for name in ("a", "b"):
            (self.root / (name + ".mp4")).write_bytes(name.encode())

        def failing(path, start):
            if path.stem == "a" and start:
                raise RuntimeError("decoder failed")
            return [2, 0]

        encoder = TestEncoder(failing)
        with patch("cueback.catalog._duration_ms", return_value=24000), self.assertRaisesRegex(ModelError, "decoder failed"):
            self.catalog.scan(self.lid, encoder)
        self.assertEqual(self.catalog.libraries()[0]["status"], "error")
        self.assertEqual([r["title"] for r in self.hits()], ["a", "b"])
        self.assertEqual([r["title"] for r in self.hits("靠拢", encoder)], ["b"])
        retry = TestEncoder()
        self.assertEqual(self.catalog.scan(self.lid, retry)["status"], "ready")
        self.assertEqual([name for name, _, _ in retry.clips], ["a", "a"])
        self.assertEqual({r["title"] for r in self.hits("靠拢", retry)}, {"a", "b"})
        other = TestEncoder(lambda path, start: [1, 0, 0] if start else [1, 1])
        other.fingerprint = "changing-width"
        with self.assertRaisesRegex(ModelError, "维数"):
            self.catalog.scan(self.lid, other)
        self.assertEqual(self.hits("靠拢", other), [])
        self.assertEqual({r["title"] for r in self.hits("靠拢", retry)}, {"a", "b"})
        for invalid in ([], [0, 0], [float("nan"), 0], [float("inf"), 0], [1, 0, 0]):
            with self.subTest(query_vector=invalid), patch.object(retry, "encode_query", return_value=invalid):
                with self.assertRaises(ModelError):
                    self.hits("靠拢", retry)
        with patch.object(retry, "encode_query", side_effect=OSError("runtime unavailable")):
            with self.assertRaisesRegex(ModelError, "runtime unavailable"):
                self.hits("a", retry)
            self.assertEqual(len(self.hits("", retry)), 2)

    def test_slow_encoder_allows_other_libraries_to_publish_and_readers_to_browse(self):
        second = self.base / "第二库"
        second.mkdir()
        oid = self.catalog.add_library(str(second))["id"]
        (self.root / "first.mp4").write_bytes(b"first")
        (second / "second.mp4").write_bytes(b"second")
        peer = Catalog(self.data)
        entered, release = threading.Event(), threading.Event()

        def wait_once(path, start):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("encoder wait timed out")
            return [1, 0]

        encoder = TestEncoder(wait_once)
        with patch("cueback.catalog._duration_ms", return_value=16000), ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.catalog.scan, self.lid, encoder)
            try:
                self.assertTrue(entered.wait(5))
                duplicate = pool.submit(peer.scan, self.lid, encoder)
                other = pool.submit(peer.scan, oid)
                self.assertEqual(other.result(timeout=3)["status"], "ready")
                current = {row["id"]: row["status"] for row in peer.libraries()}
                self.assertEqual(current, {self.lid: "scanning", oid: "ready"})
                self.assertEqual(len(peer.search("", [self.lid, oid], 5)), 2)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)["status"], "ready")
            self.assertEqual(duplicate.result(timeout=5)["status"], "ready")
        self.assertEqual(len(encoder.clips), 1)

    def test_validation(self):
        with self.assertRaises((ValueError, KeyError)):
            self.catalog.scan("missing")
        with self.assertRaises(KeyError):
            self.catalog.resolve("../movie.mp4")
        with self.assertRaises(KeyError):
            self.catalog.search("", ["missing"], 1)
        for path in ("", str(self.base / "missing"), str(self.data / "catalog.sqlite3")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.catalog.add_library(path)
        for query, ids, limit in ((None, [self.lid], 1), ("", self.lid, 1), ("", [self.lid], -1)):
            with self.subTest(query=query, ids=ids, limit=limit), self.assertRaises(ValueError):
                self.catalog.search(query, ids, limit)
        self.assertEqual(self.hits("anything", limit=0), [])


if __name__ == "__main__":
    unittest.main()
