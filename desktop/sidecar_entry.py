"""Frozen service entry point. Keep the same arguments as python -m cueback."""

import os
import signal
import sys
import threading

from cueback.__main__ import main


def watch_desktop_pipe():
    # The native launcher is the only writer. Also clean up after a GUI crash.
    if os.name == 'posix' and os.getpgrp() == os.getpid():
        sys.stdin.buffer.read(1)
        os.killpg(os.getpgrp(), signal.SIGTERM)


if __name__ == '__main__':
    if sys.platform.startswith('linux'):
        # FFmpeg from the distribution must resolve its own shared libraries.
        library_path = os.environ.pop('LD_LIBRARY_PATH_ORIG', None)
        if library_path is None:
            os.environ.pop('LD_LIBRARY_PATH', None)
        else:
            os.environ['LD_LIBRARY_PATH'] = library_path
    if os.environ.pop('CUEBACK_DESKTOP_PIPE', None) == '1':
        threading.Thread(target=watch_desktop_pipe, daemon=True).start()
    raise SystemExit(main())
