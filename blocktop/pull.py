"""Incremental pull, mirror, ingest and remote log lifecycle.

Per remote inode we track ``offset`` (bytes ingested) and a head hash that
detects inode reuse. Each chunk: read bytes over SSH → keep complete lines →
append to the local mirror (fsync) → parse → commit counts + offset + committed
mirror length in one SQLite transaction. Each append starts at the committed
length, so a crash between the append and the commit is replayed exactly once.

Remote lifecycle (the only remote writes): rename active → ``log_reopen`` →
drain the rotated file → compare remote vs mirror sha256 → delete remote copy.
If ``log_reopen`` fails the rename is undone, so Unbound never keeps writing
to an orphaned name.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from dataclasses import fields as dataclass_fields
from pathlib import Path

from blocktop import acl, clients, store
from blocktop.allow import parse_allow_file
from blocktop.attribute import Attributor
from blocktop.config import Config
from blocktop.lists import index_lists
from blocktop.parse import Deduper, Event, parse_chunk
from blocktop.remote import Remote, RemoteError, RemoteFile, mirror_file_name
from blocktop.store import FileState

log = logging.getLogger(__name__)

HEAD_BYTES = 256
# Local copy of the blocklist file being indexed, beside the database (see _index_lists).
LIST_TMP_NAME = ".list.tmp"
# Remote failures that mean the Firewalla is unreachable: these fail the pull (retries,
# breaker) even when they surface in the optional stats sample.
CONNECTIVITY_KINDS = frozenset({"hostkey", "auth", "network", "timeout", "exec"})
MAX_ERROR_SAMPLES_LOGGED = 5
NAMES_BATCH = 200  # MACs per redis-cli call (keeps the remote command line short)
# Block lines further ahead of the local clock than this are a wrong clock, not data.
MAX_CLOCK_SKEW_SECONDS = 86400
# ``rotation_status`` while the active log is gone and Unbound could not be told to reopen it.
LOG_MISSING = "disabled: the block log is missing and log_reopen failed"


class PullBusyError(Exception):
    """Another pull holds the lock."""


class DiskLowError(Exception):
    """Local free space below ``MIN_FREE_MB``."""


@dataclass(slots=True)
class PullStats:
    """Counters for one pull."""

    bytes: int = 0
    lines: int = 0
    blocks: int = 0
    duplicates: int = 0
    parse_errors: int = 0
    rotated: int = 0
    too_old: int = 0  # older than DAYS_KEEP_DATA: skipped
    future: int = 0  # over MAX_CLOCK_SKEW_SECONDS ahead of the local clock: skipped
    warnings: list[str] = field(default_factory=list)


@contextmanager
def pull_lock(path: Path) -> Iterator[None]:
    """Non-blocking exclusive advisory lock; raises :class:`PullBusyError`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                raise PullBusyError("pull already running") from exc
            raise
        yield
    finally:
        os.close(fd)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _first_difference(a: Path, b: Path) -> tuple[int, int]:
    """``(offset of the first differing byte, number of differing 1 MiB blocks)``."""
    first, blocks, pos = -1, 0, 0
    with a.open("rb") as fa, b.open("rb") as fb:
        while True:
            ca, cb = fa.read(1 << 20), fb.read(1 << 20)
            if not ca and not cb:
                break
            if ca != cb:
                blocks += 1
                if first < 0:
                    first = pos + next(
                        (i for i, (x, y) in enumerate(zip(ca, cb, strict=False)) if x != y),
                        min(len(ca), len(cb)),
                    )
            pos += max(len(ca), len(cb))
    return max(first, 0), blocks


def _encode_head(length: int, digest: str) -> str:
    return f"{length}:{digest}"


def _decode_head(value: str) -> tuple[int, str]:
    length, _, digest = value.partition(":")
    return (int(length) if length.isdigit() else 0), digest


def _fsync_dir(path: Path) -> None:
    """Make a create/rename inside ``path`` durable (best effort where unsupported)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def reconcile_mirrors(conn: sqlite3.Connection, log_dir: Path | None = None) -> list[str]:
    """Check every mirror against its committed length at start.

    Bytes beyond it are left alone. After a crash between the append and the commit, the next
    pull reads them again and overwrites them (:meth:`Puller._append_mirror`). After an older
    copy of the database was restored they may be the only copy left of blocks already deleted
    on the Firewalla, which ``blocktop reimport`` adds; cutting them off here lost them.

    Returns warnings for mirrors that are shorter than committed (deleted, damaged by
    hand, or lost in a power cut); a rotated file whose mirror is short is re-fetched from
    the Firewalla before it is deleted there. With ``log_dir``, leftover ``*.heal``
    files of an interrupted repair are removed.
    """
    warnings: list[str] = []
    if log_dir is not None:
        for leftover in log_dir.glob("blocks-*.log.heal"):
            leftover.unlink(missing_ok=True)
            log.info("removed %s left by an interrupted mirror repair", leftover.name)
    for fs in store.file_states(conn):
        path = Path(fs.mirror_path)
        if not path.exists():
            if fs.mirror_size:
                warnings.append(f"mirror missing: {path.name}")
            continue
        actual = path.stat().st_size
        if actual > fs.mirror_size:
            log.info(
                "%s holds %d bytes the database does not have: an interrupted pull (read again "
                "now) or a restored database (run `blocktop reimport`)",
                path.name,
                actual - fs.mirror_size,
            )
        elif actual < fs.mirror_size:
            warnings.append(f"mirror shorter than committed: {path.name}")
    return warnings


def remove_stale_temp(cfg: Config) -> None:
    """At start: drop the list copy a kill mid-index left in the database volume (up to
    ``LIST_MAX_MB``; nothing else would ever remove it)."""
    leftover = cfg.db_path.parent / LIST_TMP_NAME
    if leftover.exists():
        leftover.unlink(missing_ok=True)
        log.info("removed %s left by an interrupted list index", leftover.name)


class Puller:
    """Runs pulls. One instance per daemon; keeps the deduper warm across pulls."""

    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        remote: Remote,
        attributor: Attributor,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.remote = remote
        self.attributor = attributor
        self.clock = clock
        self.deduper = Deduper(cfg.dedup_seconds)
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        cfg.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # --------------------------------------------------------------- guards

    def _now(self) -> int:
        return int(self.clock())

    def check_disk(self) -> None:
        """Raise :class:`DiskLowError` if the mirror or the database volume is nearly full."""
        for label, path in (("mirror", self.cfg.log_dir), ("database", self.cfg.db_path.parent)):
            free_mb = shutil.disk_usage(path).free // (1024 * 1024)
            if free_mb < self.cfg.min_free_mb:
                raise DiskLowError(
                    f"{label} volume: {free_mb} MB free < MIN_FREE_MB={self.cfg.min_free_mb}"
                )

    def _check_deadline(self, deadline: float) -> None:
        if self.clock() > deadline:
            raise RemoteError("timeout", f"pull exceeded {self.cfg.pull_timeout_seconds}s")

    def check_clock(self) -> None:
        """Raise ``RemoteError("clock")`` if this host's clock and the Firewalla's are more
        than ``MAX_CLOCK_SKEW_SECONDS`` apart.

        Retention and the too-old/future checks compare this host's clock with times the
        Firewalla wrote. With a wrong clock (a host that booted before NTP set it, a dead
        CMOS battery) a pull skipped every line as too old or in the future, for good, and
        the daily prune deleted the whole history. Which of the two is wrong does not
        matter: nothing is read or deleted until they agree.
        """
        skew = self._now() - self.remote.now()
        if abs(skew) > MAX_CLOCK_SKEW_SECONDS:
            raise RemoteError(
                "clock",
                f"this host's clock is {abs(skew) // 3600} h "
                f"{'ahead of' if skew > 0 else 'behind'} the Firewalla's: nothing is read or "
                "pruned until they agree (check NTP on both)",
            )

    # ----------------------------------------------------------------- pull

    def pull(self, deadline: float | None = None) -> PullStats:
        """One full pull cycle under the pull lock: drain, finalise rotated, rotate if due."""
        with pull_lock(self.cfg.lock_path):
            return self._pull(deadline)

    def _pull(self, deadline: float | None) -> PullStats:
        stats = PullStats()
        now = self._now()
        deadline = deadline or (self.clock() + self.cfg.pull_timeout_seconds)
        self.check_disk()
        self.check_clock()
        # "First run" = nothing was ever tracked, so a first pull that failed half-way
        # (after a rotation, say) never makes the next one skip a new log's bytes.
        first_run = store.meta_get(self.conn, "initialized") is None and not store.file_states(
            self.conn, include_closed=True
        )

        if self.cfg.qstats_enabled:
            # Before `find`: every block Unbound logged up to the sample is drained below.
            self._sample_qstats()
        if self.cfg.allow_list_enabled:
            self._read_allow_list()
        remote_files = self.remote.list_files()
        rotated_done = True
        if self.cfg.remote_delete:
            remote_files = self._recover_rotation(remote_files, stats)
            remote_files, rotated_done = self._reopen_missing_log(remote_files, stats)
        if self.cfg.clients_enabled:
            # After `find`: the ACL lines for every block up to those sizes are local below.
            self._poll_acl()
        self._sync(remote_files, stats, now, deadline, first_run, rotated_done=rotated_done)
        if store.meta_get(self.conn, "initialized") is None:
            store.meta_set(self.conn, initialized=now, last_rotate=now)

        if self.cfg.remote_delete:
            self._maybe_rotate(remote_files, stats, deadline)
        elif not self._has_active(remote_files):
            stats.warnings.append(f"{self.cfg.fw_log_name} not found on Firewalla")

        if self.cfg.lists_enabled:
            self._index_lists()

        if stats.too_old:
            stats.warnings.append(
                f"{stats.too_old} block lines older than DAYS_KEEP_DATA skipped"
                " (old log, or the Firewalla clock is behind)"
            )
        if stats.future:
            stats.warnings.append(
                f"{stats.future} block lines over {MAX_CLOCK_SKEW_SECONDS // 3600} h in the"
                " future skipped (check the Firewalla's and this host's clocks)"
            )
        # Every block logged before this pull started is now ingested (ACL rows older than
        # this minus ACL_KEEP_SECONDS can no longer be needed).
        store.meta_set(self.conn, ingested_through=now)
        return stats

    def pull_acl(self) -> acl.AclStats | None:
        """ACL-only poll between Unbound pulls, under the pull lock (``CLIENT_PULL_MINUTES``)."""
        with pull_lock(self.cfg.lock_path):
            self.check_clock()  # rows are kept or dropped by age
            return self._poll_acl()

    def _poll_acl(self) -> acl.AclStats | None:
        """Read new dnsmasq ACL lines; never fails the pull unless the Firewalla is unreachable."""
        now = self._now()
        try:
            result = acl.poll(self.conn, self.remote, self.cfg, now)
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            status = f"error: {str(exc)[:200]}"
            if store.meta_get(self.conn, "acl_status") != status:
                log.warning("client log unavailable: %s", exc)
            store.meta_set(self.conn, acl_status=status, acl_last_try=now)
            return None
        store.meta_set(
            self.conn,
            acl_status="ok",
            acl_last=now,
            acl_last_try=now,
            acl_last_rows=result.rows,
            acl_last_errors=result.errors,
        )
        log.debug(
            "client log: %d bytes, %d rows, %d errors", result.bytes, result.rows, result.errors
        )
        if self.cfg.client_names_firewalla:
            self._refresh_names()
        return result

    def _refresh_names(self) -> None:
        """Re-read every known device's names from Firewalla's Redis (renames in the app show
        up within one ACL poll). Never fails the pull unless the Firewalla is unreachable."""
        now = self._now()
        macs = store.client_macs(self.conn)
        found: dict[str, store.ClientNames] = {}
        try:
            for i in range(0, len(macs), NAMES_BATCH):
                batch = macs[i : i + NAMES_BATCH]
                suffix, fields = self.remote.firewalla_names([m.upper() for m in batch])
                for mac in batch:
                    found[mac] = clients.from_firewalla(fields[mac.upper()], suffix)
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            status = f"error: {str(exc)[:200]}"
            if store.meta_get(self.conn, "names_status") != status:
                log.warning("Firewalla device names unavailable: %s", exc)
            store.meta_set(self.conn, names_status=status)
            return
        changed = store.set_client_names(self.conn, found)
        if changed:
            log.info("Firewalla device names: %d changed", changed)
        store.meta_set(self.conn, names_status="ok", names_checked=now)

    def _client_resolver(self) -> Callable[[Event], str] | None:
        """A function giving the device behind each block (the ACL log join), or ``None``.

        Applied before deduplication, so blocks of two devices are never merged into one.
        """
        if not self.cfg.clients_enabled:
            return None
        since = int(store.meta_get(self.conn, "acl_since", "0") or 0)
        if not since:
            return None
        cache: dict[tuple[str, int], str] = {}

        def client_of(ev: Event) -> str:
            if ev.client not in store.LOOPBACK_CLIENTS or ev.ts < since:
                return ev.client  # a direct Unbound client, or older than client tracking
            key = (ev.domain, ev.ts)
            if key not in cache:
                cache[key] = store.resolve_client(self.conn, ev.domain, ev.ts)
            return cache[key]

        return client_of

    def _sample_qstats(self) -> None:
        """Store an ``unbound-control stats_noreset`` sample; never fails the pull itself."""
        ts = self._now()
        try:
            queries, cachehits, up = self.remote.stats()
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            status = f"error: {str(exc)[:200]}"
            if store.meta_get(self.conn, "qstats_status") != status:
                log.warning("query stats unavailable: %s", exc)
            store.meta_set(self.conn, qstats_status=status)
            return
        with store.transaction(self.conn):
            store.qstats_add(self.conn, self.cfg.source, ts, queries, cachehits, up=up)
            store.meta_set(self.conn, qstats_status="ok")

    def _index_lists(self) -> None:
        """Re-index changed blocklist files; never fails the pull itself."""
        now = self._now()
        try:
            result = index_lists(
                self.conn,
                self.remote,
                block_actions=self.cfg.block_actions,
                tmp_path=self.cfg.db_path.parent / LIST_TMP_NAME,
                max_bytes=self.cfg.list_max_mb * 1024 * 1024,
                now=now,
            )
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            store.meta_set(self.conn, lists_status=f"error: {str(exc)[:200]}")
            return
        except OSError as exc:  # local copy failed (disk full …): the blocks are already in
            log.warning("blocklist index failed: %s", exc)
            store.meta_set(self.conn, lists_status=f"error: {type(exc).__name__}: {exc}"[:200])
            return
        status = "ok" if not result.skipped else "skipped: " + ", ".join(result.skipped)[:300]
        store.meta_set(self.conn, lists_status=status, lists_checked=now)
        for name in result.removed:
            log.info("list file %s is gone from the Firewalla: kept as removed", name)

    def _read_allow_list(self) -> None:
        """Store the names in ``ALLOW_FILE`` for Health; never fails the pull itself."""
        try:
            names = parse_allow_file(self.remote.read_allow_file())
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            store.meta_set(self.conn, allow_status=f"error: {str(exc)[:200]}")
            return
        store.meta_set(
            self.conn,
            allow_list=json.dumps(names),
            allow_status="ok",
            allow_checked=self._now(),
        )

    def _sync(
        self,
        remote_files: list[RemoteFile],
        stats: PullStats,
        now: int,
        deadline: float,
        first_run: bool,
        *,
        rotated_done: bool = True,
    ) -> None:
        """Ingest every listed file. ``rotated_done`` False: Unbound may still be writing to the
        newest rotated file, so none is read to a partial last line or deleted."""
        every = store.file_states(self.conn, include_closed=True)
        states = {fs.inode: fs for fs in every if not fs.closed}
        closed = {fs.inode: fs for fs in every if fs.closed}
        # Rotated (oldest first) before active, so events ingest in time order.
        ordered = sorted(remote_files, key=lambda f: (f.name == self.cfg.fw_log_name, f.name))
        present = set()
        for rf in ordered:
            present.add(rf.inode)
            fs = self._returned(rf, closed.get(rf.inode), stats) or self._state_for(
                rf, states.get(rf.inode), now, first_run, stats
            )
            final = self.remote.is_rotated(rf.name) and rotated_done
            self._drain(fs, rf.size, final, stats, deadline)
            if final and self.cfg.remote_delete:
                self._finalise_rotated(fs, rf, stats)
        for inode, fs in states.items():
            if inode not in present:
                if fs.offset < fs.size:
                    stats.warnings.append(
                        f"{fs.name} vanished remotely with {fs.size - fs.offset} bytes unread"
                    )
                fs.closed = True
                with store.transaction(self.conn):
                    store.file_upsert(self.conn, fs)

    def _new_state(self, rf: RemoteFile, start: int, now: int) -> FileState:
        mirror = self.cfg.log_dir / mirror_file_name(rf.inode, now)
        return FileState(
            inode=rf.inode,
            name=rf.name,
            size=rf.size,
            offset=start,
            head_sha=_encode_head(0, ""),
            mirror_path=str(mirror),
            mirror_start=start,
            mirror_size=0,
            first_seen=now,
            last_seen=now,
        )

    def _returned(self, rf: RemoteFile, fs: FileState | None, stats: PullStats) -> FileState | None:
        """The position of a file that was missing from an earlier listing and is back.

        A listing can miss a file for a moment (renamed while ``find`` read the directory, the
        log directory not mounted yet), which closed it. Read as a new file, every block in it
        was counted a second time. ``None`` if ``fs`` is not this file: an inode is reused after
        a delete, so the start of the content has to match too.
        """
        if fs is None or rf.size < fs.offset:
            return None
        head_len, head_digest = _decode_head(fs.head_sha)
        if not head_len or self.remote.head_sha(rf.name, head_len) != head_digest:
            return None
        stats.warnings.append(f"{rf.name} was missing and is back; continuing where it was left")
        fs.closed = False
        fs.name = rf.name
        return fs

    def _state_for(
        self,
        rf: RemoteFile,
        fs: FileState | None,
        now: int,
        first_run: bool,
        stats: PullStats,
    ) -> FileState:
        if fs is None:
            start = 0 if (self.cfg.backfill_on_first_run or not first_run) else rf.size
            if start:
                log.info("BACKFILL_ON_FIRST_RUN=false: skipping %d existing bytes", start)
            return self._new_state(rf, start, now)
        head_len, head_digest = _decode_head(fs.head_sha)
        replaced = False
        if rf.size < fs.offset:
            stats.warnings.append(f"{rf.name} truncated ({rf.size} < {fs.offset}); restarting")
            replaced = True
        elif head_len and self.remote.head_sha(rf.name, head_len) != head_digest:
            stats.warnings.append(f"{rf.name} inode reused with new content; restarting")
            replaced = True
        if replaced:
            # Keep the old mirror on disk (retention prunes it); new mirror for new content.
            return self._new_state(rf, 0, now)
        fs.name = rf.name
        return fs

    # ---------------------------------------------------------------- drain

    def _drain(
        self, fs: FileState, size: int, final: bool, stats: PullStats, deadline: float
    ) -> None:
        """Ingest ``[fs.offset, size)``; ``final`` consumes a trailing partial line too."""
        cutoff = self._now() - self.cfg.days_keep_data * 86400
        tmp = self.cfg.run_dir / "chunk.tmp"
        while fs.offset < size:
            self._check_deadline(deadline)
            self.check_disk()
            length = min(self.cfg.chunk_bytes, size - fs.offset)
            with tmp.open("wb") as fh:
                self.remote.read(fs.name, fs.offset, length, fh)
            data = tmp.read_bytes()
            if not data:
                break
            end_of_file = fs.offset + len(data) >= size
            if final and end_of_file:
                complete = data
            else:
                cut = data.rfind(b"\n")
                if cut < 0:
                    if len(data) < self.cfg.chunk_bytes:
                        break  # partial line: wait for the rest
                    complete = data  # pathological line longer than a chunk: count as garbage
                else:
                    complete = data[: cut + 1]
            self._commit(fs, complete, size, cutoff, stats)
            if end_of_file:
                break  # any leftover is a partial line Unbound is still writing
        tmp.unlink(missing_ok=True)
        if fs.offset >= size or fs.size != size:
            fs.size = size
            with store.transaction(self.conn):
                store.file_upsert(self.conn, fs)

    def _append_mirror(self, fs: FileState, data: bytes) -> None:
        path = Path(fs.mirror_path)
        created = not path.exists()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            os.ftruncate(fd, fs.mirror_size)  # drop any uncommitted tail
            os.lseek(fd, fs.mirror_size, os.SEEK_SET)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            # Without this a power cut can drop the new file's directory entry after the
            # database committed its bytes: the mirror would be missing for good.
            _fsync_dir(path.parent)

    def _commit(
        self, fs: FileState, complete: bytes, size: int, cutoff: int, stats: PullStats
    ) -> None:
        self._append_mirror(fs, complete)
        # Work on a copy of the position: if anything below fails, ``fs`` still says what
        # is committed, and the deduper forgets this chunk, so a retry counts it again.
        new = replace(fs)
        self.deduper.begin()
        try:
            result = parse_chunk(
                complete,
                self.cfg.block_actions,
                self.deduper,
                cutoff,
                MAX_ERROR_SAMPLES_LOGGED,
                max_ts=self._now() + MAX_CLOCK_SKEW_SECONDS,
                client_of=self._client_resolver(),
            )
            new.offset += len(complete)
            new.mirror_size += len(complete)
            new.size = size
            new.last_seen = self._now()
            head_len, _ = _decode_head(new.head_sha)
            if head_len < HEAD_BYTES and new.offset > head_len:
                new_len = min(HEAD_BYTES, new.offset)
                if new.mirror_start == 0:
                    with Path(new.mirror_path).open("rb") as fh:
                        digest = hashlib.sha256(fh.read(new_len)).hexdigest()
                else:
                    digest = self.remote.head_sha(new.name, new_len)
                new.head_sha = _encode_head(new_len, digest)
            store.commit_chunk(
                self.conn,
                new,
                events=result.events,
                attributor=self.attributor,
                source=self.cfg.source,
                now=self._now(),
                raw=result.raw_buckets,
            )
        except BaseException:
            self.deduper.rollback()
            raise
        self.deduper.commit()
        for f in dataclass_fields(FileState):
            setattr(fs, f.name, getattr(new, f.name))
        if result.errors:
            for sample in result.error_samples or []:
                log.warning("unparsed line: %r", sample)
        stats.too_old += result.too_old
        stats.future += result.future
        stats.bytes += len(complete)
        stats.lines += result.lines
        stats.blocks += result.blocks
        stats.duplicates += result.duplicates
        stats.parse_errors += result.errors

    # -------------------------------------------------------------- lifecycle

    def _finalise_rotated(self, fs: FileState, rf: RemoteFile, stats: PullStats) -> None:
        """Verify a fully drained rotated file against the mirror, then delete it.

        Only the bytes read so far (``[mirror_start, rf.size)``) are hashed, and the
        delete is conditional on the file still being ``rf.size`` bytes: if Unbound
        appended after the listing, the file is kept and the new bytes are read next pull.
        """
        if fs.offset < rf.size:
            stats.warnings.append(f"{rf.name} not fully drained; kept on Firewalla")
            return
        mirror = Path(fs.mirror_path)
        expected = rf.size - fs.mirror_start
        local_size = mirror.stat().st_size if mirror.exists() else -1
        remote_sha = self.remote.range_sha(rf.name, fs.mirror_start, rf.size)
        local_sha = _sha256_file(mirror) if mirror.exists() else ""
        if remote_sha != local_sha and local_size <= expected:
            # Same size but different bytes, or missing/short (lost in a power cut, deleted
            # by hand): every byte is committed already, so the Firewalla copy (the
            # original) can rebuild the mirror. A mirror longer than the file is kept as a
            # mismatch: then the Firewalla file is not what blocktop read.
            local_sha = self._heal_mirror(fs, rf, remote_sha, stats) or local_sha
        if remote_sha != local_sha:
            stats.warnings.append(
                f"{rf.name} checksum mismatch (mirror {local_size} bytes, expected {expected}; "
                f"mirror_start {fs.mirror_start}, offset {fs.offset}); kept on Firewalla"
            )
            store.meta_set(self.conn, rotation_status=f"verify failed: {rf.name}")
            return
        if not self.remote.delete_rotated(rf.name, rf.size):
            stats.warnings.append(
                f"{rf.name} changed after it was read (still being written?); "
                "kept on Firewalla, re-read next pull"
            )
            return
        fs.closed = True
        with store.transaction(self.conn):
            store.file_upsert(self.conn, fs)
        if str(store.meta_get(self.conn, "rotation_status")).startswith("verify failed"):
            store.meta_set(self.conn, rotation_status="ok")  # the alert's cause is gone
        log.info("verified and deleted %s (%d bytes)", rf.name, rf.size)

    def _heal_mirror(self, fs: FileState, rf: RemoteFile, remote_sha: str, stats: PullStats) -> str:
        """Replace a same-size mirror whose bytes differ from the Firewalla's copy.

        The Firewalla's file is the original and is about to be deleted only if the mirror
        equals it, so re-fetching ``[mirror_start, rf.size)`` loses nothing. The first
        differing offset is logged so the cause can be found. Returns the new mirror's
        sha256, or ``""`` if it could not be fetched or still does not match (the file is
        then kept on the Firewalla, as before).
        """
        mirror = Path(fs.mirror_path)
        tmp = mirror.with_name(mirror.name + ".heal")
        expected = rf.size - fs.mirror_start
        try:
            with tmp.open("wb") as fh:
                self.remote.read(rf.name, fs.mirror_start, expected, fh)
                fh.flush()
                os.fsync(fh.fileno())  # durable before the Firewalla copy is deleted
            if tmp.stat().st_size != expected or _sha256_file(tmp) != remote_sha:
                tmp.unlink(missing_ok=True)
                return ""
            if mirror.exists():
                first, chunks = _first_difference(mirror, tmp)
                how = f"first difference at byte {first}, {chunks} MiB-block(s) differ"
            else:
                how = "mirror was missing"
            os.replace(tmp, mirror)
            _fsync_dir(mirror.parent)
        except (OSError, RemoteError) as exc:
            tmp.unlink(missing_ok=True)
            log.warning("could not re-fetch %s to repair its mirror: %s", rf.name, exc)
            return ""
        log.warning(
            "%s: mirror differed from the Firewalla copy (%s); replaced it with the verified copy",
            rf.name,
            how,
        )
        stats.warnings.append(f"{rf.name} mirror repaired from the Firewalla copy")
        return remote_sha

    def _maybe_rotate(
        self, remote_files: list[RemoteFile], stats: PullStats, deadline: float
    ) -> None:
        active = next((f for f in remote_files if f.name == self.cfg.fw_log_name), None)
        if active is None:
            stats.warnings.append(f"{self.cfg.fw_log_name} not found on Firewalla")
            return
        now = self._now()
        # min: a rotation stamped while the clock was ahead must not put off the next one.
        last = min(now, int(store.meta_get(self.conn, "last_rotate", str(now)) or now))
        too_big = active.size > self.cfg.remote_max_mb * 1024 * 1024
        due = now - last >= self.cfg.remote_rotate_hours * 3600
        if not (due or too_big) or active.size == 0:
            return
        # Written before the rename: if blocktop dies between the rename and log_reopen,
        # the next pull finds this marker with the active log missing and undoes it.
        pending = self.remote.rotated_name(now)
        store.meta_set(self.conn, rotate_pending=pending)
        try:
            rotated = self.remote.rename_active(now)
        except RemoteError as exc:
            if exc.kind != "command":
                raise  # no answer: it may have happened, so the marker stays
            # mv refused (permissions, read-only disk): the log is where it was and its
            # blocks are stored, so this is a rotation problem, not a failed pull.
            store.meta_set(
                self.conn, rotate_pending=None, rotation_status="disabled: rename failed"
            )
            stats.warnings.append(f"rotation failed: {exc}")
            return
        try:
            self.remote.log_reopen()
        except RemoteError as exc:
            self.remote.restore_active(rotated)
            store.meta_set(
                self.conn,
                rotate_pending=None,
                rotation_status=f"disabled: log_reopen failed ({exc.kind})",
            )
            stats.warnings.append(f"rotation undone: {exc}")
            return
        store.meta_set(self.conn, last_rotate=now, rotation_status="ok", rotate_pending=None)
        stats.rotated += 1
        # Drain + verify + delete the just-rotated file (same inode, final size now fixed).
        after = {f.name: f for f in self.remote.list_files()}
        rf = after.get(rotated)
        if rf is None:
            stats.warnings.append(f"{rotated} missing right after rotation")
            return
        fs = next((s for s in store.file_states(self.conn) if s.inode == rf.inode), None)
        if fs is None:
            # The log was replaced between the listing and the rename (Unbound restarted).
            stats.warnings.append(f"{rotated} is not the file just drained; next pull reads it")
            return
        fs.name = rf.name
        self._drain(fs, rf.size, True, stats, deadline)
        self._finalise_rotated(fs, rf, stats)

    def _has_active(self, remote_files: list[RemoteFile]) -> bool:
        return any(f.name == self.cfg.fw_log_name for f in remote_files)

    def _reopen_missing_log(
        self, remote_files: list[RemoteFile], stats: PullStats
    ) -> tuple[list[RemoteFile], bool]:
        """Make Unbound open its log again when the active file is gone.

        Unbound keeps writing to the file it has open, so once that is renamed or deleted (by
        hand, a clean-up of ``/log``, ``blocktop-log-guard.sh`` between its rename and reopen)
        nothing it blocks can be read until it reopens the log: pulls stayed "ok" with no
        blocks until Unbound next restarted. A renamed file also looks finished, and was deleted
        with Unbound still writing to it.

        Returns the new listing and whether rotated files are finished. Nothing is done before
        a log was ever seen (logging not set up yet).
        """
        name = self.cfg.fw_log_name
        if self._has_active(remote_files):
            if store.meta_get(self.conn, "rotation_status") == LOG_MISSING:
                store.meta_set(self.conn, rotation_status="ok")
            return remote_files, True
        if not remote_files and not store.file_states(self.conn, include_closed=True):
            return remote_files, True
        try:
            self.remote.log_reopen()
        except RemoteError as exc:
            if exc.kind in CONNECTIVITY_KINDS:
                raise
            store.meta_set(self.conn, rotation_status=LOG_MISSING)
            stats.warnings.append(f"{name} is missing, blocks are not being logged: {exc}")
            return remote_files, False
        remote_files = self.remote.list_files()
        if self._has_active(remote_files):
            stats.warnings.append(
                f"{name} was missing (moved or deleted?); Unbound opened it again, blocks since "
                "the last pull may be lost"
            )
            if store.meta_get(self.conn, "rotation_status") == LOG_MISSING:
                store.meta_set(self.conn, rotation_status="ok")
        return remote_files, True

    def _recover_rotation(
        self, remote_files: list[RemoteFile], stats: PullStats
    ) -> list[RemoteFile]:
        """Finish or undo a rotation that was interrupted between rename and ``log_reopen``.

        Unbound keeps writing to the renamed file until it reopens its log, so that file
        must not be treated as final (drained to the end and deleted). Renaming it back is
        exact (Unbound's file handle never moved); if it is gone, ``log_reopen`` at least
        makes Unbound write to a file blocktop can see again. Returns the new listing.
        Raises :class:`RemoteError` if neither works, so the pull fails and nothing is deleted.
        """
        pending = store.meta_get(self.conn, "rotate_pending")
        if not pending:
            return remote_files
        names = {f.name for f in remote_files}
        if self.cfg.fw_log_name in names:
            # Rename never happened, or log_reopen did: nothing to undo.
            stamp = pending.rsplit(".", 1)[-1]
            store.meta_set(
                self.conn,
                rotate_pending=None,
                **({"last_rotate": int(stamp)} if stamp.isdigit() else {}),
            )
            return remote_files
        try:
            if pending in names:
                self.remote.restore_active(pending)
                how = f"renamed {pending} back"
            else:
                self.remote.log_reopen()
                how = f"{pending} is gone; ran log_reopen"
        except RemoteError as exc:
            store.meta_set(
                self.conn, rotation_status=f"disabled: interrupted rotation not undone ({exc.kind})"
            )
            raise
        store.meta_set(self.conn, rotate_pending=None, rotation_status="ok")
        stats.warnings.append(f"interrupted rotation recovered: {how}")
        log.warning("interrupted rotation recovered: %s", how)
        return self.remote.list_files()
