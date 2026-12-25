"""Run many ssh commands, some of which fail or time out, and count the zombies left behind.

For test_zombies.py, and for the release workflow, which runs it inside the finished image. Needs
``fake_ssh`` first on the PATH: like ssh with ControlPersist, it leaves a process that outlives
it, and that becomes a zombie unless whoever inherits it (PID 1 in a container) cleans it up.

``--as-pid-1``: inherit those processes here, like an app that is PID 1 itself.
"""

from __future__ import annotations

import contextlib
import ctypes
import shutil
import sys
import tempfile
import time
from dataclasses import replace
from functools import partial
from pathlib import Path

from blocktop import config
from blocktop.remote import Remote, RemoteError

CYCLES = 24
PR_SET_CHILD_SUBREAPER = 36


def zombies() -> list[str]:
    """``pid ppid name`` of every zombie this process can see."""
    found = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            head, _, rest = stat.read_text().rpartition(")")
        except OSError:
            continue  # gone meanwhile
        state, ppid = rest.split()[:2]
        pid, _, name = head.partition(" (")
        if state == "Z":
            found.append(f"{pid} {ppid} {name}")
    return found


def _ignore(_line: str, _is_err: bool) -> None:
    pass


def _fail(_line: str, _is_err: bool) -> None:
    raise KeyError("the caller failed")


def cycles(remote: Remote) -> None:
    """Every way of running a command, each succeeding, failing, timing out and interrupted."""
    for n in range(CYCLES):
        cmd, timeout = (("echo", 10.0), ("fail", 10.0), ("hang", 0.3))[n % 3]
        for run in (
            partial(remote._run, cmd, timeout=timeout),
            partial(remote.run_rc, cmd, timeout=timeout),
            partial(remote.stream, cmd, timeout, _ignore),
            partial(remote.stream, "echo", timeout, _fail),
        ):
            with contextlib.suppress(RemoteError, KeyError):
                run()


def main() -> int:
    """Print the zombies that are left; exit 1 if there are any."""
    if "--as-pid-1" in sys.argv:
        ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    ssh = shutil.which("ssh") or ""
    if "fake_ssh" not in ssh:
        print(f"fake_ssh is not first on the PATH (ssh is {ssh!r})", file=sys.stderr)
        return 2
    before = set(zombies())
    with tempfile.TemporaryDirectory() as tmp:
        cfg = config.load({"FW_HOST": "192.0.2.1"}, require_ssh=False)
        cycles(Remote(replace(cfg, run_dir=Path(tmp))))
        time.sleep(1.5)  # let the last left-over process end, and be cleaned up
    seen = set(zombies()) - before
    time.sleep(0.5)  # a process that ended just now is a zombie for a moment, too
    left = sorted(seen & set(zombies()))
    print(f"{len(left)} zombies after {CYCLES * 4} commands", *left, sep="\n")
    return 1 if left else 0


if __name__ == "__main__":
    raise SystemExit(main())
