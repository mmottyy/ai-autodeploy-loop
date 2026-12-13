"""Run a bounded Codex invocation and reap descendants, including separate sessions."""

import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def reap_descendants(children):
    # After the timeout process is reaped, orphaned descendants are reparented
    # here. Reap each generation before reading the next snapshot.
    while True:
        for child in children.read_text().split():
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            time.sleep(0.02)


def main(argv):
    if len(argv) == 1 and argv[0] == "--check":
        seconds = None
    else:
        seconds = int(argv[0])
        if seconds < 1 or len(argv) < 2:
            raise ValueError("expected a positive timeout and a command")

    libc = ctypes.CDLL(None, use_errno=True)
    # Linux PR_SET_CHILD_SUBREAPER. Orphans stay with this supervisor even
    # when Codex or a tool starts a separate process group or session.
    if libc.prctl(36, ctypes.c_ulong(1), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)):
        raise OSError(ctypes.get_errno(), "could not enable child subreaping")
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    children.read_text()
    if seconds is None:
        return 0

    interrupted = None

    def stop(signum, _frame):
        nonlocal interrupted
        interrupted = signum

    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop)

    # close_fds keeps the loop's workspace lock private to trusted processes.
    with subprocess.Popen(
        ["timeout", "--kill-after=5s", f"{seconds}s", *argv[1:]],
        close_fds=True,
        start_new_session=True,
    ) as process:
        try:
            while process.poll() is None and interrupted is None:
                try:
                    process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            reap_descendants(children)
    if interrupted is not None:
        return 128 + interrupted
    return process.returncode if process.returncode >= 0 else 128 - process.returncode


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (IndexError, OSError, ValueError):
        print("codex supervisor: invalid invocation or process isolation unavailable", file=sys.stderr)
        sys.exit(125)
