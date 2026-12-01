from array import array
from pathlib import Path
import json
from subprocess import run, check_output
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import shutil
import unittest
from unittest.mock import patch

from cueback.media import PreviewCache, open_continuation


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class MediaBoundaryTests(unittest.TestCase):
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
