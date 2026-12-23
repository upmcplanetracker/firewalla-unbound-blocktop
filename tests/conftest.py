"""Shared fixtures: a fake Firewalla directory driven through the real command strings."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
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

    def set_stats(self, queries: int, cachehits: int, up: float | None = None) -> None:
        """What the fake ``unbound-control stats_noreset`` prints next (``up``: time.up)."""
        uptime = f"time.up={up:.6f}\n" if up is not None else ""
        (self.unbound_dir / "stats").write_text(
            f"thread0.num.queries={queries}\ntotal.num.queries={queries}\n"
            f"total.num.cachehits={cachehits}\ntotal.requestlist.avg=0.5\n{uptime}"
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
def make_env(tmp_path: Path) -> Iterator[Callable[..., Env]]:
    """Factory: ``make_env(DAYS_KEEP_DATA="20", ...)``. The Firewalla's clock agrees with the
    fake one; ``tests/test_boundaries.py`` covers the command itself."""
    patch = pytest.MonkeyPatch()  # its own: a test may undo the shared one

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
        clock = Clock()
        patch.setattr(Remote, "now", lambda _self: int(clock.now))
        return Env(cfg=cfg, fw_dir=fw_dir, unbound_dir=unbound_dir, clock=clock)

    yield factory
    patch.undo()


FAKE_SCRIPT = r"""#!/bin/bash
# update_dns.sh stand-in: answers the v3.2.0 machine interface from recorded real output.
D="__FIX__"
echo "$*" >> "__ARGS__"
case "$1" in
  --status) cat "$D/status.json" ;;
  --list-env) python3 - "$3" <<'PYEOF2'
import json, re, sys
out, desc = [], []
for n, raw in enumerate(open(sys.argv[1]).read().split("\n"), 1):
    if raw == "" and n == len(open(sys.argv[1]).read().split("\n")):
        break
    body = raw.strip()
    if not body:
        out.append({"line": n, "kind": "blank"}); desc = []; continue
    off = body.startswith("#")
    core = body.lstrip("#").strip() if off else body
    m = re.fullmatch(r"([A-Za-z0-9_.-]+)\|(https?://\S+)\|(\S+\.conf)", core)
    if m:
        out.append({"line": n, "kind": "disabled" if off else "list", "name": m[1],
                    "url": m[2], "output": m[3], "description": " ".join(desc)}); desc = []
    elif off:
        out.append({"line": n, "kind": "comment"}); desc.append(core)
    else:
        out.append({"line": n, "kind": "error", "error": "Skipping malformed line: " + core})
print(json.dumps({"schema": 1, "ok": True, "file": sys.argv[1], "lines": out}))
PYEOF2
    ;;
  --validate)
    if grep -q '^bad' "$3"; then cat "$D/validate-bad.json"; exit 2; fi
    cat "$D/validate-ok.json" ;;
  --check-url)
    case "$2" in *html*) cat "$D/check-html.json"; exit 2 ;; esac
    cat "$D/check-ok.json" ;;
  --install-cron) echo "scheduled: $2" ;;
  --remove-cron) echo "removed" ;;
  *)
    out=updated; case " $* " in *" --dry-run "*) out=dry_run ;; esac
    p() { echo "##PROGRESS $1"; }
    p '{"phase":"lock","state":"done"}'
    p '{"phase":"fetch","list":"hagezi_pro","i":1,"n":1,"state":"start"}'
    echo "downloading hagezi_pro"
    p '{"phase":"fetch","list":"hagezi_pro","i":1,"n":1,"state":"ok","domains":300,"prev":250}'
    p '{"phase":"plan","state":"item","action":"update","file":"hagezi_pro.conf"}'
    p '{"phase":"done","exit":'"${FAKE_RC:-0}"',"outcome":"'"$out"'","changed":1}'
    exit "${FAKE_RC:-0}" ;;
esac
"""


@dataclass
class FakeLists:
    """A fake update_dns.sh + blocklists.env on the 'Firewalla' (a temp dir)."""

    script: Path
    env_file: Path
    args_log: Path

    def raw_calls(self) -> list[str]:
        """Every call's arguments as passed."""
        return self.args_log.read_text().splitlines() if self.args_log.exists() else []

    def calls(self) -> list[str]:
        """Like :meth:`raw_calls`, without the trailing ``--env`` an update or a schedule gets
        because the test env file is not the script's default one."""
        env = f" --env {self.env_file}"
        return [
            c if c.startswith(("--status", "--list-env", "--validate")) else c.removesuffix(env)
            for c in self.raw_calls()
        ]


@pytest.fixture
def fake_lists(make_env, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """``fake_lists(**config_overrides)`` → ``(Env, FakeLists)`` with the list script wired in."""

    def factory(**overrides: str) -> tuple[Env, FakeLists]:
        fw = tmp_path / "fw"
        script, env_file, args = fw / "update_dns.sh", fw / "blocklists.env", fw / "args.log"
        env = make_env(
            LIST_MANAGE="on", LIST_SCRIPT=str(script), LIST_ENV_FILE=str(env_file), **overrides
        )
        fix = FIXTURES / "script-3.2.0"
        script.write_text(FAKE_SCRIPT.replace("__FIX__", str(fix)).replace("__ARGS__", str(args)))
        script.chmod(0o755)
        clean = [ln for ln in (fix / "blocklists.env").read_text().splitlines() if "bad" not in ln]
        env_file.write_text("\n".join(clean) + "\n")
        shim = tmp_path / "bin"
        shim.mkdir(exist_ok=True)
        sudo = shim / "sudo"
        sudo.write_text('#!/bin/bash\n[ "$1" = -n ] && shift\nexec "$@"\n')
        sudo.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")
        return env, FakeLists(script, env_file, args)

    return factory
