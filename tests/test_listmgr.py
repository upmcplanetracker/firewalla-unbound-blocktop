"""listmgr: parsers on real script output, and the SSH-side operations on a fake Firewalla."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from blocktop import envfile, listmgr
from blocktop.remote import Remote, local_prefix

FIX = Path(__file__).parent / "fixtures" / "script-3.2.0"


def mgr(env) -> listmgr.ListManager:  # type: ignore[no-untyped-def]
    return listmgr.ListManager(
        env.cfg, Remote(env.cfg, local_prefix()), clock=lambda: 1_800_000_000
    )


def test_parse_status_real_output() -> None:
    st = listmgr.parse_status((FIX / "status.json").read_bytes())
    assert st.version == "3.2.0" and st.env_errors == 1 and not st.unbound_running
    assert [r.name for r in st.lists] == ["hagezi_pro", "oisd_big"]
    assert st.lists[0].age_days is None and st.lists[0].result == "not run yet"
    assert st.schedule_cron is None and not st.running


def test_parse_list_env_kinds() -> None:
    lines = listmgr.parse_list_env((FIX / "list-env.json").read_bytes())
    assert [ln.kind for ln in lines] == [
        "comment", "comment", "list", "comment", "list", "disabled", "error",
    ]  # fmt: skip
    assert lines[2].description == "header Hagezi Pro"
    assert "malformed" in lines[-1].error


def test_parse_validate_and_check_url() -> None:
    bad = listmgr.parse_validate((FIX / "validate-bad.json").read_bytes())
    assert not bad.ok and bad.errors[0][0] == 7
    assert listmgr.parse_validate((FIX / "validate-ok.json").read_bytes()).ok
    ok = listmgr.parse_check_url((FIX / "check-ok.json").read_bytes())
    assert ok.ok and ok.domains == 300 and ok.formats == {"hosts": 300}
    html = listmgr.parse_check_url((FIX / "check-html.json").read_bytes())
    assert not html.ok and html.html and "HTML" in html.reason


def test_parsers_reject_garbage_and_newer_schema() -> None:
    with pytest.raises(listmgr.ListMgrError, match="not JSON"):
        listmgr.parse_status(b"usage: update_dns.sh")
    with pytest.raises(listmgr.ListMgrError, match="newer"):
        listmgr.parse_status(b'{"schema": 2}')


def test_mask_url_hides_credentials_and_query() -> None:
    assert listmgr.mask_url("https://u:p@host.example:8443/a/b.txt?token=SECRET") == (
        "https://host.example:8443/a/b.txt?…"
    )
    assert listmgr.mask_url("https://host.example/a.txt") == "https://host.example/a.txt"


def test_progress_line_parsing() -> None:
    assert listmgr.parse_progress('##PROGRESS {"phase":"fetch"}') == {"phase": "fetch"}
    assert listmgr.parse_progress("##PROGRESS not json") is None
    assert listmgr.parse_progress("plain log line") is None


def test_status_through_command_string(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    st = mgr(env).status()
    assert st.version == "3.2.0"
    assert fake.calls() == [f"--status --json --env {fake.env_file}"]


def test_check_url_sends_url_on_stdin_not_in_argv(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    url = "https://example.com/a.txt?t=1;touch${IFS}pwned"
    res = mgr(env).check_url(url)
    assert res.ok
    assert fake.calls() == [f"--check-url {url}"]  # reached the script as ONE argument
    assert not (fake.script.parent / "pwned").exists()
    assert mgr(env).check_url("https://example.com/page.html").html
    with pytest.raises(listmgr.ListMgrError, match="url"):
        mgr(env).check_url("ftp://example.com/x")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_apply_env_swaps_backs_up_and_validates(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    old = fake.env_file.read_text()
    new = envfile.set_enabled(old, "oisd_big", False)
    res = mgr(env).apply_env(_sha(fake.env_file), new)
    assert res.ok and fake.env_file.read_text() == new
    assert Path(res.backup).read_text() == old and res.backup.endswith(".bak.1800000000")
    assert not list(fake.env_file.parent.glob("blocklists.env.new.*"))
    assert fake.calls()[-1].startswith("--validate --env ")


def test_apply_env_refuses_invalid_candidate(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    old = fake.env_file.read_text()
    res = mgr(env).apply_env(_sha(fake.env_file), old + "bad line\n")
    assert not res.ok and res.errors and fake.env_file.read_text() == old
    assert not list(fake.env_file.parent.glob("blocklists.env.*"))


def test_apply_env_detects_concurrent_change(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    base = _sha(fake.env_file)
    fake.env_file.write_text(fake.env_file.read_text() + "# edited elsewhere\n")
    res = mgr(env).apply_env(base, "# mine\n")
    assert not res.ok and "changed on the Firewalla" in res.message
    assert "edited elsewhere" in fake.env_file.read_text()
    assert not list(fake.env_file.parent.glob("blocklists.env.*"))


def test_apply_env_prunes_old_backups(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists(LIST_ENV_BACKUPS="2")
    for i in range(1, 5):
        (fake.env_file.parent / f"blocklists.env.bak.{1_700_000_000 + i}").write_text("old")
    assert mgr(env).apply_env(_sha(fake.env_file), "# new\n").ok
    left = sorted(p.name for p in fake.env_file.parent.glob("blocklists.env.bak.*"))
    assert left == ["blocklists.env.bak.1700000004", "blocklists.env.bak.1800000000"]


def test_update_command_is_strict() -> None:
    from blocktop import config  # noqa: PLC0415

    cfg = config.load({"FW_HOST": "h", "FW_SSH_KEY": "/nonexistent"}, require_ssh=False)
    m = listmgr.ListManager(cfg, Remote(cfg, local_prefix()))
    assert m.update_command() == f"sudo -n {cfg.list_script} --progress"
    assert m.update_command(dry_run=True, force=True, only=["a", "b.c"]) == (
        f"sudo -n {cfg.list_script} --dry-run --force --only a,b.c --progress"
    )
    with pytest.raises(listmgr.ListMgrError):
        m.update_command(only=["a;rm -rf /"])


def test_run_update_streams_events_and_log(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    events: list[dict] = []
    log: list[str] = []
    rc, _ = mgr(env).run_update(events.append, log.append, only=["hagezi_pro"])
    assert rc == 0 and log == ["downloading hagezi_pro"]
    assert [e["phase"] for e in events] == ["lock", "fetch", "fetch", "plan", "done"]
    assert fake.calls() == ["--only hagezi_pro --progress"]


def test_status_tolerates_newer_script_fields() -> None:
    """A later 3.x script that adds fields (same schema) still parses; missing ones default."""
    d = json.loads((FIX / "status.json").read_text())
    d["version"] = "3.9.1"
    d["brand_new"] = {"x": [1, 2]}
    d["lists"][0]["extra"] = "ignored"
    del d["stale_days"]
    st = listmgr.parse_status(json.dumps(d))
    assert st.version == "3.9.1" and st.stale_days == 8 and st.lists[0].name == "hagezi_pro"
    d["schema"] = 2
    with pytest.raises(listmgr.ListMgrError, match="newer than this blocktop"):
        listmgr.parse_status(json.dumps(d))
