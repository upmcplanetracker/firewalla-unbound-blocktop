"""Remote operations on the Firewalla over OpenSSH.

Only coreutils/findutils already on FireOS and Firewalla's bundled
``unbound-control`` are used; nothing is installed. Every command string is
built from validated configuration plus integers and file names that have been
checked against :data:`ROTATED_RE` / the configured active name, and quoted
with :func:`shlex.quote`. Remote output is never interpolated into commands.

The ``prefix`` argv is ``ssh … user@host`` in production; tests substitute
``["bash", "-c"]`` to execute the exact same command strings locally.
"""

from __future__ import annotations

import ipaddress
import math
import queue
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, BinaryIO

from blocktop.allow import MAX_ALLOW_BYTES
from blocktop.config import Config

ROTATED_SUFFIX_RE = re.compile(r"^\.[0-9]{10}$")
# Firewalla's device hashes: host:mac:<upper-case MAC>; fields tried for a display name, in
# order. bname/bonjourName come from Bonjour and can be wrong (a host sharing a printer shows
# up as "Generic PCL Laser Printer"), so they are the last resort, after every other name.
FW_MAC_RE = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")
FW_NAME_FIELDS = (
    "name",
    "userLocalDomain",
    "localDomain",
    "dhcpName",
    "dnsmasq.dhcp.leaseName",
    "bname",
    "bonjourName",
)
FW_SUFFIX_KEY = "local:domain:suffix"
ACL_ARCHIVE_RE = re.compile(r"\.([0-9]{1,3})\.gz$")
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024  # decompressed bytes read from one rotated ACL file
IP_BATCH = 200  # addresses per redis-cli call
# Blocklist file names returned by `find` are only used if they look like this.
LIST_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


class RemoteError(Exception):
    """A remote command failed. ``kind`` is a short machine-readable reason."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind


@dataclass(frozen=True, slots=True)
class RemoteFile:
    """A file in the remote log directory."""

    inode: int
    size: int
    name: str


@dataclass(frozen=True, slots=True)
class RemoteListFile:
    """A candidate blocklist file in ``LIST_DIR``."""

    name: str
    mtime: int
    size: int


def ssh_prefix(cfg: Config) -> list[str]:
    """argv prefix for a hardened, non-interactive ssh connection."""
    cfg.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return [
        "ssh",
        "-F",
        "/dev/null",
        "-i",
        str(cfg.fw_ssh_key),
        "-p",
        str(cfg.fw_port),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={cfg.fw_known_hosts}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        f"ConnectTimeout={cfg.ssh_connect_timeout}",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={cfg.run_dir}/ssh-%C",
        "-o",
        "ControlPersist=120",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-T",
        f"{cfg.fw_user}@{cfg.fw_host}",
        "--",
    ]


def _classify(stderr: str) -> str:
    s = stderr.lower()
    if "host key verification failed" in s or "remote host identification" in s:
        return "hostkey"
    if "permission denied" in s or "too many authentication failures" in s:
        return "auth"
    if "timed out" in s:
        return "timeout"
    if (
        "could not resolve" in s
        or "no route" in s
        or "connection refused" in s
        or "network is unreachable" in s
        or "connection reset" in s
    ):
        return "network"
    return "ssh"


class Remote:
    """Typed wrapper over the handful of remote commands blocktop needs."""

    def __init__(self, cfg: Config, prefix: list[str] | None = None) -> None:
        self.cfg = cfg
        self.prefix = prefix if prefix is not None else ssh_prefix(cfg)
        self.timeout = float(cfg.pull_timeout_seconds)
        self._dir = cfg.fw_log_dir
        self._active = cfg.fw_log_name

    # ---------------------------------------------------------------- core

    def _run(self, cmd: str, out: BinaryIO | None = None, timeout: float | None = None) -> bytes:
        argv = [*self.prefix, cmd]
        try:
            proc = subprocess.run(
                argv,
                stdout=out if out is not None else subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                timeout=timeout or self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RemoteError("timeout", f"command exceeded {exc.timeout:.0f}s") from exc
        except OSError as exc:
            raise RemoteError("exec", exc.strerror or str(exc)) from exc
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        if proc.returncode == 255 and self.prefix and self.prefix[0] == "ssh":
            last = stderr.splitlines()[-1] if stderr else "ssh failed"
            raise RemoteError(_classify(stderr), last)
        if proc.returncode != 0:
            raise RemoteError("command", f"exit {proc.returncode}: {stderr[-300:]}")
        return proc.stdout if out is None else b""

    def run_rc(
        self, cmd: str, data: bytes | None = None, timeout: float | None = None
    ) -> tuple[int, bytes, str]:
        """Run ``cmd`` and return ``(exit code, stdout, stderr)`` without treating a non-zero
        exit as an error (the list script uses 2 for "finished, but not clean"). ``data`` goes
        to stdin, so user text never has to be put into the command string. Connection
        failures and timeouts still raise :class:`RemoteError`."""
        argv = [*self.prefix, cmd]
        try:
            proc = subprocess.run(
                argv,
                input=data if data is not None else b"",
                capture_output=True,
                timeout=timeout or self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RemoteError("timeout", f"command exceeded {exc.timeout:.0f}s") from exc
        except OSError as exc:
            raise RemoteError("exec", exc.strerror or str(exc)) from exc
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        if proc.returncode == 255 and self.prefix and self.prefix[0] == "ssh":
            last = stderr.splitlines()[-1] if stderr else "ssh failed"
            raise RemoteError(_classify(stderr), last)
        return proc.returncode, proc.stdout, stderr

    def stream(
        self, cmd: str, timeout: float, on_line: Callable[[str, bool], None]
    ) -> tuple[int, str]:
        """Run ``cmd`` and call ``on_line(line, is_stderr)`` for every output line as it
        arrives, on the calling thread (so it may use thread-bound objects such as a SQLite
        connection). Returns ``(exit code, stderr tail)``; the process is killed after
        ``timeout`` seconds."""
        argv = [*self.prefix, cmd]
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise RemoteError("exec", exc.strerror or str(exc)) from exc
        lines: queue.Queue[tuple[str, bool] | None] = queue.Queue()

        def pump(pipe: IO[str], is_err: bool) -> None:
            for raw in pipe:
                lines.put((raw.rstrip("\n"), is_err))
            lines.put(None)  # this pipe is done

        for pipe, is_err in ((proc.stdout, False), (proc.stderr, True)):
            threading.Thread(target=pump, args=(pipe, is_err), daemon=True).start()
        tail: list[str] = []
        try:
            self._pump(proc, lines, tail, timeout, on_line)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        rc = proc.wait()
        if rc == 255 and self.prefix and self.prefix[0] == "ssh":
            raise RemoteError(_classify("\n".join(tail)), tail[-1] if tail else "ssh failed")
        return rc, "\n".join(tail)

    @staticmethod
    def _pump(
        proc: subprocess.Popen[str],
        lines: queue.Queue[tuple[str, bool] | None],
        tail: list[str],
        timeout: float,
        on_line: Callable[[str, bool], None],
    ) -> None:
        deadline = time.monotonic() + timeout
        open_pipes = 2
        while open_pipes:
            # Checked on every line, not only after a quiet spell: a command that keeps
            # printing must still stop at its timeout.
            if time.monotonic() > deadline:
                raise RemoteError("timeout", f"command exceeded {timeout:.0f}s")
            try:
                item = lines.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                open_pipes -= 1
                continue
            text, is_err = item
            if is_err:
                tail.append(text)
                del tail[:-20]
            on_line(text, is_err)

    def _path(self, name: str) -> str:
        if not self.is_ours(name):
            raise RemoteError("refused", "file name outside blocktop's namespace")
        return shlex.quote(f"{self._dir}/{name}")

    def is_ours(self, name: str) -> bool:
        """True for the active log name or a blocktop-rotated sibling."""
        if name == self._active:
            return True
        return name.startswith(self._active) and bool(
            ROTATED_SUFFIX_RE.fullmatch(name[len(self._active) :])
        )

    def is_rotated(self, name: str) -> bool:
        """True for ``<active>.<10-digit epoch>``."""
        return name != self._active and self.is_ours(name)

    # ------------------------------------------------------------ queries

    def now(self) -> int:
        """The Firewalla's clock (epoch seconds, ``date +%s``)."""
        out = self._run("date +%s").strip()
        if not out.isdigit():
            raise RemoteError("clock", "unexpected output from date")
        return int(out)

    def list_files(self) -> list[RemoteFile]:
        """Active + rotated log files with inode and size."""
        cmd = (
            f"find {shlex.quote(self._dir)} -maxdepth 1 -type f "
            f"-name {shlex.quote(self._active + '*')} -printf '%i %s %f\\n'"
        )
        files: list[RemoteFile] = []
        for line in self._run(cmd).decode("utf-8", "replace").splitlines():
            parts = line.split(" ", 2)
            if (
                len(parts) == 3
                and parts[0].isdigit()
                and parts[1].isdigit()
                and self.is_ours(parts[2])
            ):
                files.append(RemoteFile(int(parts[0]), int(parts[1]), parts[2]))
        return files

    def head_sha(self, name: str, length: int) -> str:
        """sha256 of the first ``length`` bytes."""
        out = self._run(f"set -o pipefail; head -c {int(length)} -- {self._path(name)} | sha256sum")
        return out.split()[0].decode()

    def range_sha(self, name: str, start: int, end: int | None = None) -> str:
        """sha256 of bytes ``[start, end)``; ``end=None`` means to EOF.

        Pass ``end`` when the file may still be growing: only the bytes blocktop has
        already read are hashed, so a late append cannot look like corruption.
        """
        path = self._path(name)
        if end is None:
            bound = f"tail -c +{int(start) + 1} -- {path}"
        else:
            bound = f"head -c {int(end)} -- {path} | tail -c +{int(start) + 1}"
        out = self._run(f"set -o pipefail; {bound} | sha256sum")
        return out.split()[0].decode()

    def file_size(self, name: str) -> int:
        """Current size in bytes of one of blocktop's log files."""
        return int(self._run(f"stat -c %s -- {self._path(name)}").split()[0])

    def read(self, name: str, offset: int, length: int, out: BinaryIO) -> None:
        """Stream bytes ``[offset, offset+length)`` into ``out``."""
        # single GNU dd process: no pipe, so no SIGPIPE ambiguity
        self._run(
            f"dd if={self._path(name)} bs=1M iflag=skip_bytes,count_bytes "
            f"skip={int(offset)} count={int(length)} status=none",
            out=out,
        )

    # ----------------------------------------------------------- mutations

    def rotated_name(self, epoch: int) -> str:
        """``<name>.<10-digit epoch>``: what :meth:`rename_active` renames the log to."""
        return f"{self._active}.{int(epoch):010d}"

    def rename_active(self, epoch: int) -> str:
        """Rename the active log to ``<name>.<epoch>``; never overwrites."""
        dst = self.rotated_name(epoch)
        src_q, dst_q = self._path(self._active), self._path(dst)
        self._run(f"test ! -e {dst_q} && mv -- {src_q} {dst_q}")
        return dst

    def restore_active(self, rotated: str) -> None:
        """Undo :meth:`rename_active` if the active name is still free."""
        self._run(
            f"test ! -e {self._path(self._active)} && "
            f"mv -- {self._path(rotated)} {self._path(self._active)}"
        )

    def _control(self, command: str) -> bytes:
        """Run Firewalla's bundled ``unbound-control`` (needs its own libhiredis)."""
        d = shlex.quote(self.cfg.fw_unbound_dir)
        conf = shlex.quote(f"{self.cfg.fw_unbound_dir}/unbound.conf")
        ctl = shlex.quote(f"{self.cfg.fw_unbound_dir}/unbound-control")
        return self._run(f"LD_LIBRARY_PATH={d} {ctl} -c {conf} {command}")

    def log_reopen(self) -> None:
        """Ask Unbound to reopen its logfile (no reload, cache kept)."""
        out = self._control("log_reopen")
        if b"ok" not in out:
            raise RemoteError("reopen", out.decode("utf-8", "replace").strip()[:200])

    def list_blocklist_files(self) -> list[RemoteListFile]:
        """Files in ``LIST_DIR`` matching ``LIST_PATTERN`` (no dot files), with mtime and size."""
        cmd = (
            f"find {shlex.quote(self.cfg.list_dir)} -maxdepth 1 -type f "
            f"-name {shlex.quote(self.cfg.list_pattern)} ! -name '.*' -printf '%T@ %s %f\\n'"
        )
        files: list[RemoteListFile] = []
        for line in self._run(cmd).decode("utf-8", "replace").splitlines():
            parts = line.split(" ", 2)
            if len(parts) != 3 or not parts[1].isdigit() or not LIST_FILE_RE.fullmatch(parts[2]):
                continue
            try:
                mtime = int(float(parts[0]))
            except ValueError:
                continue
            files.append(RemoteListFile(parts[2], mtime, int(parts[1])))
        return sorted(files, key=lambda f: f.name)

    def read_blocklist_file(self, name: str, out: BinaryIO) -> None:
        """Stream one list file into ``out`` (name re-checked; never a path)."""
        if not LIST_FILE_RE.fullmatch(name):
            raise RemoteError("refused", "unexpected list file name")
        path = shlex.quote(f"{self.cfg.list_dir}/{name}")
        self._run(f"dd if={path} bs=1M status=none", out=out)

    def read_allow_file(self) -> str:
        """Contents of ``ALLOW_FILE`` (first 64 KiB), or ``""`` if it doesn't exist."""
        path = shlex.quote(self.cfg.allow_file)
        out = self._run(f"if test -f {path}; then head -c {MAX_ALLOW_BYTES} -- {path}; fi")
        return out.decode("utf-8", "replace")

    def stats(self) -> tuple[int, int, float | None]:
        """``(total.num.queries, total.num.cachehits, time.up)`` without resetting the counters.

        ``time.up`` (seconds since Unbound started) tells a restart from a counter that only
        grew; ``None`` if the output has no usable value.
        """
        text = self._control("stats_noreset").decode("utf-8", "replace")
        values = parse_stats(text)
        try:
            return values["total.num.queries"], values["total.num.cachehits"], parse_uptime(text)
        except KeyError as exc:
            raise RemoteError("stats", f"missing {exc.args[0]} in stats output") from exc

    # ------------------------------------------------- dnsmasq ACL log (read-only)

    def acl_files(self) -> tuple[RemoteFile | None, RemoteFile | None]:
        """``(ACL_LOG, ACL_LOG.1)`` with inode and size; ``None`` where a file is missing."""
        paths = [self.cfg.acl_log, f"{self.cfg.acl_log}.1"]
        cmd = "; ".join(
            f"if test -f {shlex.quote(p)}; then stat -c '%i %s' -- {shlex.quote(p)};"
            " else echo -; fi"
            for p in paths
        )
        lines = self._run(cmd).decode("utf-8", "replace").splitlines()
        found: list[RemoteFile | None] = []
        for path, line in zip(paths, [*lines, "-", "-"], strict=False):
            parts = line.split()
            ok = len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()
            found.append(RemoteFile(int(parts[0]), int(parts[1]), path) if ok else None)
        return found[0], found[1]

    def acl_archives(self) -> list[tuple[int, int]]:
        """``[(n, mtime)]`` of the gzipped rotations ``ACL_LOG.N.gz`` (read-only ``stat``).

        The mtime of a rotated file is when it was last written, i.e. when it was rotated.
        """
        path = shlex.quote(self.cfg.acl_log)
        cmd = (
            f'for f in {path}.[0-9]*.gz; do if test -f "$f"; then stat -c "%Y %n" -- "$f"; fi; done'
        )
        prefix = f"{self.cfg.acl_log}."
        found: list[tuple[int, int]] = []
        for line in self._run(cmd).decode("utf-8", "replace").splitlines():
            stamp, _, name = line.partition(" ")
            m = ACL_ARCHIVE_RE.search(name)
            if stamp.isdigit() and name.startswith(prefix) and m and name == f"{prefix}{m[1]}.gz":
                found.append((int(m[1]), int(stamp)))
        return found

    def read_acl_archive(self, n: int, out: BinaryIO) -> None:
        """Stream ``ACL_LOG.<n>.gz`` decompressed (``zcat``, capped at ``MAX_ARCHIVE_BYTES``).

        Fails (``RemoteError("command")``) if ``zcat`` does: a truncated or corrupt archive
        (one logrotate is still writing) must not pass for a complete one. ``zcat`` killed by
        SIGPIPE (141) only means the cap was reached.
        """
        if not 1 <= n <= 999:
            raise RemoteError("refused", "unexpected ACL archive number")
        path = shlex.quote(f"{self.cfg.acl_log}.{int(n)}.gz")
        self._run(
            f"zcat -- {path} | head -c {MAX_ARCHIVE_BYTES}; "
            's="${PIPESTATUS[0]}"; [ "$s" = 0 ] || [ "$s" = 141 ]',
            out=out,
        )

    def acl_heads(self, length: int) -> tuple[str | None, str | None]:
        """sha256 of the first ``length`` bytes of ``(ACL_LOG, ACL_LOG.1)``; ``None`` if missing.

        Tells a file emptied in place (logrotate ``copytruncate``: same inode, new content)
        from one that just grew, and finds the copy of the old content in ``.1``.
        """
        paths = [self.cfg.acl_log, f"{self.cfg.acl_log}.1"]
        cmd = "; ".join(
            f"if test -f {shlex.quote(p)}; then head -c {int(length)} -- {shlex.quote(p)}"
            " | sha256sum; else echo -; fi"
            for p in paths
        )
        lines = self._run(f"set -o pipefail; {cmd}").decode("utf-8", "replace").splitlines()
        heads: list[str | None] = []
        for line in [*lines, "-", "-"][:2]:
            digest = line.split()[0] if line.strip() else "-"
            heads.append(digest if len(digest) == 64 else None)
        return heads[0], heads[1]

    def read_acl(self, suffix: str, inode: int, offset: int, length: int, out: BinaryIO) -> None:
        """Stream ``[offset, offset+length)`` of ``ACL_LOG<suffix>`` if it is still ``inode``.

        Raises ``RemoteError("moved")`` if Firewalla rotated the file since it was listed.
        """
        if suffix not in {"", ".1"}:
            raise RemoteError("refused", "unexpected ACL log suffix")
        path = shlex.quote(self.cfg.acl_log + suffix)
        try:
            self._run(
                f'test "$(stat -c %i -- {path} 2>/dev/null)" = {int(inode)} || exit 3; '
                f"dd if={path} bs=1M iflag=skip_bytes,count_bytes "
                f"skip={int(offset)} count={int(length)} status=none",
                out=out,
            )
        except RemoteError as exc:
            if exc.kind == "command" and str(exc).startswith("command: exit 3:"):
                raise RemoteError("moved", "ACL log rotated during the read") from exc
            raise

    # ------------------------------------- Firewalla device names (Redis, read-only)

    def firewalla_names(self, macs: list[str]) -> tuple[str, dict[str, list[str]]]:
        """``(lan_suffix, {MAC: [one value per field of FW_NAME_FIELDS]})``.

        One ``redis-cli`` per call, commands on stdin (``HMGET`` / ``GET`` only, read-only).
        MACs must be ``AA:BB:…`` (checked; anything else is refused before the call). Empty
        strings where Firewalla has no value. Raises ``RemoteError("names")`` if the reply
        does not line up (e.g. a value with a newline in it).
        """
        for mac in macs:
            if not FW_MAC_RE.fullmatch(mac):
                raise RemoteError("refused", "unexpected MAC format")
        cmds = [f"HMGET host:mac:{mac} {' '.join(FW_NAME_FIELDS)}" for mac in macs]
        cmds.append(f"GET {FW_SUFFIX_KEY}")
        script = " ".join(shlex.quote(c) for c in cmds)
        out = self._run(f"printf '%s\\n' {script} | redis-cli --raw")
        lines = out.decode("utf-8", "replace").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        width = len(FW_NAME_FIELDS)
        if len(lines) != width * len(macs) + 1:
            raise RemoteError("names", f"redis-cli returned {len(lines)} lines")
        found = {mac: lines[i * width : (i + 1) * width] for i, mac in enumerate(macs)}
        return lines[-1], found

    def own_addresses(self) -> set[str]:
        """Every address on the Firewalla's interfaces (``ip -o addr show``, read-only)."""
        found: set[str] = set()
        for line in self._run("ip -o addr show").decode("utf-8", "replace").splitlines():
            parts = line.split()
            for i, word in enumerate(parts[:-1]):
                if word in {"inet", "inet6"}:
                    try:
                        found.add(str(ipaddress.ip_address(parts[i + 1].split("/", 1)[0])))
                    except ValueError:
                        continue
        return found

    def firewalla_ip_macs(self, ips: list[str]) -> dict[str, str]:
        """``{ip: mac}`` from Firewalla's Redis ``host:ip4:<ip>`` / ``host:ip6:<ip>`` (``HGET
        … mac``, read-only). IPs are re-parsed before they go into the command; addresses
        Firewalla has no device for are left out; MACs come back lower-case."""
        found: dict[str, str] = {}
        canon = [str(ipaddress.ip_address(ip)) for ip in ips]
        for i in range(0, len(canon), IP_BATCH):
            batch = canon[i : i + IP_BATCH]
            cmds = [f"HGET host:ip{ipaddress.ip_address(ip).version}:{ip} mac" for ip in batch]
            script = " ".join(shlex.quote(c) for c in cmds)
            out = self._run(f"printf '%s\\n' {script} | redis-cli --raw")
            lines = out.decode("utf-8", "replace").split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            if len(lines) != len(batch):
                raise RemoteError("names", f"redis-cli returned {len(lines)} lines")
            for ip, value in zip(batch, lines, strict=True):
                mac = value.strip().lower()
                if FW_MAC_RE.fullmatch(mac.upper()):
                    found[ip] = mac
        return found

    def delete_rotated(self, name: str, expected_size: int | None = None) -> bool:
        """Delete a blocktop-rotated file. Refuses anything else.

        With ``expected_size`` the file is removed only if it is still exactly that
        size (checked in the same remote command), so bytes Unbound appended after
        the last read are never deleted unseen. Returns whether it was deleted.
        """
        if not self.is_rotated(name):
            raise RemoteError("refused", "only rotated block logs may be deleted")
        path = self._path(name)
        if expected_size is None:
            self._run(f"rm -f -- {path}")
            return True
        out = self._run(
            f'[ "$(stat -c %s -- {path})" = {int(expected_size)} ] && rm -f -- {path}'
            " && echo deleted || echo kept"
        )
        return out.strip() == b"deleted"


def parse_stats(text: str) -> dict[str, int]:
    """Parse ``key=value`` lines from ``unbound-control stats``; non-integers are skipped."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and value.isdigit():
            values[key] = int(value)
    return values


def parse_uptime(text: str) -> float | None:
    """``time.up`` from ``unbound-control stats`` output (e.g. ``1234.567890``), or ``None``."""
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key == "time.up":
            try:
                up = float(value)
            except ValueError:
                return None
            return up if math.isfinite(up) and up >= 0 else None
    return None


def local_prefix() -> list[str]:
    """Prefix that runs remote command strings on this host (tests / E2E)."""
    return ["bash", "-c"]


def mirror_file_name(inode: int, first_seen: int) -> str:
    """Stable local mirror file name for a remote inode."""
    return f"blocks-{first_seen:010d}-{inode}.log"


def is_safe_mirror(path: Path, log_dir: Path) -> bool:
    """Guard: only touch files directly inside ``log_dir`` named by us."""
    return path.parent == log_dir and path.name.startswith("blocks-") and path.suffix == ".log"
