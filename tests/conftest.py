"""Shared fixtures: a fake Firewalla directory driven through the real command strings."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from blocktop import config, store
from blocktop.attribute import NoopAttributor
from blocktop.pull import Puller
from blocktop.remote import Remote, local_prefix

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE = FIXTURES / "unbound-1.26.1-local-actions.log"
T0 = 1797353713  # first block line in the real sample (2026-12-15 16:55:13Z)


def block_line(
    ts: int,
    qname: str,
    qtype: str = "A",
    *,
    zone: str | None = None,
    port: int = 1000,
    action: str = "always_null",
    client: str = "127.0.0.1",
) -> str:
    """Build a log line in the verified Firewalla/Unbound 1.26.1 format."""
    zone = zone or qname
    return f"[{ts}] unbound[2144510:0] info: {zone}. {action} {client}@{port} {qname}. {qtype} IN\n"


def acl_line(
    ts: int,
    domain: str,
    mac: str = "02:00:00:00:00:01",
    *,
    ip4: str = "192.0.2.10",
    ip6: str = "",
    verdict: str = "Allowed",
) -> str:
    """A Firewalla dnsmasq ACL log line in the format verified on a Gold Plus (2026-12-16)."""
    return (
        f"Dec 16 14:10:44 localhost dnsmasq[2897729]: [ACL][{verdict}]ts={ts} mac={mac} "
        f"sh={ip4} sh6={ip6} dn={domain} pid=0\n"
    )


@dataclass
class Clock:
    """Mutable fake clock."""

    now: float = T0 + 60

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    """Test environment bundle."""

    cfg: config.Config
    fw_dir: Path
    unbound_dir: Path
    clock: Clock

    @property
    def active(self) -> Path:
        return self.fw_dir / self.cfg.fw_log_name

    def append(self, text: str) -> None:
        with self.active.open("a", encoding="utf-8") as fh:
            fh.write(text)

    @property
    def acl(self) -> Path:
        return Path(self.cfg.acl_log)

    def acl_append(self, text: str) -> None:
        with self.acl.open("a", encoding="utf-8") as fh:
            fh.write(text)

    def acl_rotate(self) -> None:
        """Like Firewalla's logrotate: current → .1 (old .1 → .2), then a fresh current file."""
        old = self.acl.with_name(self.acl.name + ".1")
        if old.exists():
            old.rename(self.acl.with_name(self.acl.name + ".2"))
        self.acl.rename(old)
        self.acl.touch()

    def acl_copytruncate(self) -> None:
        """Like Firewalla's real logrotate (``copytruncate``): current is copied to a new ``.1``
        (old ``.1`` → ``.2``), then emptied in place; the current file keeps its inode."""
        old = self.acl.with_name(self.acl.name + ".1")
        if old.exists():
            old.rename(self.acl.with_name(self.acl.name + ".2"))
        old.write_bytes(self.acl.read_bytes())
        with self.acl.open("r+b") as fh:
            fh.truncate(0)

    def conn(self):  # type: ignore[no-untyped-def]
        return store.connect_rw(self.cfg.db_path)

    def puller(self, conn, remote: Remote | None = None) -> Puller:  # type: ignore[no-untyped-def]
        return Puller(
            self.cfg,
            conn,
            remote or Remote(self.cfg, local_prefix()),
            NoopAttributor(),
            clock=self.clock,
        )

    def set_stats(self, queries: int, cachehits: int) -> None:
        """What the fake ``unbound-control stats_noreset`` prints next."""
        (self.unbound_dir / "stats").write_text(
            f"thread0.num.queries={queries}\ntotal.num.queries={queries}\n"
            f"total.num.cachehits={cachehits}\ntotal.requestlist.avg=0.5\n"
        )

    def reopen_fails(self) -> None:
        ctl = self.unbound_dir / "unbound-control"
        ctl.write_text("#!/bin/bash\necho 'error: connection refused' >&2\nexit 1\n")


def _write_fake_unbound(unbound_dir: Path, fw_dir: Path, name: str) -> None:
    """unbound-control stand-in: log_reopen creates a fresh active log, like Unbound."""
    unbound_dir.mkdir()
    (unbound_dir / "unbound.conf").write_text("# fake\n")
    ctl = unbound_dir / "unbound-control"
    ctl.write_text(
        "#!/bin/bash\n"
        'case "$3" in\n'
        f'  log_reopen) touch "{fw_dir}/{name}"; echo ok ;;\n'
        f'  stats_noreset) cat "{unbound_dir}/stats" 2>/dev/null'
        ' || { echo "error: stats unavailable" >&2; exit 1; } ;;\n'
        '  *) echo "bad args: $*" >&2; exit 2 ;;\n'
        "esac\n"
    )
    ctl.chmod(ctl.stat().st_mode | stat.S_IXUSR)


FAKE_REDIS = r"""#!/usr/bin/env python3
# redis-cli stand-in: answers HMGET/GET read from stdin out of $FAKE_REDIS_DB (JSON).
import json, os, sys
db = json.load(open(os.environ["FAKE_REDIS_DB"]))
for line in sys.stdin.read().splitlines():
    cmd, key, *fields = line.split()
    if cmd == "HMGET":
        for f in fields:
            print(db.get("hashes", {}).get(key, {}).get(f, ""))
    elif cmd == "HGET":
        print(db.get("hashes", {}).get(key, {}).get(fields[0], ""))
    elif cmd == "GET":
        print(db.get("keys", {}).get(key, ""))
"""


@pytest.fixture
def fake_redis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """Put a fake ``redis-cli`` on PATH; ``fake_redis({MAC: {field: value}}, suffix, ips)``
    (``ips``: ``{address: MAC}`` for ``host:ip4:`` / ``host:ip6:``)."""
    import json  # noqa: PLC0415

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    cli = bin_dir / "redis-cli"
    cli.write_text(FAKE_REDIS)
    cli.chmod(0o755)
    db = tmp_path / "redis.json"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_REDIS_DB", str(db))

    def set_db(
        hosts: dict[str, dict[str, str]], suffix: str = "", ips: dict[str, str] | None = None
    ) -> Path:
        keys = {"local:domain:suffix": suffix} if suffix else {}
        hashes = {f"host:mac:{mac.upper()}": fields for mac, fields in hosts.items()}
        for ip, mac in (ips or {}).items():
            version = 6 if ":" in ip else 4
            hashes[f"host:ip{version}:{ip}"] = {"mac": mac.upper()}
        db.write_text(json.dumps({"hashes": hashes, "keys": keys}))
        return db

    set_db({})
    return set_db


@pytest.fixture
def fake_ip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str]], None]:
    """Put a fake ``ip`` on PATH; ``fake_ip(["192.0.2.1/24", …])`` sets ``ip -o addr show``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    tool = bin_dir / "ip"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    def set_addrs(addrs: list[str]) -> None:
        lines = [
            f"{i}: if{i}    {'inet6' if ':' in a else 'inet'} {a} scope global if{i}\\"
            "       valid_lft forever preferred_lft forever"
            for i, a in enumerate(addrs, 2)
        ]
        body = "".join(f"echo '{line}'\n" for line in lines)
        tool.write_text(f"#!/bin/sh\n{body}")
        tool.chmod(0o755)

    set_addrs([])
    return set_addrs


@pytest.fixture
def make_env(tmp_path: Path) -> Callable[..., Env]:
    """Factory: ``make_env(DAYS_KEEP_DATA="20", ...)``."""

    def factory(**overrides: str) -> Env:
        fw_dir = tmp_path / "fw" / "blocktop"
        fw_dir.mkdir(parents=True)
        unbound_dir = tmp_path / "fw" / "unbound"
        key = tmp_path / "key"
        key.write_text("k")
        os.chmod(key, 0o600)
        known = tmp_path / "known_hosts"
        known.write_text("h")
        env = {
            "TZ": "America/New_York",
            "FW_HOST": "192.168.1.1",
            "FW_SSH_KEY": str(key),
            "FW_KNOWN_HOSTS": str(known),
            "FW_LOG_DIR": str(fw_dir),
            "FW_UNBOUND_DIR": str(unbound_dir),
            "LOG_DIR": str(tmp_path / "data" / "logs"),
            "DB_PATH": str(tmp_path / "data" / "db" / "blocktop.db"),
            "RUN_DIR": str(tmp_path / "run"),
            "LIST_DIR": str(tmp_path / "fw" / "unbound_local"),
            "ACL_LOG": str(tmp_path / "fw" / "alog" / "dnsmasq-acl.log"),
            "MIN_FREE_MB": "0",
            "PULL_BACKOFF_BASE": "0",
        }
        env.update(overrides)
        cfg = config.load(env)
        Path(cfg.list_dir).mkdir(parents=True, exist_ok=True)
        _write_fake_unbound(unbound_dir, fw_dir, cfg.fw_log_name)
        (fw_dir / cfg.fw_log_name).touch()
        Path(cfg.acl_log).parent.mkdir(parents=True, exist_ok=True)
        Path(cfg.acl_log).touch()
        return Env(cfg=cfg, fw_dir=fw_dir, unbound_dir=unbound_dir, clock=Clock())

    return factory
