"""Environment-driven configuration.

Every setting comes from the environment. Any variable may instead be supplied
as ``<NAME>_FILE`` pointing at a file whose (stripped) contents are the value,
which keeps secrets out of ``podman inspect`` / ``docker inspect`` output.
Validation is strict and happens once at startup; failures raise
:class:`ConfigError` with every problem listed, and values are never echoed.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_BLOCK_ACTIONS = (
    "always_null,always_nxdomain,always_refuse,always_deny,refuse,deny,inform_deny"
)
DEFAULT_WEB_BIND = "localhost:8080"
DEFAULT_LOOKUP_URL = "https://www.talosintelligence.com/reputation_center/lookup?search={domain}"
DEFAULT_LIST_DIR = "/home/pi/.firewalla/config/unbound_local"
DEFAULT_ALLOW_FILE = "/home/pi/.firewalla/config/unbound_local/00-blocktop-allow.conf"
DEFAULT_LIST_SCRIPT = "/home/pi/update_dns.sh"
DEFAULT_LIST_ENV = "/home/pi/.firewalla/config/blocklists.env"
_SECRET_NAME = re.compile(r"PASS|SECRET|TOKEN", re.IGNORECASE)
_SECRET_PATH = frozenset({"NOTIFY_URL"})  # the path is the ntfy topic or the webhook's key
_SAFE_URL = re.compile(r"(https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/-]*)?)?")
_SAFE_REMOTE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_HOST = re.compile(r"^[A-Za-z0-9.:-]+$")
_SAFE_USER = re.compile(r"^[a-z_][a-z0-9_-]*$")
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9 ._'()-]{0,32}$")
_SAFE_SOURCE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_GLOB = re.compile(r"[A-Za-z0-9*?._-]{1,64}")
# http(s) URL template containing {domain}; an off word (see FALSE_WORDS) or "none" disables.
_SAFE_LOOKUP = re.compile(
    r"https?://[A-Za-z0-9.:\[\]-]+(/[A-Za-z0-9._~/?=&%+:,-]*)?\{domain\}[A-Za-z0-9._~/?=&%+:,-]*"
)
_WEB_NAME = re.compile(r"(\*\.)?[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_LIST_NAME = re.compile(r"[a-z0-9._-]{1,64}")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{0,512}")
# Accepted spellings for every on/off setting (case-insensitive). The same "off" words also
# turn off LOOKUP_URL and the "0 = off" numbers (HEARTBEAT_MINUTES, DEDUP_SECONDS).
TRUE_WORDS = frozenset({"1", "true", "yes", "y", "on", "enable", "enabled"})
FALSE_WORDS = frozenset({"0", "false", "no", "n", "off", "disable", "disabled"})
_BOOL_HINT = "must be on or off (also true/false, yes/no, 1/0, enable/disable)"
_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
# What Firewalla's dnsmasq logs when it does not know the sender's MAC (its own lookups, an
# IPv6 address it has not tied to a device yet). Never a device.
PLACEHOLDER_MACS = frozenset({"ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"})
_CLIENT_NAME = re.compile(r"[A-Za-z0-9 ._'()-]{1,32}")
DEFAULT_ACL_LOG = "/alog/dnsmasq-acl.log"

# More Firewallas: ``FW2_HOST`` … ``FW9_HOST`` add one each, and ``FW2_<NAME>`` overrides one of
# these settings for it (``FW_USER`` -> ``FW2_USER``, ``CLIENTS`` -> ``FW2_CLIENTS``). Everything
# else is shared.
MAX_FIREWALLAS = 9
PER_FIREWALLA = (
    "FW_HOST",
    "FW_NAME",
    "FW_PORT",
    "FW_USER",
    "FW_SSH_KEY",
    "FW_KNOWN_HOSTS",
    "FW_LOG_DIR",
    "FW_LOG_NAME",
    "FW_UNBOUND_DIR",
    "ALLOW_FILE",
    "LIST_DIR",
    "LIST_PATTERN",
    "LIST_MANAGE",
    "LIST_SCRIPT",
    "LIST_ENV_FILE",
    "CLIENTS",
    "ACL_LOG",
    "CLIENT_NAMES",
    "CLIENT_NETWORKS",
    "NOTIFY_CLIENTS",
    "NOTIFY_CLIENT_LISTS",
)
_NOT_INHERITED = frozenset({"FW_HOST", "FW_NAME"})
_NUMBERED = re.compile(r"FW(\d+)_.+")


class ConfigError(Exception):
    """Raised when the environment does not describe a valid configuration."""


@dataclass(frozen=True)
class Config:
    """Validated, immutable runtime configuration."""

    tz: ZoneInfo
    tz_name: str
    # Firewalla / SSH
    fw_host: str
    fw_port: int
    fw_user: str
    fw_name: str
    fw_ssh_key: Path
    fw_known_hosts: Path
    fw_log_dir: str
    fw_log_name: str
    fw_unbound_dir: str
    source: str
    # Pull
    pull_interval_minutes: int
    heartbeat_minutes: int
    pull_timeout_seconds: int
    pull_max_retries: int
    pull_backoff_base: float
    pull_startup_delay: int
    ssh_connect_timeout: int
    chunk_bytes: int
    breaker_threshold: int
    breaker_cooldown_minutes: int
    # Remote lifecycle
    remote_rotate_hours: int
    remote_max_mb: int
    remote_delete: bool
    # Query stats / allow helper
    qstats_enabled: bool
    allow_file: str
    allow_list_enabled: bool
    # Blocklist attribution
    lists_enabled: bool
    list_dir: str
    list_pattern: str
    list_max_mb: int
    lists_unlisted_min_pct: int
    # Alerts
    notify_url: str = field(repr=False)  # the path is the topic: a secret
    notify_kind: str
    notify_token: str = field(repr=False)
    notify_stale_hours: int
    notify_cooldown_hours: int
    notify_lists: bool
    notify_clients: bool
    notify_client_min: int
    notify_client_lists: tuple[str, ...]  # lower case, as shown in the Lists view or file names
    # Storage
    log_dir: Path
    db_path: Path
    days_keep_data: int
    min_free_mb: int
    backfill_on_first_run: bool
    # Parsing
    block_actions: frozenset[str]
    dedup_seconds: int
    # Live
    live_window_minutes: int
    live_poll_seconds: int
    live_follow_max_minutes: int
    # UI
    top_n: int
    new_window_hours: int
    week_mode: str
    ui_refresh_seconds: int
    # Web
    web_enabled: bool
    web_bind: str
    web_hosts: tuple[str, ...]
    web_port: int
    web_public_url: str
    web_allowed_hosts: tuple[str, ...]
    web_max_sessions: int
    api_enabled: bool
    metrics_enabled: bool
    lookup_url: str
    # Clients (dnsmasq ACL log)
    clients_enabled: bool = False
    # Device names from Firewalla's own device list (Redis), read-only, refreshed every ACL poll
    client_names_firewalla: bool = True
    client_pull_minutes: int = 10
    acl_log: str = DEFAULT_ACL_LOG
    # MAC (lower case, ":"-separated) -> display name
    client_names: Mapping[str, str] = field(default_factory=dict, repr=False)
    # (label, network) in order; the first network containing a client IP wins
    client_networks: tuple[tuple[str, ipaddress.IPv4Network | ipaddress.IPv6Network], ...] = ()
    # Blocklist management through firewalla-huge-blocklists' update_dns.sh (v3.2.0+)
    list_manage: bool = False
    list_manage_web: bool = False
    list_script: str = DEFAULT_LIST_SCRIPT
    list_env_file: str = DEFAULT_LIST_ENV
    list_update_timeout: int = 900
    list_env_backups: int = 10
    # Misc
    log_level: str = "INFO"
    run_dir: Path = field(default=Path("/tmp/blocktop"))  # noqa: S108 - tmpfs in container
    # (name, shown value, "set" | "default" | "file") per variable read; startup summary only
    settings: tuple[tuple[str, str, str], ...] = field(default=(), repr=False, compare=False)
    # Several Firewallas: this one's number (1 = the ``FW_`` settings), whether there are more,
    # and, on the first one only, the configurations of the others.
    fw_number: int = 1
    several: bool = False
    others: tuple[Config, ...] = field(default=(), repr=False)

    @property
    def firewallas(self) -> tuple[Config, ...]:
        """Every configured Firewalla, this one first."""
        return (self, *self.others)

    @property
    def remote_log_path(self) -> str:
        """Absolute path of the active Unbound block log on the Firewalla."""
        return f"{self.fw_log_dir}/{self.fw_log_name}"

    @property
    def health_path(self) -> Path:
        """Heartbeat file touched by the daemon loop."""
        return self.db_path.parent / "health"

    @property
    def lock_path(self) -> Path:
        """Advisory lock file preventing overlapping pulls."""
        return self.db_path.parent / "pull.lock"

    @property
    def export_dir(self) -> Path:
        """Directory for CSV/JSON exports from the UI."""
        return self.db_path.parent / "exports"


def _hint(value: str) -> str:
    """Name the usual reason for a bad value from an env file: Podman keeps ``# comments``."""
    return " (the comment after it counts as part of the value)" if " #" in value else ""


class _Env:
    """Reads raw values, honouring ``*_FILE`` indirection, and collects errors."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self.errors: list[str] = []
        self.seen: dict[str, tuple[str, str]] = {}
        self._from_file: set[str] = set()

    def note(self, name: str, value: object, was_set: bool) -> None:
        """Record the effective value of ``name`` for the startup summary (secrets masked)."""
        if name in self._from_file:
            self.seen[name] = ("(read from file)", "file")
        else:
            shown = "***" if _SECRET_NAME.search(name) and value else str(value)
            if name in _SECRET_PATH and shown:
                shown = re.sub(r"^(https?://[^/]*)?.*", lambda m: f"{m[1] or ''}/***", shown)
            self.seen[name] = (shown, "set" if was_set else "default")

    def raw(self, name: str) -> str | None:
        file_var = f"{name}_FILE"
        if self._env.get(file_var):
            self._from_file.add(name)
            try:
                return Path(self._env[file_var]).read_text(encoding="utf-8").strip()
            except OSError as exc:
                self.errors.append(f"{file_var}: cannot read file ({exc.strerror})")
                return None
            except UnicodeDecodeError:
                self.errors.append(f"{file_var}: file is not UTF-8 text")
                return None
        value = self._env.get(name)
        return value.strip() if value is not None else None

    def str_(
        self,
        name: str,
        default: str | None = None,
        pattern: re.Pattern[str] | None = None,
        choices: tuple[str, ...] | None = None,
    ) -> str:
        value = self.raw(name)
        if value is None or value == "":
            if default is None:
                self.errors.append(f"{name}: required")
                return ""
            value = default
            self.note(name, value, False)
        else:
            self.note(name, value, True)
        if pattern is not None and not pattern.fullmatch(value):
            self.errors.append(f"{name}: invalid format")
        if choices is not None and value not in choices:
            self.errors.append(f"{name}: must be one of {', '.join(choices)}")
        return value

    def int_(self, name: str, default: int, lo: int, hi: int, *, zero_is_off: bool = False) -> int:
        """Integer in ``[lo, hi]``. With ``zero_is_off``, any off word (``off`` …) means 0."""
        value = self.raw(name)
        if value is None or value == "":
            self.note(name, default, False)
            return default
        self.note(name, value, True)
        if zero_is_off and value.lower() in FALSE_WORDS:
            return 0
        try:
            parsed = int(value)
        except ValueError:
            self.errors.append(f"{name}: must be an integer{_hint(value)}")
            return default
        if not lo <= parsed <= hi:
            self.errors.append(f"{name}: must be between {lo} and {hi}")
        return parsed

    def float_(self, name: str, default: float, lo: float, hi: float) -> float:
        value = self.raw(name)
        if value is None or value == "":
            self.note(name, default, False)
            return default
        self.note(name, value, True)
        try:
            parsed = float(value)
        except ValueError:
            self.errors.append(f"{name}: must be a number{_hint(value)}")
            return default
        if not lo <= parsed <= hi:
            self.errors.append(f"{name}: must be between {lo} and {hi}")
        return parsed

    def bool_(self, name: str, default: bool) -> bool:
        value = self.raw(name)
        if value is None or value == "":
            self.note(name, str(default).lower(), False)
            return default
        self.note(name, value, True)
        lowered = value.lower()
        if lowered in TRUE_WORDS:
            return True
        if lowered in FALSE_WORDS:
            return False
        self.errors.append(f"{name}: {_BOOL_HINT}{_hint(value)}")
        return default

    def readable_file(self, name: str, default: str | None = None) -> Path:
        value = self.str_(name, default)
        path = Path(value)
        if value and not os.access(path, os.R_OK):
            self.errors.append(f"{name}: file not readable")
        return path


def _parse_bind(env: _Env) -> tuple[str, tuple[str, ...], int]:
    """Parse ``WEB_BIND`` (``host:port``) into ``(raw, hosts, port)``.

    ``*`` (or ``dual``) binds every interface on both IPv4 and IPv6; ``localhost`` binds both
    loopbacks. Python's ``::`` is IPv6-only, so dual stack means one socket per family.
    Otherwise ``host`` must be an IPv4/IPv6 literal (single family).
    """
    bind = env.str_("WEB_BIND", DEFAULT_WEB_BIND)
    host, sep, port_s = bind.rpartition(":")
    host = host.strip("[]")
    if not sep or not host or not port_s.isdecimal() or not 1 <= int(port_s) <= 65535:
        env.errors.append("WEB_BIND: must be host:port")
        return bind, ("127.0.0.1", "::1"), 8080
    if host in {"*", "dual"}:
        return bind, ("0.0.0.0", "::"), int(port_s)  # noqa: S104 - opt-in, documented
    if host == "localhost":
        return bind, ("127.0.0.1", "::1"), int(port_s)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        env.errors.append("WEB_BIND: host must be *, localhost or an IPv4/IPv6 address")
        return bind, ("127.0.0.1", "::1"), int(port_s)
    return bind, (host,), int(port_s)


def _lookup(env: _Env) -> str:
    """``LOOKUP_URL`` template, or ``""`` for an off word (``off``, ``false`` …) or ``none``."""
    value = env.str_("LOOKUP_URL", DEFAULT_LOOKUP_URL)
    if value.lower() in FALSE_WORDS | {"none"}:
        return ""
    if not _SAFE_LOOKUP.fullmatch(value):
        env.errors.append("LOOKUP_URL: invalid format")
    return value


def normalise_mac(value: str) -> str | None:
    """``AA-BB-…`` / ``aa:bb:…`` → ``aa:bb:cc:dd:ee:ff``, or ``None`` if it is not a MAC."""
    mac = value.strip().lower().replace("-", ":")
    return mac if _MAC.fullmatch(mac) else None


def _entries(raw: str) -> list[str]:
    """Split a comma- or newline-separated list, dropping blanks and ``#`` comment lines."""
    out = []
    for line in raw.splitlines():
        if line.strip().startswith("#"):
            continue
        out += [part.strip() for part in line.split(",") if part.strip()]
    return out


def _client_names(env: _Env) -> dict[str, str]:
    """``CLIENT_NAMES``: ``mac=name`` entries. Errors name the entry number, never its value."""
    raw = env.raw("CLIENT_NAMES") or ""
    env.note("CLIENT_NAMES", f"{len(_entries(raw))} entries", bool(raw))
    names: dict[str, str] = {}
    for i, entry in enumerate(_entries(raw), 1):
        mac_s, sep, name = entry.partition("=")
        mac, name = normalise_mac(mac_s), name.strip()
        if not sep or mac is None:
            env.errors.append(f"CLIENT_NAMES: entry {i}: expected mac=name with a valid MAC")
        elif not _CLIENT_NAME.fullmatch(name):
            env.errors.append(
                f"CLIENT_NAMES: entry {i}: name must be 1-32 of A-Z a-z 0-9 space . _ ' ( ) -"
            )
        elif mac in names:
            env.errors.append(f"CLIENT_NAMES: entry {i}: MAC listed twice")
        else:
            names[mac] = name
    return names


def _client_networks(
    env: _Env,
) -> tuple[tuple[str, ipaddress.IPv4Network | ipaddress.IPv6Network], ...]:
    """``CLIENT_NETWORKS``: ``label=cidr`` entries, kept in order (first match wins)."""
    raw = env.raw("CLIENT_NETWORKS") or ""
    env.note("CLIENT_NETWORKS", raw or "(none)", bool(raw))
    nets: list[tuple[str, ipaddress.IPv4Network | ipaddress.IPv6Network]] = []
    for i, entry in enumerate(_entries(raw), 1):
        label, sep, cidr = entry.partition("=")
        label = label.strip()
        if not sep or not _CLIENT_NAME.fullmatch(label):
            env.errors.append(f"CLIENT_NETWORKS: entry {i}: expected label=cidr")
            continue
        try:
            nets.append((label, ipaddress.ip_network(cidr.strip(), strict=False)))
        except ValueError:
            env.errors.append(f"CLIENT_NETWORKS: entry {i}: invalid network")
    return tuple(nets)


def _list_names(env: _Env) -> tuple[str, ...]:
    """``NOTIFY_CLIENT_LISTS``: names of blocklists, comma separated."""
    raw = env.str_("NOTIFY_CLIENT_LISTS", "")
    names = tuple(n.strip().lower() for n in raw.split(",") if n.strip())
    if not all(_LIST_NAME.fullmatch(n) for n in names):
        env.errors.append(
            "NOTIFY_CLIENT_LISTS: names separated by commas, as shown in the Lists view"
        )
    return names


def _allowed_hosts(env: _Env) -> tuple[str, ...]:
    """``WEB_ALLOWED_HOSTS``: extra names the web UI may be opened by, comma separated.

    A name, ``*.domain`` for everything below it, or ``*`` to turn the check off.
    """
    raw = env.str_("WEB_ALLOWED_HOSTS", "")
    names = tuple(n.strip().lower() for n in raw.split(",") if n.strip())
    if not all(n == "*" or _WEB_NAME.fullmatch(n) for n in names):
        env.errors.append(
            "WEB_ALLOWED_HOSTS: names separated by commas, without http:// or a port "
            "(nas.example.org, *.example.org)"
        )
    return names


def load(env: Mapping[str, str] | None = None, *, require_ssh: bool = True) -> Config:
    """Build a :class:`Config` from ``env`` (defaults to ``os.environ``).

    ``require_ssh=False`` skips key/known_hosts checks for UI-only processes that
    never open SSH connections. Further Firewallas are in :attr:`Config.others`.
    """
    env = os.environ if env is None else env
    cfg, errors = _load_one(env, require_ssh)
    numbers, bad = _firewalla_numbers(env)
    errors += bad
    others = []
    for number in numbers:
        other, more = _load_other(env, number, require_ssh, errors)
        errors += more
        others.append(other)
    if others:
        cfg = replace(cfg, several=True, others=tuple(others))
        errors = errors or _same_twice(cfg)
    if errors:
        raise ConfigError("invalid configuration:\n  - " + "\n  - ".join(errors))
    return cfg


def _numbered(name: str, number: int) -> str:
    """``FW_USER`` -> ``FW2_USER``, ``CLIENTS`` -> ``FW2_CLIENTS``."""
    return f"FW{number}_{name.removeprefix('FW_')}"


def _firewalla_numbers(env: Mapping[str, str]) -> tuple[list[int], list[str]]:
    """Numbers of the further Firewallas in ``env``, and what is wrong with their variables."""
    numbers: set[int] = set()
    errors = []
    for key in sorted(env):
        match = _NUMBERED.fullmatch(key)
        if match is None or not env[key].strip():
            continue
        number = int(match[1])
        if match[1] not in {str(n) for n in range(2, MAX_FIREWALLAS + 1)}:
            errors.append(
                f"{key}: the first Firewalla is FW_…, the others are FW2_… to FW{MAX_FIREWALLAS}_…"
            )
        elif key not in {
            _numbered(name, number) + suffix for name in PER_FIREWALLA for suffix in ("", "_FILE")
        }:
            errors.append(f"{key}: not a setting a single Firewalla can have")
        else:
            numbers.add(number)
    return sorted(numbers), errors


def _load_other(
    env: Mapping[str, str], number: int, require_ssh: bool, known: list[str]
) -> tuple[Config, list[str]]:
    """Firewalla ``number``: the shared settings with its own on top, and folders of its own.

    Errors use the names it was configured with; those in ``known`` (an inherited value that is
    already reported) are left out.
    """
    own = {}
    derived = {k: v for k, v in env.items() if k.removesuffix("_FILE") not in _NOT_INHERITED}
    for name in PER_FIREWALLA:
        found = {
            name + suffix: value
            for suffix in ("", "_FILE")
            if (value := env.get(_numbered(name, number) + suffix, "")).strip()
        }
        if found:  # both forms of the inherited one go: a file would win over a plain value
            derived.pop(name, None)
            derived.pop(f"{name}_FILE", None)
            derived |= found
            own[name] = _numbered(name, number)
    if "FW_NAME" not in own:
        derived["FW_NAME"] = f"Firewalla {number}"
    cfg, raw = _load_one(derived, require_ssh)
    errors = []
    if "FW_HOST" not in own and not require_ssh:  # with SSH, _load_one says so
        raw.append("FW_HOST: required")
    for error in raw:
        name, _, why = error.partition(":")
        base = name if name in PER_FIREWALLA else name.removesuffix("_FILE")
        if base not in own and error in known:
            continue
        shown = _numbered(name, number) if base in PER_FIREWALLA else name
        errors.append(f"{shown}:{why}")
    folder = f"fw{number}"
    cfg = replace(
        cfg,
        log_dir=cfg.log_dir / folder,
        db_path=cfg.db_path.parent / folder / cfg.db_path.name,
        run_dir=cfg.run_dir / folder,
        settings=tuple((own[k], v, src) for k, v, src in cfg.settings if k in own),
        fw_number=number,
        several=True,
    )
    return cfg, errors


def _same_twice(cfg: Config) -> list[str]:
    """Two daemons on one Firewalla would rotate and delete each other's log; two of the same
    name could not be told apart in the UI, alerts and metrics."""
    errors = []
    hosts: dict[tuple[str, int], int] = {}
    names: dict[str, int] = {}
    for c in cfg.firewallas:
        first = hosts.setdefault((c.fw_host.lower(), c.fw_port), c.fw_number)
        if first != c.fw_number and c.fw_host:
            errors.append(f"FW{c.fw_number}_HOST: the same as Firewalla {first}")
        first = names.setdefault(c.fw_name.lower(), c.fw_number)
        if first != c.fw_number:
            errors.append(f"FW{c.fw_number}_NAME: the same as Firewalla {first}")
    return errors


def _load_one(env: Mapping[str, str], require_ssh: bool) -> tuple[Config, list[str]]:
    """One Firewalla's configuration from the plain variable names, and every problem found."""
    e = _Env(env)

    tz_name = e.str_("TZ", "UTC")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        e.errors.append("TZ: unknown time zone")
        tz = ZoneInfo("UTC")

    if require_ssh:
        ssh_key = e.readable_file("FW_SSH_KEY", "/run/secrets/fw_ssh_key")
        known_hosts = e.readable_file("FW_KNOWN_HOSTS", "/run/secrets/fw_known_hosts")
    else:
        ssh_key = Path(e.str_("FW_SSH_KEY", "/run/secrets/fw_ssh_key"))
        known_hosts = Path(e.str_("FW_KNOWN_HOSTS", "/run/secrets/fw_known_hosts"))

    block_actions_raw = e.str_("BLOCK_ACTIONS", DEFAULT_BLOCK_ACTIONS)
    block_actions = frozenset(a.strip() for a in block_actions_raw.split(",") if a.strip())
    if not block_actions:
        e.errors.append("BLOCK_ACTIONS: must list at least one action")

    web_bind, web_hosts, web_port = _parse_bind(e)

    cfg = Config(
        tz=tz,
        tz_name=tz_name,
        fw_host=e.str_("FW_HOST", None if require_ssh else "unset", _SAFE_HOST),
        fw_port=e.int_("FW_PORT", 22, 1, 65535),
        fw_user=e.str_("FW_USER", "pi", _SAFE_USER),
        fw_name=e.str_("FW_NAME", "Firewalla", _SAFE_LABEL),
        fw_ssh_key=ssh_key,
        fw_known_hosts=known_hosts,
        fw_log_dir=e.str_("FW_LOG_DIR", "/log/blocktop", _SAFE_REMOTE_PATH).rstrip("/"),
        fw_log_name=e.str_("FW_LOG_NAME", "blocks.log", _SAFE_NAME),
        fw_unbound_dir=e.str_(
            "FW_UNBOUND_DIR", "/home/pi/.firewalla/run/unbound", _SAFE_REMOTE_PATH
        ).rstrip("/"),
        source=e.str_("SOURCE_NAME", "firewalla", _SAFE_SOURCE),
        pull_interval_minutes=e.int_("PULL_INTERVAL_MINUTES", 60, 5, 1440),
        heartbeat_minutes=e.int_("HEARTBEAT_MINUTES", 15, 0, 1440, zero_is_off=True),
        pull_timeout_seconds=e.int_("PULL_TIMEOUT_SECONDS", 300, 10, 3600),
        pull_max_retries=e.int_("PULL_MAX_RETRIES", 3, 0, 10),
        pull_backoff_base=e.float_("PULL_BACKOFF_BASE", 5.0, 0.0, 300.0),
        pull_startup_delay=e.int_("PULL_STARTUP_DELAY", 10, 0, 3600),
        ssh_connect_timeout=e.int_("SSH_CONNECT_TIMEOUT", 10, 1, 120),
        # Each chunk is staged in /tmp (64 MB tmpfs) and held in memory a few times over.
        chunk_bytes=e.int_("PULL_CHUNK_MB", 16, 1, 32) * 1024 * 1024,
        breaker_threshold=e.int_("BREAKER_THRESHOLD", 5, 1, 100),
        breaker_cooldown_minutes=e.int_("BREAKER_COOLDOWN_MINUTES", 60, 1, 1440),
        remote_rotate_hours=e.int_("REMOTE_ROTATE_HOURS", 24, 1, 168),
        remote_max_mb=e.int_("REMOTE_MAX_MB", 100, 1, 4096),
        remote_delete=e.bool_("REMOTE_DELETE", True),
        qstats_enabled=e.bool_("QSTATS_ENABLED", True),
        allow_file=e.str_("ALLOW_FILE", DEFAULT_ALLOW_FILE, _SAFE_REMOTE_PATH),
        allow_list_enabled=e.bool_("ALLOW_LIST_ENABLED", True),
        lists_enabled=e.bool_("LISTS_ENABLED", True),
        list_dir=e.str_("LIST_DIR", DEFAULT_LIST_DIR, _SAFE_REMOTE_PATH).rstrip("/"),
        list_pattern=e.str_("LIST_PATTERN", "*.conf", _SAFE_GLOB),
        list_max_mb=e.int_("LIST_MAX_MB", 256, 1, 2048),
        lists_unlisted_min_pct=e.int_("LISTS_UNLISTED_MIN_PCT", 1, 0, 100),
        notify_url=e.str_("NOTIFY_URL", "", _SAFE_URL).rstrip("/"),
        notify_kind=e.str_("NOTIFY_KIND", "ntfy", choices=("ntfy", "webhook")),
        notify_token=e.str_("NOTIFY_TOKEN", "", _SAFE_TOKEN),
        notify_stale_hours=e.int_("NOTIFY_STALE_HOURS", 3, 1, 168),
        notify_cooldown_hours=e.int_("NOTIFY_COOLDOWN_HOURS", 6, 1, 168),
        notify_lists=e.bool_("NOTIFY_LISTS", True),
        notify_clients=e.bool_("NOTIFY_CLIENTS", False),
        notify_client_min=e.int_("NOTIFY_CLIENT_MIN", 300, 10, 1_000_000),
        notify_client_lists=_list_names(e),
        log_dir=Path(e.str_("LOG_DIR", "/data/logs")),
        db_path=Path(e.str_("DB_PATH", "/data/db/blocktop.db")),
        days_keep_data=e.int_("DAYS_KEEP_DATA", 30, 1, 365),
        min_free_mb=e.int_("MIN_FREE_MB", 500, 0, 1_000_000),
        backfill_on_first_run=e.bool_("BACKFILL_ON_FIRST_RUN", True),
        block_actions=block_actions,
        dedup_seconds=e.int_("DEDUP_SECONDS", 1, 0, 60, zero_is_off=True),
        live_window_minutes=e.int_("LIVE_WINDOW_MINUTES", 5, 1, 60),
        live_poll_seconds=e.int_("LIVE_POLL_SECONDS", 10, 5, 300),
        live_follow_max_minutes=e.int_("LIVE_FOLLOW_MAX_MINUTES", 15, 1, 120),
        top_n=e.int_("TOP_N", 20, 5, 200),
        new_window_hours=e.int_("NEW_WINDOW_HOURS", 24, 1, 168),
        week_mode=e.str_("WEEK_MODE", "rolling", choices=("rolling", "calendar")),
        ui_refresh_seconds=e.int_("UI_REFRESH_SECONDS", 5, 1, 3600),
        web_enabled=e.bool_("WEB_ENABLED", False),
        web_bind=web_bind,
        web_hosts=web_hosts,
        web_port=web_port,
        web_public_url=e.str_("WEB_PUBLIC_URL", "", _SAFE_URL).rstrip("/"),
        web_allowed_hosts=_allowed_hosts(e),
        web_max_sessions=e.int_("WEB_MAX_SESSIONS", 3, 1, 50),
        api_enabled=(api := e.bool_("API_ENABLED", True)),
        metrics_enabled=e.bool_("METRICS_ENABLED", api),
        lookup_url=_lookup(e),
        clients_enabled=e.bool_("CLIENTS", False),
        client_names_firewalla=e.bool_("CLIENT_NAMES_FIREWALLA", True),
        # Firewalla rotates the ACL log about every 10 min and keeps ~50 min: poll well inside it.
        client_pull_minutes=e.int_("CLIENT_PULL_MINUTES", 10, 1, 20),
        acl_log=e.str_("ACL_LOG", DEFAULT_ACL_LOG, _SAFE_REMOTE_PATH),
        client_names=_client_names(e),
        client_networks=_client_networks(e),
        list_manage=e.bool_("LIST_MANAGE", False),
        list_manage_web=e.bool_("LIST_MANAGE_WEB", False),
        list_script=e.str_("LIST_SCRIPT", DEFAULT_LIST_SCRIPT, _SAFE_REMOTE_PATH),
        list_env_file=e.str_("LIST_ENV_FILE", DEFAULT_LIST_ENV, _SAFE_REMOTE_PATH),
        list_update_timeout=e.int_("LIST_UPDATE_TIMEOUT", 900, 60, 21600),
        list_env_backups=e.int_("LIST_ENV_BACKUPS", 10, 1, 100),
        log_level=e.str_("LOG_LEVEL", "INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")),
        run_dir=Path(e.str_("RUN_DIR", "/tmp/blocktop")),  # noqa: S108 - tmpfs in container
        settings=tuple((k, v, src) for k, (v, src) in e.seen.items()),
    )
    if cfg.notify_clients and not cfg.clients_enabled:
        e.errors.append("NOTIFY_CLIENTS: needs CLIENTS=on")
    return cfg, e.errors
