"""List-management UI: status line, manage mode, edits through the worker, run screen, web gate."""

from __future__ import annotations

import dataclasses

from textual.widgets import Footer, Input

from blocktop import listmgr, manage, store
from blocktop.remote import Remote, local_prefix
from blocktop.ui.app import BlocktopApp
from blocktop.ui.lm import RunScreen, ScheduleScreen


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


async def test_t_opens_the_schedule_dialog_and_queues_the_change(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "T")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleScreen)
        await pilot.press("ctrl+s")
        await settle(pilot, w)
        assert not isinstance(app.screen, ScheduleScreen)
        assert any(c.startswith("--install-cron") for c in fake.calls())
        row = conn.execute("SELECT detail FROM manage_jobs WHERE kind='schedule'").fetchone()
        assert row[0].startswith("schedule ")


async def test_schedule_dialog_rejects_a_bad_expression(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "T")
        await pilot.pause()
        app.screen.query_one("#lm-cron", Input).value = "* * * * *"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleScreen)
        assert conn.execute("SELECT COUNT(*) FROM manage_jobs").fetchone()[0] == 0


async def test_dry_run_shows_a_preview_and_a_applies_for_real(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "D")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        await settle(pilot, w)
        assert "Preview" in str(app.screen.query_one("#run-preview").render())
        assert any("--dry-run" in c for c in fake.calls())
        await pilot.press("A")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        await settle(pilot, w)
        kinds = conn.execute("SELECT params FROM manage_jobs WHERE kind='update' ORDER BY id")
        params = [r[0] for r in kinds.fetchall()]
        assert len(params) == 2 and "dry_run" not in params[1]


async def test_apply_is_not_offered_for_a_real_run(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, _conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m", "u")
        await pilot.pause()
        await settle(pilot, w)
        assert "Preview" not in str(app.screen.query_one("#run-preview").render())
        await pilot.press("A")
        await pilot.pause()
        assert isinstance(app.screen, RunScreen)
        assert (
            _conn.execute("SELECT COUNT(*) FROM manage_jobs WHERE kind='update'").fetchone()[0] == 1
        )


async def test_footer_is_not_rebuilt_while_an_update_runs(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A footer rebuild drops the lit toggles (Group, Pause) until the next tick: flashing."""
    env, _ = fake_lists()
    w, _conn = worker(env)
    w.snapshot()
    rebuilds: list[int] = []
    real = Footer.recompose

    async def counting(self) -> None:  # type: ignore[no-untyped-def]
        rebuilds.append(1)
        await real(self)

    monkeypatch.setattr(Footer, "recompose", counting)
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "g", "m", "s")  # a single-list update that stays queued
        await pilot.pause(1.5)
        rebuilds.clear()
        await pilot.pause(3)
        assert isinstance(app.screen, RunScreen) and not rebuilds


async def test_s_after_add_updates_the_highlighted_new_list(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """Add a list, highlight it, press s: --only must name that list (not the first row)."""
    env, fake = fake_lists()
    w, _conn = worker(env)
    w.snapshot()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("6", "m")
        await pilot.pause()
        app._lm_select_new = "hagezi_dyndns"  # what the add dialog sets
        app._lm_edit_job({"op": "add", "name": "hagezi_dyndns", "url": "https://example.com/d.txt"})
        await settle(pilot, w)
        table = app.query_one("#lm-table")
        assert app._bt_cursor_key(table) == "lm:hagezi_dyndns"  # the cursor follows the add
        for _ in range(3):  # refreshes rebuild the table: the cursor must stay on the new list
            app.refresh_data()
            await pilot.pause(0.3)
        assert app._bt_cursor_key(table) == "lm:hagezi_dyndns"
        await pilot.press("s")
        await pilot.pause()
        await settle(pilot, w)
        assert any("--only hagezi_dyndns " in c for c in fake.calls()), fake.calls()
