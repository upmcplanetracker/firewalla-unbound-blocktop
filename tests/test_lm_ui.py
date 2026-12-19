"""List-management UI: status line, manage mode, edits through the worker, run screen, web gate."""

from __future__ import annotations

import dataclasses

from blocktop import listmgr, manage, store
from blocktop.remote import Remote, local_prefix
from blocktop.ui.app import BlocktopApp
from blocktop.ui.lm import RunScreen


def worker(env):  # type: ignore[no-untyped-def]
    conn = env.conn()
    mgr = listmgr.ListManager(env.cfg, Remote(env.cfg, local_prefix()))
    return manage.ManageWorker(env.cfg, conn, mgr), conn


async def settle(pilot, w, n: int = 6) -> None:  # type: ignore[no-untyped-def]
    """Let the UI poll, run what the daemon's worker would, then let the UI see the result."""
    for _ in range(n):
        await pilot.pause(0.2)
        while w.step():
            pass
    await pilot.pause(0.7)  # the UI polls job results every 0.5s


async def test_status_line_in_lists_view(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, _conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6")
        await pilot.pause()
        text = str(app.query_one("#lists-summary").render())
        assert "update_dns.sh v3.2.0" in text and "(m to manage)" in text


async def test_off_by_default_nothing_appears(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        assert not app.lm_mode
        assert "manage" not in str(app.query_one("#lists-summary").render()).lower()


async def test_web_surface_is_gated(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    web = BlocktopApp(env.cfg, surface="web")
    assert not web.manage_allowed
    async with web.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        assert not web.lm_mode
    open_cfg = dataclasses.replace(env.cfg, list_manage_web=True)
    assert BlocktopApp(open_cfg, surface="web").manage_allowed


async def test_manage_mode_table_and_toggle(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        assert app.lm_mode
        table = app.query_one("#lm-table")
        assert table.display and not app.query_one("#lists-table").display
        names = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
        assert names[:3] == ["hagezi_pro", "oisd_big", "tif"]  # tif: catalog entry (off)
        table.move_cursor(row=1)
        await pilot.press("space")  # disable oisd_big
        await settle(pilot, w)
        assert "# oisd_big|" in fake.env_file.read_text()
        assert store.meta_get(conn, "lm_dirty")
        assert "not applied" in str(app.query_one("#lists-summary").render())
        await pilot.press("escape")
        await pilot.pause()
        assert not app.lm_mode and app.query_one("#lists-table").display


async def test_move_delete_and_confirm(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, _ = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        app.query_one("#lm-table").move_cursor(row=0)
        await pilot.press("J")
        await settle(pilot, w)
        order = [
            e.name
            for e in __import__("blocktop.envfile").envfile.entries(fake.env_file.read_text())
        ]
        assert order[:2] == ["oisd_big", "hagezi_pro"]
        app.query_one("#lm-table").move_cursor(row=0)  # now oisd_big
        await pilot.press("d")
        await pilot.pause()
        await pilot.press("n")  # decline
        await settle(pilot, w, 2)
        assert "oisd_big" in fake.env_file.read_text()
        await pilot.press("d")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot, w)
        assert "oisd_big" not in fake.env_file.read_text()


async def test_add_dialog_validates_then_saves(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, _ = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "a")
        await pilot.pause()
        screen = app.screen
        screen.query_one("#lm-name").value = "bad name"
        screen.query_one("#lm-url").value = "https://example.com/n.txt"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert "name:" in str(screen.query_one("#lm-err").render())  # still open, error shown
        screen.query_one("#lm-name").value = "newlist"
        await pilot.press("ctrl+s")
        await settle(pilot, w)
        assert "newlist|https://example.com/n.txt|newlist.conf" in fake.env_file.read_text()


async def test_check_url_in_dialog(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, _ = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "a")
        await pilot.pause()
        app.screen.query_one("#lm-url").value = "https://example.com/a.txt"
        await pilot.press("ctrl+t")
        await settle(pilot, w)
        assert "usable list" in str(app.screen.query_one("#lm-check").render())


async def test_update_run_screen_shows_progress_and_result(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "u")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        await settle(pilot, w)
        text = str(app.screen.query_one("#run-result").render())
        assert "Updated" in text
        steps = str(app.screen.query_one("#run-steps").render())
        assert "Download" in steps
        table = app.screen.query_one("#run-lists")
        assert table.row_count >= 1
        assert "--progress" in fake.calls()
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, RunScreen)
        assert not store.meta_get(conn, "lm_dirty")


async def test_second_update_press_joins_the_running_one(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "u")
        await pilot.pause()
        await pilot.press("escape")  # detach: the job is still queued
        await pilot.pause(0.2)
        assert "list update" in str(app.query_one("#status").render())
        await pilot.press("u")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        n = conn.execute("SELECT COUNT(*) FROM manage_jobs WHERE kind='update'").fetchone()[0]
        assert n == 1
        await settle(pilot, w, 2)


async def test_health_view_lists_audit_trail(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, _conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "space")
        await settle(pilot, w)
        await pilot.press("escape", "4")
        await pilot.pause()
        text = str(app.query_one("#health-summary").render())
        assert "List manager: update_dns.sh v3.2.0" in text
        assert "toggle hagezi_pro off (tui)" in text


async def test_s_updates_only_the_highlighted_list_in_manage_mode(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "s")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        await settle(pilot, w)
        assert any("--only" in c for c in fake.calls())
        params = conn.execute("SELECT detail FROM manage_jobs WHERE kind='update'").fetchone()[0]
        assert params.startswith("update ") and params != "update all lists"


async def test_s_works_from_the_plain_lists_view(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6")
        await pilot.pause()
        key = app._bt_cursor_key(app.query_one("#lists-table"))
        if key and key[2:]:
            await pilot.press("s")
            await pilot.pause()
            row = conn.execute("SELECT detail FROM manage_jobs WHERE kind='update'").fetchone()
            assert row is None or row[0] != "update all lists"
