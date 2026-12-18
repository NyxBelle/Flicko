"""
Killable subprocesses for lease-guarded jobs (roadmap P0.4).

A job runs inside `guarded(guard)`. Every FFmpeg, ffprobe or Remotion process it
starts through `run()` is registered with that guard. When the job's lease is
lost, `guard.abort()` kills them all (the whole process group on Linux, so
Remotion's Chromium children die too) and any later `run()` raises LeaseLost.

LeaseLost derives from BaseException on purpose: the render pipeline has several
`except Exception` fallbacks (music mix, watermark, Remotion), and a lost lease
must not be swallowed by them and turned into "carry on with a fallback".
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

_local = threading.local()


class LeaseLost(BaseException):
    """The worker no longer holds the job: stop at once and write nothing."""


class Guard:
    def __init__(self) -> None:
        self.lost = threading.Event()
        self._lock = threading.Lock()
        self._procs: set = set()

    def add(self, p: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(p)
            lost = self.lost.is_set()
        if lost:
            _kill(p)

    def remove(self, p: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(p)

    def abort(self) -> None:
        """Mark the lease lost and kill every running child process."""
        with self._lock:
            self.lost.set()
            procs = list(self._procs)
        for p in procs:
            _kill(p)

    def check(self) -> None:
        if self.lost.is_set():
            raise LeaseLost()


def current() -> Optional[Guard]:
    return getattr(_local, "guard", None)


@contextmanager
def guarded(guard: Guard) -> Iterator[Guard]:
    prev = current()
    _local.guard = guard
    try:
        yield guard
    finally:
        _local.guard = prev


def _kill(p: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run(
    cmd,
    *,
    capture_output: bool = False,
    text: bool = False,
    timeout: Optional[float] = None,
    check: bool = False,
    cwd: Optional[str] = None,
    shell: bool = False,
) -> subprocess.CompletedProcess:
    """subprocess.run() replacement whose process dies with the job's lease."""
    guard = current()
    if guard is not None:
        guard.check()

    kwargs: dict = {"cwd": cwd, "shell": shell, "text": text}
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if os.name == "posix":
        kwargs["start_new_session"] = True  # own process group, so killpg reaches children

    p = subprocess.Popen(cmd, **kwargs)
    if guard is not None:
        guard.add(p)
    try:
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(p)
            p.communicate()
            raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        if guard is not None:
            guard.remove(p)

    if guard is not None and guard.lost.is_set():
        raise LeaseLost()
    if check and p.returncode != 0:
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
