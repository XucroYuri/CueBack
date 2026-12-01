from array import array
from pathlib import Path
from subprocess import run, check_output
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import shutil
import unittest

from cueback.media import PreviewCache, open_continuation


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class MediaBoundaryTests(unittest.TestCase):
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
