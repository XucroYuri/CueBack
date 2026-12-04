from array import array
from contextlib import closing
from itertools import accumulate, permutations, product
from pathlib import Path
import json
from subprocess import run, check_output, PIPE, DEVNULL
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import os
import shutil
import unittest
from unittest.mock import patch

from cueback import media as media_module
from cueback.media import (PreviewCache, _seek_preroll, conversion, file_signature, inspect_handle,
                           inspect_path, open_continuation, pin_source, tracks)


def wait_preview(cache, clip, timeout=20):
    deadline = monotonic() + timeout
    state = {'state': 'preparing'}
    while monotonic() < deadline:
        state = cache.prepare(clip)
        if state['state'] != 'preparing':
            return state
        sleep(.05)
    return state


class PreviewCacheBudgetTests(unittest.TestCase):
    def test_trimming_evicts_an_oldest_prefix_of_pairs_and_preserves_the_new_preview(self):
        sizes = {'a.mp4': 4, 'a.jpg': 2, 'b.mp4': 7, 'c.mp4': 6, 'c.jpg': 3, 'extra.bin': 2}
        movies = ('a.mp4', 'b.mp4', 'c.mp4')
        total = sum(sizes.values())
        cases = product(permutations(movies), movies, (0, 8, 13, total - 1, total, total + 1))
        for order, keep, limit in cases:
            with self.subTest(order=order, keep=keep, limit=limit), TemporaryDirectory() as folder, \
                 closing(PreviewCache(Path(folder).resolve(), byte_limit=limit)) as cache:
                for name, size in sizes.items():
                    (cache.root / name).write_bytes(bytes(size))
                staging = cache.root / 'rendering'
                staging.mkdir()
                (staging / 'waiting.mp4').write_bytes(bytes(total + 1))
                for age, name in enumerate(order, 1):
                    os.utime(cache.root / name, (1_700_000_000 + age,) * 2)

                pairs = [(name, Path(name).with_suffix('.jpg').name) for name in order if name != keep]
                totals = accumulate((sum(sizes.get(entry, 0) for entry in pair) for pair in pairs), initial=0)
                cutoff = next((i for i, removed in enumerate(totals) if total - removed <= limit), len(pairs))
                evicted = {entry for pair in pairs[:cutoff] for entry in pair}
                self.assertEqual(cache.root.resolve().parent, Path(folder).resolve())
                cache._trim(cache.root / keep)
                self.assertEqual({entry.name for entry in cache.root.iterdir()},
                                 (sizes.keys() - evicted) | {'rendering'})
                self.assertEqual((staging / 'waiting.mp4').stat().st_size, total + 1)

    def test_a_failed_unlink_does_not_reduce_the_reported_cache_size(self):
        with TemporaryDirectory() as folder, closing(PreviewCache(Path(folder).resolve(), byte_limit=10)) as cache:
            busy, removable, keep = (cache.root / f'{name}.mp4' for name in ('busy', 'old', 'new'))
            for age, movie in enumerate((busy, removable, keep), 1):
                movie.write_bytes(b'film')
                movie.with_suffix('.jpg').write_bytes(b'jp')
                os.utime(movie, (1_700_000_000 + age,) * 2)
            unlink = Path.unlink

            def unlink_if_available(path):
                if path == busy:
                    raise PermissionError('playback still has the preview open')
                return unlink(path)

            with patch.object(Path, 'unlink', unlink_if_available):
                cache._trim(keep)
            self.assertEqual(set(cache.root.iterdir()), {busy, keep, keep.with_suffix('.jpg')})

    @unittest.skipUnless(os.name == 'posix', 'uses a dangling symlink as an unavailable cache entry')
    def test_missing_cache_entry_does_not_abort_cleanup(self):
        with TemporaryDirectory() as folder, closing(PreviewCache(Path(folder).resolve())) as cache:
            keep = cache.root / 'current.mp4'
            keep.write_bytes(b'current preview')
            (cache.root / 'unavailable.mp4').symlink_to(cache.root / 'absent')
            cache._trim(keep)
            self.assertEqual(keep.read_bytes(), b'current preview')


def conservative_render(clip, path):
    length = (clip['end_ms'] - clip['play_start_ms']) / 1000
    with pin_source(clip) as (pinned, kwargs):
        command = conversion(pinned, clip['play_start_ms']) + ['-t', f'{length:.3f}'] + tracks()
        options = {'stdin': DEVNULL, 'stdout': DEVNULL, 'stderr': PIPE, 'check': True}
        options.update(kwargs)
        run(command + ['-movflags', '+faststart', str(path)], **options)


def video_bytes(path):
    return check_output(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:v:0',
                         '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], stderr=DEVNULL)


def audio_bytes(path):
    return check_output(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
                         '-f', 's16le', '-ac', '1', '-ar', '48000', '-'], stderr=DEVNULL)


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class MediaBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'requires native Windows file IDs')
    def test_windows_file_identity_matches_opened_handle(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'source.mp4'
            other = Path(folder) / 'other.mp4'
            for path in (source, other):
                path.write_bytes(b'not a movie, only identity matters')
            by_path = inspect_path(source)
            with source.open('rb') as stream:
                by_handle = inspect_handle(stream)
            # Win32 and Python stat can use different representations of volume and file IDs.
            self.assertEqual(file_signature(by_path), file_signature(by_handle))
            self.assertEqual(by_handle.st_size, source.stat().st_size)
            self.assertEqual(by_handle.st_mtime_ns, source.stat().st_mtime_ns)
            self.assertEqual(file_signature(inspect_path(source.with_name('SOURCE.MP4'))), file_signature(by_path))
            self.assertNotEqual((by_path.st_dev, by_path.st_ino),
                                (inspect_path(other).st_dev, inspect_path(other).st_ino))

    def test_pin_reads_the_opened_handle_not_the_swapped_path(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'source.mp4'; replacement = root / 'new.mp4'
            for path,color in [(source,'red'),(replacement,'blue')]:
                run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'color={color}:size=160x90:rate=24:duration=2',
                     '-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(path)],check=True)
            sig = file_signature(inspect_path(source))
            clip = {'path': str(source), 'file_sig': sig, 'id': 'pin', 'revision': '1',
                    'play_start_ms': 0, 'end_ms': 1000}
            swapped = changed = False
            rendered = None
            try:
                with pin_source(clip) as (pinned,kwargs):
                    if os.name == 'nt':
                        self.assertEqual(pinned['path'],'fd:')
                        self.assertIn('stdin',kwargs); self.assertNotIn('pass_fds',kwargs)
                        stdin=kwargs['stdin']
                    else:
                        self.assertTrue(pinned['path'].startswith('/dev/fd/'))
                        self.assertNotIn('stdin',kwargs); self.assertIn('pass_fds',kwargs)
                        stdin=DEVNULL
                    command=conversion(pinned,500)
                    if os.name == 'nt':
                        self.assertEqual(command[command.index('-protocol_whitelist')+1],'fd')
                        self.assertEqual(command[command.index('-fd')+1],'0')
                        self.assertLess(command.index('-format_whitelist'),command.index('-i'))
                    else:
                        self.assertEqual(command[command.index('-protocol_whitelist')+1],'file')
                    self.assertEqual(source.resolve(strict=True), root.resolve() / 'source.mp4')
                    self.assertEqual(replacement.resolve(strict=True), root.resolve() / 'new.mp4')
                    try:
                        replacement.replace(source)
                        swapped = True
                    except PermissionError:
                        if os.name != 'nt':
                            raise
                    options = {'stdin': stdin, 'stdout': PIPE, 'stderr': PIPE, 'check': True}
                    options.update(kwargs)
                    rendered = run(command + ['-frames:v', '1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], **options)
            except FileNotFoundError:
                if not swapped or rendered is None:
                    raise
                changed = True
            self.assertIsNotNone(rendered)
            pixel = rendered.stdout[:3]
            self.assertEqual(len(pixel), 3, rendered.stderr.decode(errors='replace'))
            self.assertGreater(pixel[0], 200)
            self.assertLess(pixel[2], 50)
            self.assertEqual(changed, swapped)

    def test_continuation_uses_handle_without_a_snapshot(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'source.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=3',
                 '-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(source)],check=True)
            clip={'path':str(source),'id':'windows-tail','revision':'1','play_start_ms':0,'end_ms':1000,'duration_ms':3000}
            before={path.relative_to(root) for path in root.rglob('*')}
            proc=open_continuation(clip); data=proc.communicate(timeout=15)[0]
            self.assertEqual(proc.returncode,0)
            self.assertEqual(data[4:8],b'ftyp')
            self.assertEqual({path.relative_to(root) for path in root.rglob('*')},before)

    def test_source_swap_after_handle_open_never_renders_replacement(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'source.mp4'; replacement = root / 'new.mp4'
            for path,color in [(source,'red'),(replacement,'blue')]:
                run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'color={color}:size=160x90:rate=24:duration=2',
                     '-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(path)],check=True)
            info=source.stat()
            sig=':'.join(str(x) for x in (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns))
            clip={'path':str(source),'file_sig':sig,'id':'swap','revision':'1','play_start_ms':0,'end_ms':1000}
            cache=PreviewCache(root); original=cache._run
            def replace_then_render(command, **kwargs):
                replacement.replace(source)
                return original(command, **kwargs)
            try:
                with patch.object(cache,'_run',side_effect=replace_then_render):
                    until=monotonic()+15
                    while monotonic()<until:
                        state=cache.prepare(clip)
                        if state['state']!='preparing':break
                        sleep(.05)
                self.assertEqual(state['state'],'error')
                self.assertFalse(cache.paths(clip)[1].exists())
                self.assertEqual(list(cache.root.iterdir()),[])
            finally:cache.close()

    def test_vfr_long_frame_stops_at_clip_boundary(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'vfr.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=4:duration=11',
                 '-vf',r"select='eq(n,0)+eq(n,1)+eq(n,43)'",'-fps_mode','vfr',
                 '-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(source)], check=True)
            cache=PreviewCache(root)
            try:
                for start,end in [(0,750),(4000,8000),(3000,11000)]:
                    clip={'path':str(source),'id':f'vfr{start}','revision':'1','play_start_ms':start,'end_ms':end}
                    deadline=monotonic()+15
                    while monotonic()<deadline:
                        state=cache.prepare(clip)
                        if state['state']!='preparing':break
                        sleep(.05)
                    self.assertEqual(state['state'],'ready',state)
                    metadata=json.loads(check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','json',str(cache.paths(clip)[1])]))
                    self.assertAlmostEqual(float(metadata['format']['duration']),(end-start)/1000,delta=.05)
            finally:
                cache.close()

    def test_fast_seek_matches_conservative_long_gop_b_frames(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'long-gop.mp4'
            run(['ffmpeg','-nostdin','-v','error',
                 '-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=15',
                 '-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=15',
                 '-c:v','libx264','-threads','1','-preset','veryfast','-bf','2',
                 '-g','240','-keyint_min','240','-sc_threshold','0','-pix_fmt','yuv420p',
                 '-c:a','aac','-b:a','96k',str(source)],check=True)
            clip={'path':str(source),'id':'long','revision':'1','play_start_ms':11500,'end_ms':12500}
            with pin_source(clip) as (pinned,kwargs):
                self.assertEqual(_seek_preroll(pinned,kwargs,clip['play_start_ms']),1500)
            cache=PreviewCache(root)
            try:
                state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                movie=cache.paths(clip)[1]
                self.assertEqual(video_bytes(movie),video_bytes(reference))
                self.assertEqual(audio_bytes(movie),audio_bytes(reference))
                probe=json.loads(check_output(['ffprobe','-v','error','-count_frames','-select_streams','v:0',
                                                '-show_entries','stream=nb_read_frames,start_time','-of','json',str(movie)]))
                video=probe['streams'][0]
                self.assertEqual(int(video['nb_read_frames']),24)
                self.assertAlmostEqual(float(video['start_time']),0,delta=.001)
            finally:
                cache.close()

    def test_fast_continuation_matches_conservative_tail(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'tail.mp4'
            run(['ffmpeg','-nostdin','-v','error',
                 '-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=8',
                 '-f','lavfi','-i',r"aevalsrc='0.2*sin(2*PI*(200+50*t)*t)':s=48000:d=8",
                 '-c:v','libx264','-threads','1','-preset','veryfast','-bf','2',
                 '-g','120','-keyint_min','120','-sc_threshold','0','-pix_fmt','yuv420p',
                 '-c:a','aac','-b:a','96k',str(source)],check=True)
            clip={'path':str(source),'id':'fast-tail','revision':'1','play_start_ms':0,
                  'end_ms':6000,'duration_ms':8000}
            with pin_source(clip) as (pinned,kwargs):
                self.assertEqual(_seek_preroll(pinned,kwargs,clip['end_ms']),1000)
            fast_proc=open_continuation(clip); fast_data=fast_proc.communicate(timeout=15)[0]
            self.assertEqual(fast_proc.returncode,0)
            with pin_source(clip) as (pinned,kwargs):
                command=conversion(pinned,clip['end_ms'])+tracks()+[
                    '-movflags','+frag_keyframe+empty_moov+default_base_moof',
                    '-frag_duration','1000000','-f','mp4','pipe:1']
                options={'stdin':DEVNULL,'stdout':PIPE,'stderr':DEVNULL}
                options.update(kwargs)
                slow=run(command,**options)
            self.assertEqual(slow.returncode,0)
            fast_file=root/'fast-tail.mp4'; slow_file=root/'slow-tail.mp4'
            fast_file.write_bytes(fast_data); slow_file.write_bytes(slow.stdout)
            self.assertEqual(video_bytes(fast_file),video_bytes(slow_file))
            self.assertEqual(audio_bytes(fast_file),audio_bytes(slow_file))

    def test_fast_seek_preserves_vfr_frame_covering_start(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for color in ('red','blue','green'):
                run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'color={color}:size=160x90',
                     '-frames:v','1',str(root/f'{color}.png')],check=True)
            (root/'frames.txt').write_text(
                "file 'red.png'\nduration 0.25\nfile 'blue.png'\nduration 10.5\nfile 'green.png'\nduration 0.25\n",
                encoding='utf-8')
            source=root/'long-frame.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','concat','-safe','0','-i',str(root/'frames.txt'),
                 '-fps_mode','vfr','-c:v','libx264','-threads','1','-preset','veryfast','-g','1',
                 '-pix_fmt','yuv420p',str(source)],check=True)
            packets=json.loads(check_output(['ffprobe','-v','error','-select_streams','v:0',
                                             '-show_entries','packet=pts_time,duration_time','-of','json',
                                             str(source)]))['packets']
            self.assertGreaterEqual(max(float(packet['duration_time']) for packet in packets),10)
            clip={'path':str(source),'id':'long-frame','revision':'1','play_start_ms':4000,'end_ms':5000}
            with pin_source(clip) as (pinned,kwargs):
                self.assertEqual(_seek_preroll(pinned,kwargs,clip['play_start_ms']),1000)
            cache=PreviewCache(root)
            try:
                state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                movie=cache.paths(clip)[1]
                fast=video_bytes(movie); slow=video_bytes(reference)
                self.assertEqual(fast,slow)
                self.assertLess(fast[0],30)
                self.assertGreater(fast[2],220)
            finally:
                cache.close()

    def test_fast_seek_preserves_output_frame_grid_for_fractional_vfr_start(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'fractional-vfr.mp4'
            run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                 'testsrc2=size=160x90:rate=30000/1001:duration=8',
                 '-vf', "select='eq(n,0)+not(eq(n,15)+eq(n,75)+not(mod(n,5)))'",
                 '-fps_mode', 'vfr', '-c:v', 'libx264', '-g', '32', '-threads', '1',
                 str(source)], check=True)
            clip = {'path': str(source), 'id': 'vfr-grid', 'revision': '1',
                    'play_start_ms': 7071, 'end_ms': 7571}
            with pin_source(clip) as (pinned, kwargs):
                self.assertEqual(_seek_preroll(pinned, kwargs, clip['play_start_ms']), 1071)
            cache = PreviewCache(root)
            try:
                self.assertEqual(wait_preview(cache, clip)['state'], 'ready')
                reference = root / 'reference.mp4'
                conservative_render(clip, reference)
                self.assertEqual(video_bytes(cache.paths(clip)[1]), video_bytes(reference))
            finally:
                cache.close()

    def test_fast_seek_keeps_b_frame_and_audio_offset_alignment(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'offset.mp4'
            run(['ffmpeg','-nostdin','-v','error','-itsoffset','1',
                 '-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=8',
                 '-f','lavfi','-i',r"aevalsrc='if(eq(mod(t\,0.1)\,0),0.8,0)':s=48000:d=9",
                 '-map','0:v:0','-map','1:a:0','-c:v','libx264','-threads','1','-preset','veryfast',
                 '-bf','2','-g','120','-keyint_min','120','-sc_threshold','0','-pix_fmt','yuv420p',
                 '-fps_mode','passthrough','-c:a','aac','-b:a','96k',str(source)],check=True)
            probe=json.loads(check_output(['ffprobe','-v','error','-show_entries',
                                            'stream=codec_type,start_time','-of','json',str(source)]))
            starts={stream['codec_type']:float(stream['start_time']) for stream in probe['streams']}
            self.assertEqual(starts['video'],1)
            self.assertEqual(starts['audio'],0)
            clip={'path':str(source),'id':'offset','revision':'1','play_start_ms':6000,'end_ms':8000}
            cache=PreviewCache(root)
            try:
                state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                movie=cache.paths(clip)[1]
                self.assertEqual(video_bytes(movie),video_bytes(reference))
                self.assertEqual(audio_bytes(movie),audio_bytes(reference))
            finally:
                cache.close()

    def test_nonzero_pts_and_complex_container_fall_back_to_scan(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name,extra in (('offset.mp4',['-avoid_negative_ts','disabled']),
                               ('offset.ts',['-muxdelay','0.1'])):
                run(['ffmpeg','-nostdin','-v','error','-f','lavfi',
                     '-i','testsrc2=size=160x90:rate=24:duration=8','-c:v','libx264',
                     '-threads','1','-preset','veryfast','-g','120','-pix_fmt','yuv420p',
                     '-output_ts_offset','5',*extra,str(root/name)],check=True)
                clip={'path':str(root/name),'id':name,'revision':'1','play_start_ms':7000,'end_ms':8000}
                with pin_source(clip) as (pinned,kwargs):
                    self.assertIsNone(_seek_preroll(pinned,kwargs,clip['play_start_ms']))
            run(['ffmpeg','-nostdin','-v','error','-i',str(root/'offset.mp4'),'-c','copy',
                 str(root/'offset.mkv')],check=True)
            clip={'path':str(root/'offset.mkv'),'id':'complex-mkv','revision':'1',
                  'play_start_ms':7000,'end_ms':8000}
            with pin_source(clip) as (pinned,kwargs):
                self.assertIsNone(_seek_preroll(pinned,kwargs,clip['play_start_ms']))
            clip={'path':str(root/'offset.ts'),'id':'complex-ts','revision':'1',
                  'play_start_ms':7000,'end_ms':8000}
            cache=PreviewCache(root)
            try:
                state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                self.assertEqual(video_bytes(cache.paths(clip)[1]),video_bytes(reference))
            finally:
                cache.close()

    def test_missing_ffprobe_uses_conservative_path(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'probe-fallback.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=5',
                 '-c:v','libx264','-threads','1','-preset','veryfast','-g','120','-pix_fmt','yuv420p',
                 str(source)],check=True)
            clip={'path':str(source),'id':'probe-fallback','revision':'1',
                  'play_start_ms':3500,'end_ms':4500}
            original=media_module.executable
            def without_ffprobe(name):
                if name == 'ffprobe':
                    raise RuntimeError('模拟 ffprobe 不可用')
                return original(name)
            cache=PreviewCache(root)
            try:
                with patch.object(media_module,'executable',side_effect=without_ffprobe):
                    state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                self.assertEqual(video_bytes(cache.paths(clip)[1]),video_bytes(reference))
            finally:
                cache.close()

    def test_short_video_keeps_its_first_frame(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'short.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=red:size=160x90:rate=24:duration=0.8',
                 '-c:v','libx264','-threads','1','-preset','veryfast','-pix_fmt','yuv420p',str(source)],check=True)
            clip={'path':str(source),'id':'short','revision':'1','play_start_ms':300,'end_ms':700}
            with pin_source(clip) as (pinned,kwargs):
                self.assertIsNone(_seek_preroll(pinned,kwargs,clip['play_start_ms']))
            cache=PreviewCache(root)
            try:
                state=wait_preview(cache,clip)
                self.assertEqual(state['state'],'ready',state)
                reference=root/'reference.mp4'; conservative_render(clip,reference)
                fast=video_bytes(cache.paths(clip)[1])
                self.assertEqual(fast,video_bytes(reference))
                self.assertGreater(fast[0],220)
            finally:
                cache.close()

    def test_fast_seek_failure_retries_conservative_path(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'retry.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=6',
                 '-c:v','libx264','-threads','1','-preset','veryfast','-g','120','-pix_fmt','yuv420p',
                 str(source)],check=True)
            clip = {'path': str(source), 'revision': '1', 'play_start_ms': 4000, 'end_ms': 5000}
            reference = root / 'reference.mp4'
            conservative_render(clip, reference)
            with TemporaryDirectory(dir=root) as cache_dir:
                cache = PreviewCache(Path(cache_dir))
                original = cache._run
                try:
                    for failure in ('error', 'empty'):
                        with self.subTest(failure=failure):
                            attempts = []
                            def fail_fast(command, *, report=True, **kwargs):
                                if '-noaccurate_seek' not in command:
                                    return original(command, report=report, **kwargs)
                                self.assertFalse(report)
                                attempts.append(command)
                                if failure == 'error':
                                    raise RuntimeError('模拟快速定位失败')
                                Path(command[-1]).touch()
                            media_clip = dict(clip, id=failure)
                            with patch.object(cache, '_run', side_effect=fail_fast):
                                state = wait_preview(cache, media_clip)
                            self.assertEqual(state['state'], 'ready', state)
                            self.assertEqual(len(attempts), 1)
                            self.assertEqual(video_bytes(cache.paths(media_clip)[1]), video_bytes(reference))
                finally:
                    cache.close()

    @unittest.skipUnless(os.name == 'nt', 'requires Windows fd protocol')
    def test_windows_fd_fast_seek_matches_conservative_path(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'windows-fast.mp4'
            run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=24:duration=5',
                 '-c:v','libx264','-threads','1','-preset','veryfast','-g','120','-pix_fmt','yuv420p',
                 str(source)],check=True)
            clip={'path':str(source),'id':'windows-fast','revision':'1','play_start_ms':3500,'end_ms':4500}
            fast=root/'fast.mp4'; slow=root/'slow.mp4'
            with pin_source(clip) as (pinned,kwargs):
                preroll=_seek_preroll(pinned,kwargs,clip['play_start_ms'])
                self.assertEqual(preroll,1500)
                options={'stdin':DEVNULL,'stdout':DEVNULL,'stderr':PIPE,'check':True}
                options.update(kwargs)
                command=conversion(pinned,clip['play_start_ms'],seek_preroll_ms=preroll)
                run(command+['-t','1.000']+tracks()+['-movflags','+faststart',str(fast)],**options)
                if kwargs.get('stdin') is not None:
                    kwargs['stdin'].seek(0)
                command=conversion(pinned,clip['play_start_ms'])
                run(command+['-t','1.000']+tracks()+['-movflags','+faststart',str(slow)],**options)
            self.assertEqual(video_bytes(fast),video_bytes(slow))

    def test_preview_excludes_sound_after_end_continuation_contains_it(self):
        with TemporaryDirectory() as folder:
            root=Path(folder); source=root/'source.mp4'
            run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','testsrc2=size=320x180:rate=24:duration=4',
                 '-f','lavfi','-i',r'aevalsrc=if(gte(t\,2)\,0.25*sin(2*PI*440*t)\,0):s=48000:d=4',
                 '-c:v','libx264','-threads','1','-c:a','aac',str(source)],check=True)
            clip={'path':str(source),'id':'edge','revision':'1','play_start_ms':500,'start_ms':1000,'end_ms':2000,'duration_ms':4000}
            cache=PreviewCache(root)
            try:
                deadline=monotonic()+15
                while monotonic()<deadline:
                    state=cache.prepare(clip)
                    if state['state']!='preparing':break
                    sleep(.05)
                self.assertEqual(state['state'],'ready',state)
                proc=open_continuation(clip); data=proc.communicate(timeout=15)[0]
                self.assertEqual(proc.returncode,0)
                tail=root/'tail.mp4';tail.write_bytes(data)
                def peak(path):
                    pcm=array('h');pcm.frombytes(check_output(['ffmpeg','-v','error','-i',str(path),'-map','0:a','-f','s16le','-']))
                    return max(map(abs,pcm))
                self.assertLess(peak(cache.paths(clip)[1]),100)
                self.assertGreater(peak(tail),1024)
            finally:
                cache.close()


if __name__=='__main__': unittest.main()
