"""Several Firewallas: configuration, separate data, CLI, UI, API, metrics and alerts."""

from __future__ import annotations

import http.server
import json
import threading
import time
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from textual.widgets import DataTable
from textual.widgets._footer import FooterKey

from blocktop import alerts, api, cli, metrics, startup, store
from blocktop.attribute import NoopAttributor
from blocktop.config import MAX_FIREWALLAS, PER_FIREWALLA, Config, ConfigError, load
from blocktop.pull import Puller
from blocktop.remote import Remote, local_prefix
from blocktop.ui.app import BlocktopApp, LiveScreen, header_text
from blocktop.ui.data import Reader
from tests.conftest import Env, _write_fake_unbound, block_line
from tests.test_config import base


def two(make_env, tmp_path: Path, **overrides: str) -> tuple[Env, Config]:  # type: ignore[no-untyped-def]
    """Two fake Firewallas, "Home" and "Office", and the second one's configuration."""
    fw2 = tmp_path / "fw2"
    (fw2 / "blocktop").mkdir(parents=True)
    (fw2 / "unbound_local").mkdir()
    settings = {
        "DAYS_KEEP_DATA": "7",
        "FW_NAME": "Home",
        "FW2_HOST": "192.168.2.1",
        "FW2_NAME": "Office",
        "FW2_LOG_DIR": str(fw2 / "blocktop"),
        "FW2_UNBOUND_DIR": str(fw2 / "unbound"),
        "FW2_LIST_DIR": str(fw2 / "unbound_local"),
    }
    env = make_env(**(settings | overrides))
    office = env.cfg.others[0]
    _write_fake_unbound(fw2 / "unbound", fw2 / "blocktop", office.fw_log_name)
    (fw2 / "blocktop" / office.fw_log_name).touch()
    env.clock.now = int(time.time())
    return env, office


def pull(cfg: Config, clock, domain: str, times: int = 1) -> None:  # type: ignore[no-untyped-def]
    """Log ``times`` blocks of ``domain`` on that Firewalla and pull them, as its daemon does."""
    now = int(clock())
    with Path(cfg.remote_log_path).open("a", encoding="utf-8") as fh:
        for i in range(times):
            fh.write(block_line(now - 60 - 5 * i, domain))
    conn = store.connect_rw(cfg.db_path)
    Puller(cfg, conn, Remote(cfg, local_prefix()), NoopAttributor(), clock=clock).pull()
    store.meta_set(conn, status="ok", last_success=now, last_attempt=now)
    conn.close()


# ------------------------------------------------------------------ configuration


def test_one_firewalla_stays_as_it_was(tmp_path: Path) -> None:
    cfg = load(base(tmp_path) | {"FW2_HOST": ""})  # an empty value is an unset one
    assert (cfg.firewallas, cfg.several, cfg.fw_number) == ((cfg,), False, 1)
    assert cfg.db_path == Path("/data/db/blocktop.db") and cfg.log_dir == Path("/data/logs")
    assert list(cli._commands_for(cfg, True)) == ["daemon", "web"]
    assert cli._commands_for(cfg, False)["daemon"][-1] == "daemon"


def test_second_one_inherits_and_overrides(tmp_path: Path) -> None:
    names = tmp_path / "names"
    names.write_text("aa:bb:cc:dd:ee:01=shared")
    cfg = load(
        base(tmp_path)
        | {
            "FW_USER": "admin",
            "FW_NAME": "Home",
            "CLIENTS": "on",
            "CLIENT_NAMES_FILE": str(names),
            "TOP_N": "30",
            "FW2_HOST": "192.168.2.1",
            "FW2_PORT": "2222",
            "FW2_CLIENT_NAMES": "aa:bb:cc:dd:ee:02=office",
            "FW4_HOST": "192.168.4.1",
            "FW4_CLIENTS": "off",
        }
    )
    second, fourth = cfg.others
    assert [c.fw_number for c in cfg.firewallas] == [1, 2, 4]
    assert [c.fw_name for c in cfg.firewallas] == ["Home", "Firewalla 2", "Firewalla 4"]
    assert (second.fw_host, second.fw_port, second.fw_user) == ("192.168.2.1", 2222, "admin")
    assert (second.top_n, second.fw_ssh_key) == (30, cfg.fw_ssh_key)
    assert (cfg.fw_port, fourth.fw_port) == (22, 22)
    assert (cfg.clients_enabled, second.clients_enabled, fourth.clients_enabled) == (1, 1, 0)
    # a plain value of its own wins over the inherited file
    assert dict(second.client_names) == {"aa:bb:cc:dd:ee:02": "office"}
    assert dict(fourth.client_names) == {"aa:bb:cc:dd:ee:01": "shared"}


def test_nothing_on_disk_is_shared(tmp_path: Path) -> None:
    cfg = load(base(tmp_path) | {"FW2_HOST": "192.168.2.1", "FW3_HOST": "192.168.3.1"})
    assert cfg.others[0].db_path == Path("/data/db/fw2/blocktop.db")
    assert cfg.others[0].log_dir == Path("/data/logs/fw2")
    for path in ("db_path", "log_dir", "run_dir", "lock_path", "health_path", "export_dir"):
        assert len({getattr(c, path) for c in cfg.firewallas}) == 3, path


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"FW2_NAME": "Office"}, "FW2_HOST: required"),
        ({"FW2_HOST": "192.168.2.1", "FW2_PORT": "x"}, "FW2_PORT: must be an integer"),
        ({"FW2_HOST": "192.168.2.1", "FW2_CLIENTS": "x"}, "FW2_CLIENTS: must be on or off"),
        ({"FW2_HOST": "192.168.2.1", "FW2_NAME_FILE": "/none"}, "FW2_NAME_FILE: cannot read"),
        ({"FW2_HOST": "192.168.2.1", "FW2_SSH_KEY": "/none"}, "FW2_SSH_KEY: file not readable"),
        ({"FW2_HOST": "192.168.1.1"}, "FW2_HOST: the same as Firewalla 1"),
        ({"FW2_HOST": "192.168.2.1", "FW2_NAME": "firewalla"}, "FW2_NAME: the same as"),
        ({"FW2_HOST": "192.168.2.1", "FW2_DAYS_KEEP_DATA": "3"}, "FW2_DAYS_KEEP_DATA: not a"),
        ({"FW2_HOST": "192.168.2.1", "FW2_HSOT": "x"}, "FW2_HSOT: not a setting"),
        ({"FW1_HOST": "192.168.2.1"}, "FW1_HOST: the first Firewalla is FW_"),
        ({"FW10_HOST": "192.168.2.1"}, "FW10_HOST: the first Firewalla is FW_"),
        (
            {"CLIENTS": "on", "NOTIFY_CLIENTS": "on", "FW2_HOST": "fw2", "FW2_CLIENTS": "off"},
            "FW2_NOTIFY_CLIENTS: needs CLIENTS=on",
        ),
    ],
)
def test_mistakes_are_named_as_configured(
    tmp_path: Path, extra: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError) as exc:
        load(base(tmp_path) | extra)
    assert str(exc.value).count("\n  - ") == 1  # just this one
    assert message in str(exc.value)


def test_inherited_mistake_is_reported_once(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load(base(tmp_path) | {"FW_PORT": "x", "TOP_N": "x", "FW2_HOST": "192.168.2.1"})
    assert str(exc.value).count("\n  - ") == 2


def test_missing_host_is_an_error_for_the_ui_too(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="FW2_HOST: required"):
        load({"FW2_NAME": "Office"}, require_ssh=False)


def test_docs_list_every_setting_a_firewalla_can_have() -> None:
    docs = (Path(__file__).parents[1] / "docs" / "CONFIG.md").read_text(encoding="utf-8")
    section = docs.split("## Several Firewallas", 1)[1].split("\n## ", 1)[0]
    for name in PER_FIREWALLA:
        assert f"`FW2_{name.removeprefix('FW_')}`" in section, name
    assert f"FW{MAX_FIREWALLAS}_HOST" in section


def test_startup_summary_shows_what_differs(tmp_path: Path) -> None:
    cfg = load(base(tmp_path) | {"FW2_HOST": "192.168.2.1", "FW2_NAME": "Office"})
    lines = startup.summary_lines(cfg)
    at = next(i for i, line in enumerate(lines) if line.startswith("Firewalla 2: Office"))
    assert lines[at + 1 : at + 3] == ["  * FW2_HOST=192.168.2.1", "  * FW2_NAME=Office"]


# ------------------------------------------------------------------ CLI


def test_a_daemon_each(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load(base(tmp_path) | {"FW2_HOST": "192.168.2.1", "FW2_NAME": "Office"})
    commands = cli._commands_for(cfg, True)
    assert [c[3:] for c in commands.values()] == [
        ["daemon", "--fw", "1"],
        ["daemon", "--fw", "2"],
        ["web"],
    ]
    ran: list[object] = []
    monkeypatch.setattr(cli, "_load", lambda require_ssh: cfg)
    monkeypatch.setattr(cli, "_logging", lambda *_: None)
    monkeypatch.setattr("blocktop.daemon.main", lambda c: ran.append(c.fw_name) or 0)
    monkeypatch.setattr(cli, "_supervise", lambda *, web: ran.append(web) or 0)
    assert cli.main(["daemon", "--fw", "2"]) == 0
    assert cli.main(["daemon"]) == 0  # both, without the web UI
    assert ran == ["Office", False]
    with pytest.raises(SystemExit):
        cli.main(["daemon", "--fw", "3"])


@pytest.mark.parametrize("args", [["daemon", "--fw"], ["--fw", "x"], ["web", "--fw", "1"]])
def test_bad_fw_argument(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(args) == 2
    assert "--fw N" in capsys.readouterr().err


def test_unhealthy_if_one_daemon_is(make_env, tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    monkeypatch.setattr(cli, "_load", lambda require_ssh: env.cfg)
    for cfg in env.cfg.firewallas:
        cfg.health_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.health_path.touch()
    assert cli._healthcheck() == 0
    office.health_path.unlink()
    assert cli._healthcheck() == 1
    assert "Office" in capsys.readouterr().err


def test_reimport_and_forget_cover_all_or_one(make_env, tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    pull(env.cfg, env.clock, "home.example.com")
    pull(office, env.clock, "office.example.net")
    monkeypatch.setattr(cli, "_load", lambda require_ssh: env.cfg)
    assert cli.main(["reimport", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Home:" in out and "Office:" in out
    assert cli.main(["forget-clients", "--fw", "2"]) == 0
    out = capsys.readouterr().out
    assert "Home:" not in out and "Office:" in out


# ------------------------------------------------------------------ data, UI, API


def test_blocks_stay_apart(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    pull(env.cfg, env.clock, "home.example.com", 2)
    pull(office, env.clock, "office.example.net")
    for cfg, domain, n in ((env.cfg, "home.example.com", 2), (office, "office.example.net", 1)):
        assert Reader(cfg).top(0, "domain", "") == [(domain, n)]
        assert len(list(cfg.log_dir.glob("blocks-*.log"))) == 1


async def test_w_switches_and_keeps_the_view(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    pull(env.cfg, env.clock, "home.example.com")
    pull(office, env.clock, "office.example.net")
    app = BlocktopApp(env.cfg)

    def shown() -> str:
        table = app.query_one("#t-1h", DataTable)
        return str(table.get_row_at(0)[1])

    async with app.run_test(size=(200, 40)) as pilot:
        await pilot.pause()
        assert "home.example.com" not in shown() and "example.com" in shown()
        assert "next_firewalla" in {k.action for k in app.screen.query(FooterKey)}
        await pilot.press("g")
        await pilot.press("r")  # a pull that is still pending for the first one
        assert app._bt_pull_timer is not None
        await pilot.press("w")
        await pilot.pause()
        assert app.cfg is office and "office.example.net" in shown()  # still the flat list
        assert app._bt_pull_timer is None
        await pilot.press("r")  # not held back by the pull requested for the other one
        assert app._bt_pull_timer is not None
        assert store.claim_pull_requests(store.connect_rw(office.db_path), 1) == "manual"

        await pilot.press("L")
        await pilot.pause()
        await pilot.press("w")  # the live window has its own reader: no switch underneath
        await pilot.pause()
        assert isinstance(app.screen, LiveScreen) and app.cfg is office
        await pilot.press("escape")
        await pilot.pause()

        for view in "234567":
            await pilot.press(view)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("w")
            await pilot.pause()
        assert app.cfg is office and app.view == "hours"


async def test_no_w_with_one(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env(DAYS_KEEP_DATA="7")
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(200, 40)) as pilot:
        await pilot.pause()
        assert "next_firewalla" not in {k.action for k in app.screen.query(FooterKey)}
        reader = app.reader
        await pilot.press("w")
        assert app.reader is reader


async def test_list_job_of_the_other_one_is_still_reported(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env, _office = two(make_env, tmp_path, LIST_MANAGE="on")
    for cfg in env.cfg.firewallas:
        store.connect_rw(cfg.db_path).close()
    app = BlocktopApp(env.cfg)
    notes: list[str] = []
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.notify = lambda message, **_: notes.append(str(message))  # type: ignore[method-assign,assignment]
        app.lm_allow("a.example.com", True)
        await pilot.press("w")
        app.lm_allow("b.example.com", True)  # job 1 there as well
        assert list(app._lm_jobs) == [(1, 1), (2, 1)]
        for cfg in env.cfg.firewallas:
            conn = store.connect_rw(cfg.db_path)
            conn.execute("UPDATE manage_jobs SET state='done', result='{\"message\": \"ok\"}'")
            conn.close()
        app._lm_poll()
    assert notes == ["Home: allow a.example.com: ok", "allow b.example.com: ok"]
    assert not app._lm_jobs


def test_header_names_another_one_only_if_something_is_wrong(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    pull(env.cfg, env.clock, "home.example.com")
    pull(office, env.clock, "office.example.net")
    home, other = Reader(env.cfg), Reader(office)
    assert "Office" not in header_text(home, others=[other]).plain
    conn = store.connect_rw(office.db_path)
    store.meta_set(conn, status="failed")
    assert "⚠ Office: failed" in header_text(home, others=[other]).plain
    store.meta_set(conn, status="ok", last_success=1)
    assert "⚠ Office: STALE" in header_text(home, others=[other]).plain
    assert "Home (192.168.1.1)" in header_text(home, others=[other]).plain


async def test_api_and_metrics(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    env, office = two(make_env, tmp_path)
    pull(env.cfg, env.clock, "home.example.com", 2)
    pull(office, env.clock, "office.example.net")
    app = web.Application()
    api.add_routes(app, env.cfg)
    metrics.add_routes(app, env.cfg)
    async with TestClient(TestServer(app)) as client:
        first = await (await client.get("/api/summary")).json()
        assert (first["firewalla"], first["blocked_1h"]) == ("Home", 2)
        assert [(f["fw"], f["name"], f["status"]) for f in first["firewallas"]] == [
            (1, "Home", "ok"),
            (2, "Office", "ok"),
        ]
        second = await (await client.get("/api/summary?fw=2&top=1")).json()
        assert (second["firewalla"], second["blocked_1h"]) == ("Office", 1)
        assert second["windows"][0]["top"] == [{"name": "office.example.net", "count": 1}]
        assert (await client.get("/api/summary?fw=3")).status == 400
        text = await (await client.get("/metrics")).text()
    assert 'blocktop_blocks{window="1h",firewalla="Home"} 2' in text
    assert 'blocktop_blocks{window="1h",firewalla="Office"} 1' in text
    names = [line.split()[2] for line in text.splitlines() if line.startswith("# TYPE")]
    assert len(names) == len(set(names))  # a family may appear only once


@pytest.mark.parametrize("several", [True, False])
def test_alerts_name_the_firewalla(make_env, tmp_path, several: bool) -> None:  # type: ignore[no-untyped-def]
    got: list[dict[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    notify = {"NOTIFY_URL": f"http://127.0.0.1:{server.server_port}/x", "NOTIFY_KIND": "webhook"}
    cfg = two(make_env, tmp_path, **notify)[1] if several else make_env(**notify).cfg
    try:
        alerts.http_sender(cfg)(alerts.Alert("stale", "blocktop: no successful pull", "m"), False)
    finally:
        server.shutdown()
        server.server_close()
    want = "blocktop (Office): no successful pull" if several else "blocktop: no successful pull"
    assert got[0]["title"] == want
    assert got[0].get("firewalla") == ("Office" if several else None)
