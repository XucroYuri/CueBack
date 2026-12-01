from array import array
from pathlib import Path
import json
from subprocess import run, check_output, PIPE, DEVNULL
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import os
import shutil
import unittest
from unittest.mock import patch

from cueback.media import (PreviewCache, conversion, file_signature, inspect_handle, inspect_path,
                           open_continuation, pin_source)


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class MediaBoundaryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'requires native Windows file IDs')
    def test_windows_file_id_matches_python_stat(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'source.mp4'
            source.write_bytes(b'not a movie, only identity matters')
            by_path = inspect_path(source)
            path_reference = os.stat(source)
            with source.open('rb') as stream:
                by_handle = inspect_handle(stream)
                handle_reference = os.fstat(stream.fileno())
            for attribute in ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns'):
                self.assertEqual(getattr(by_path, attribute), getattr(path_reference, attribute), attribute)
                self.assertEqual(getattr(by_handle, attribute), getattr(handle_reference, attribute), attribute)
                self.assertEqual(getattr(path_reference, attribute), getattr(handle_reference, attribute), attribute)
            self.assertEqual(file_signature(by_path), file_signature(by_handle))

    def test_pin_reads_the_opened_handle_not_the_swapped_path(self):
        with TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'source.mp4'; replacement = root / 'new.mp4'
            for path,color in [(source,'red'),(replacement,'blue')]:
                run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',f'color={color}:size=160x90:rate=24:duration=2',
                     '-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(path)],check=True)
            info=source.stat()
            sig=':'.join(str(x) for x in (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns))
            clip={'path':str(source),'file_sig':sig,'id':'windows','revision':'1','play_start_ms':0,'end_ms':1000}
            swapped=False; changed=None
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
                    if os.name == 'nt':
                        try:
                            replacement.replace(source); swapped=True
                        except OSError:
                            pass
                    options={'stdin':stdin,'stdout':PIPE,'stderr':PIPE,'check':True}
                    options.update(kwargs)
                    rendered=run(command+['-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','-'],**options)
                    if os.name != 'nt':
                        replacement.replace(source); swapped=True
            except FileNotFoundError as exc:
                changed=exc
            pixel=rendered.stdout[:3]
            self.assertEqual(len(pixel),3,rendered.stderr.decode(errors='replace'))
            self.assertGreater(pixel[0],200); self.assertLess(pixel[2],50)
            self.assertEqual(changed is not None,swapped)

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
