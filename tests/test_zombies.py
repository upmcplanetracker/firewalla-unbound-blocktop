"""No process may be left behind as a zombie, whether a command works, fails or times out.

1,173 of them had piled up under blocktop: ssh leaves a process for reusing its connection
(ControlPersist), and when that ended, PID 1 of the container inherited it. PID 1 was blocktop,
which only waits for processes it started itself. Zombies count towards the container's process
limit, so at some point ssh could not be started any more.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
ROOT = TESTS.parent


def entrypoint() -> list[str]:
    """The image's ENTRYPOINT."""
    line = re.search(r"^ENTRYPOINT (.+)$", (ROOT / "Dockerfile").read_text(), re.MULTILINE)
    assert line is not None
    command: list[str] = json.loads(line[1])
    return command


def run_cycles(*prefix: str, as_pid_1: bool = False) -> subprocess.CompletedProcess[str]:
    """Run zombie_cycles.py under ``prefix``."""
    env = {
        **os.environ,
        "PATH": f"{TESTS / 'fake_ssh'}:{os.environ['PATH']}",
        "PYTHONPATH": str(ROOT),
    }
    flags = ["--as-pid-1"] if as_pid_1 else []
    return subprocess.run(
        [*prefix, sys.executable, str(TESTS / "zombie_cycles.py"), *flags],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_none_are_left_under_the_init_of_the_image() -> None:
    init = entrypoint()[:-1]
    assert Path(init[0]).name == "tini", "the image needs an init as PID 1"
    if shutil.which(init[0]) is None:
        assert "CI" not in os.environ, "CI installs tini for this test"
        pytest.skip(f"{init[0]} is not installed")
    # -s makes tini inherit left-over processes here as it does as PID 1 in the container.
    assert "-s" in init
    done = run_cycles(*init)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_check_sees_the_zombies_of_an_app_that_is_pid_1() -> None:
    done = run_cycles(as_pid_1=True)
    assert done.returncode == 1, done.stdout + done.stderr
    # The app's own children are not among them: those are waited for, also after a timeout.
    left = done.stdout.splitlines()[1:]
    assert left
    assert all(line.endswith("sleep") for line in left), done.stdout
