"""Job queue + worker: edits, URL checks, update runs, snapshot, web gate."""

from __future__ import annotations

import json

from blocktop import listmgr, manage, store
from blocktop.remote import Remote, local_prefix


def worker(env):  # type: ignore[no-untyped-def]
    conn = env.conn()
    mgr = listmgr.ListManager(env.cfg, Remote(env.cfg, local_prefix()), clock=lambda: 1_800_000_000)
    return manage.ManageWorker(env.cfg, conn, mgr, clock=lambda: 1_800_000_000), conn


def enqueue(conn, kind, params=None, detail="", source="tui"):  # type: ignore[no-untyped-def]
    return store.job_enqueue(
        conn, kind, json.dumps(params or {}), detail, source=source, now=1_800_000_000
    )


def result(conn, job_id):  # type: ignore[no-untyped-def]
    job = store.job_get(conn, job_id)
    assert job is not None
    return job, json.loads(job.result)


def test_update_jobs_coalesce(make_env) -> None:  # type: ignore[no-untyped-def]
    conn = make_env().conn()
    first = enqueue(conn, "update")
    assert first is not None and enqueue(conn, "update") is None
    assert enqueue(conn, "refresh") is not None  # other kinds are not coalesced


def test_snapshot_lands_in_meta(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    assert w.step()  # nothing queued, snapshot due
    status = json.loads(store.meta_get(conn, "lm_status") or "{}")
    assert status["version"] == "3.2.0" and status["lists"][0]["name"] == "hagezi_pro"
    assert [ln["kind"] for ln in json.loads(store.meta_get(conn, "lm_env") or "[]")][2] == "list"
    assert store.meta_get(conn, "lm_error") is None
    assert not w.step()  # next snapshot is 5 minutes away


def test_snapshot_failure_is_reported(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    fake.script.unlink()
    w, conn = worker(env)
    w.step()
    assert "lm_status" not in store.meta_all(conn)
    assert store.meta_get(conn, "lm_error")


def test_edit_job_changes_the_file_and_wipes_params(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    url = "https://example.com/n.txt?token=SECRET"
    jid = enqueue(
        conn,
        "edit",
        {"op": "add", "name": "n1", "url": url},
        manage.describe_edit({"op": "add", "name": "n1", "url": url}),
    )
    assert w.step()
    job, res = result(conn, jid)
    assert job.state == "done" and res["changed"] is True
    assert "n1|" + url + "|n1.conf" in fake.env_file.read_text()
    # The secret is not kept anywhere in the database after the job ended.
    assert job.params == "{}" and "SECRET" not in job.detail and "SECRET" not in job.result
    assert job.detail == "add n1 https://example.com/n.txt?…"


def test_edit_job_toggle_move_delete_and_noop(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    for params in (
        {"op": "toggle", "name": "oisd_big", "enabled": False},
        {"op": "move", "name": "oisd_big", "step": -1},
        {"op": "delete", "name": "hagezi_pro"},
    ):
        enqueue(conn, "edit", params)
        w.step()
    text = fake.env_file.read_text()
    assert "# oisd_big|" in text and "hagezi_pro" not in text
    jid = enqueue(conn, "edit", {"op": "toggle", "name": "oisd_big", "enabled": False})
    w.step()
    assert result(conn, jid)[1] == {"changed": False, "message": "nothing to change"}


def test_edit_job_errors_are_results_not_crashes(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    before = fake.env_file.read_text()
    w, conn = worker(env)
    jid = enqueue(conn, "edit", {"op": "delete", "name": "nope"})
    w.step()
    job, res = result(conn, jid)
    assert job.state == "failed" and "unknown list" in res["error"]
    jid = enqueue(conn, "edit", {"op": "add", "name": "x y", "url": "https://e.com/a"})
    w.step()
    assert store.job_get(conn, jid).state == "failed"  # type: ignore[union-attr]
    assert fake.env_file.read_text() == before


def test_check_url_job_masks_the_url(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    jid = enqueue(conn, "check_url", {"url": "https://example.com/a.txt?key=SECRET"})
    w.step()
    job, res = result(conn, jid)
    assert job.state == "done" and res["ok"] and res["domains"] == 300
    assert "SECRET" not in job.result
    jid = enqueue(conn, "check_url", {"url": "https://example.com/page.html"})
    w.step()
    job, res = result(conn, jid)
    assert job.state == "failed" and res["html"]


def test_update_job_records_progress_and_requests_a_pull(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    jid = enqueue(conn, "update", {"only": ["hagezi_pro"], "force": True}, "update hagezi_pro")
    w.step()
    job, res = result(conn, jid)
    assert job.state == "done" and res["outcome"] == "updated" and res["exit"] == 0
    assert fake.calls()[0] == "--force --only hagezi_pro --progress"
    events = store.job_events(conn, jid)
    assert [e[2] for e in events] == [
        "progress",
        "progress",
        "log",
        "progress",
        "progress",
        "progress",
    ]
    assert json.loads(events[1][3])["list"] == "hagezi_pro"
    assert conn.execute("SELECT COUNT(*) FROM pull_requests WHERE claimed IS NULL").fetchone()[0]
    assert "lm_status" in store.meta_all(conn)


def test_update_exit_2_is_done_but_partial(fake_lists, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    monkeypatch.setenv("FAKE_RC", "2")
    w, conn = worker(env)
    jid = enqueue(conn, "update")
    w.step()
    job, res = result(conn, jid)
    assert job.state == "done" and res["exit"] == 2


def test_web_jobs_need_list_manage_web(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    jid = enqueue(conn, "update", source="web")
    w.step()
    job, res = result(conn, jid)
    assert job.state == "failed" and "LIST_MANAGE_WEB" in res["error"]
    assert not fake.calls()


def test_web_jobs_run_when_enabled(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists(LIST_MANAGE_WEB="on")
    w, conn = worker(env)
    jid = enqueue(conn, "update", source="web")
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]


def test_restart_fails_a_cut_off_job(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    conn = env.conn()
    jid = enqueue(conn, "update")
    store.job_claim(conn, 1_800_000_001)  # "running" when the daemon died
    w, _ = worker(env)
    assert w and "interrupted" in result(conn, jid)[1]["error"]


def test_old_jobs_are_pruned(make_env) -> None:  # type: ignore[no-untyped-def]
    conn = make_env().conn()
    jid = enqueue(conn, "refresh")
    store.job_event(conn, jid, 1, "log", "x")
    store.job_finish(conn, jid, 1_800_000_001, True, "{}")
    assert store.job_prune(conn, 1_800_000_000 + 31 * 86400) == 1
    assert store.job_events(conn, jid) == []


def test_daemon_runs_queued_jobs_in_its_worker_thread(fake_lists) -> None:  # type: ignore[no-untyped-def]
    import threading  # noqa: PLC0415
    import time  # noqa: PLC0415

    from blocktop.daemon import Daemon  # noqa: PLC0415

    env, _ = fake_lists()
    conn = env.conn()
    d = Daemon(env.cfg, conn, env.puller(conn), clock=time.time, stop=threading.Event())
    thread = d._start_manage()
    try:
        jid = store.job_enqueue(
            conn, "update", "{}", "update all", source="tui", now=int(time.time())
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            job = store.job_get(conn, jid)
            if job and job.state in ("done", "failed"):
                break
            time.sleep(0.1)
        assert job is not None and job.state == "done", job
        assert any(e[2] == "progress" for e in store.job_events(conn, jid))
    finally:
        d.stop.set()
        thread.join(5)


def test_stream_times_out_and_kills(make_env) -> None:  # type: ignore[no-untyped-def]
    import pytest  # noqa: PLC0415

    from blocktop.remote import RemoteError  # noqa: PLC0415

    env = make_env()
    remote = Remote(env.cfg, local_prefix())
    seen: list[str] = []
    with pytest.raises(RemoteError, match="timeout"):
        remote.stream("echo first; sleep 30", 1.0, lambda t, _e: seen.append(t))
    assert seen == ["first"]


def test_stream_callback_error_kills_the_process(make_env, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import pytest  # noqa: PLC0415

    env = make_env()
    remote = Remote(env.cfg, local_prefix())
    marker = tmp_path / "survived"

    def boom(_t: str, _e: bool) -> None:
        raise ValueError("db gone")

    with pytest.raises(ValueError, match="db gone"):
        remote.stream(f"echo x; sleep 2; touch {marker}", 10.0, boom)
    import time  # noqa: PLC0415

    time.sleep(2.5)
    assert not marker.exists()


def test_stream_returns_exit_code_and_stderr_tail(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    remote = Remote(env.cfg, local_prefix())
    rc, err = remote.stream("echo out; echo oops >&2; exit 2", 10.0, lambda *_: None)
    assert (rc, err) == (2, "oops")


def test_dirty_flag_follows_edits_and_full_updates(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    enqueue(conn, "edit", {"op": "toggle", "name": "oisd_big", "enabled": False})
    w.step()
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update", {"only": ["hagezi_pro"]})
    w.step()
    assert store.meta_get(conn, "lm_dirty")  # a partial run does not apply every edit
    enqueue(conn, "update", {"dry_run": True})
    w.step()
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update", {})
    w.step()
    assert store.meta_get(conn, "lm_dirty") is None


def test_schedule_job_sets_and_removes_the_scripts_cron(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    jid = enqueue(conn, "schedule", {"cron": "5 3 * * 0"}, "schedule 5 3 * * 0")
    w.step()
    job, res = result(conn, jid)
    assert job.state == "done" and "every Sunday at 03:05" in res["message"]
    assert fake.calls()[0] == "--install-cron 5 3 * * 0"
    jid = enqueue(conn, "schedule", {}, "schedule off")
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]
    assert "--remove-cron" in fake.calls()


def test_schedule_job_rejects_a_bad_expression_without_calling_the_script(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    jid = enqueue(conn, "schedule", {"cron": "* * * * *"})
    w.step()
    job, res = result(conn, jid)
    assert job.state == "failed" and "minute" in res["error"]
    assert not fake.calls()


def test_allow_job_adds_once_and_removes(fake_lists, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow_file = tmp_path / "fw" / "00-allow.conf"
    env, _ = fake_lists(ALLOW_FILE=str(allow_file))
    w, conn = worker(env)
    for _ in range(2):  # idempotent
        jid = enqueue(conn, "allow", {"domain": "Ads.Example.com", "allowed": True})
        w.step()
        job, res = result(conn, jid)
        assert job.state == "done" and "saved to ALLOW_FILE" in res["message"]
    text = allow_file.read_text()
    assert text.count('local-zone: "ads.example.com." transparent') == 1
    assert text.startswith("server:")
    assert conn.execute("SELECT COUNT(*) FROM pull_requests WHERE claimed IS NULL").fetchone()[0]
    jid = enqueue(conn, "allow", {"domain": "ads.example.com", "allowed": False})
    w.step()
    assert store.job_get(conn, jid).state == "done"  # type: ignore[union-attr]
    assert "ads.example.com" not in allow_file.read_text()


def test_allow_job_refuses_unsafe_names(fake_lists, tmp_path) -> None:  # type: ignore[no-untyped-def]
    allow_file = tmp_path / "fw" / "00-allow.conf"
    env, _ = fake_lists(ALLOW_FILE=str(allow_file))
    w, conn = worker(env)
    for bad in ("x.com; touch /tmp/pwned", "a b.com", "$(id).com", ""):
        jid = enqueue(conn, "allow", {"domain": bad, "allowed": True})
        w.step()
        assert store.job_get(conn, jid).state == "failed"  # type: ignore[union-attr]
    assert not allow_file.exists()


def test_allow_and_schedule_jobs_are_gated_for_the_web(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    w, conn = worker(env)
    for kind, params in (("allow", {"domain": "a.com", "allowed": True}), ("schedule", {})):
        jid = enqueue(conn, kind, params, source="web")
        w.step()
        assert "LIST_MANAGE_WEB" in result(conn, jid)[1]["error"]
    assert not fake.calls()


def _toggle(w, conn, enabled: bool) -> None:  # type: ignore[no-untyped-def]
    enqueue(conn, "edit", {"op": "toggle", "name": "oisd_big", "enabled": enabled})
    w.step()


def test_edit_and_its_undo_leave_nothing_pending(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    enqueue(conn, "update")
    w.step()  # a full update: the live file is now known
    _toggle(w, conn, False)
    assert store.meta_get(conn, "lm_dirty")
    _toggle(w, conn, True)
    assert not store.meta_get(conn, "lm_dirty")  # back to what was applied


def test_single_list_update_does_not_clear_pending_edits(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    enqueue(conn, "update")
    w.step()
    _toggle(w, conn, False)
    enqueue(conn, "update", {"only": ["hagezi_pro"]})
    w.step()
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update")
    w.step()
    assert not store.meta_get(conn, "lm_dirty")


def test_first_edit_when_clean_records_the_baseline(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)  # no update has run since install: nothing pending, no baseline
    _toggle(w, conn, False)
    assert store.meta_get(conn, "lm_dirty")
    _toggle(w, conn, True)
    assert not store.meta_get(conn, "lm_dirty")


def test_pending_from_before_the_baseline_stays_until_a_full_update(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    store.meta_set(conn, lm_dirty=1)  # left by an older version: baseline unknown
    _toggle(w, conn, False)
    _toggle(w, conn, True)
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update")
    w.step()
    assert not store.meta_get(conn, "lm_dirty")


def test_single_update_of_the_only_edited_list_clears_the_pending_flag(fake_lists) -> None:  # type: ignore[no-untyped-def]
    """Add a list, press s on it: the edit is applied, so the 'not applied' banner must go."""
    env, _ = fake_lists()
    w, conn = worker(env)
    enqueue(conn, "update")
    w.step()
    enqueue(conn, "edit", {"op": "toggle", "name": "hagezi_pro", "enabled": False})
    w.step()
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update", {"only": ["hagezi_pro"]})
    w.step()
    assert store.meta_get(conn, "lm_dirty") is None
    assert store.meta_get(conn, "lm_dirty_names") is None


def test_single_update_keeps_the_flag_while_another_list_has_a_pending_edit(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, _ = fake_lists()
    w, conn = worker(env)
    enqueue(conn, "update")
    w.step()
    enqueue(conn, "edit", {"op": "toggle", "name": "hagezi_pro", "enabled": False})
    w.step()
    enqueue(conn, "edit", {"op": "toggle", "name": "oisd_big", "enabled": False})
    w.step()
    enqueue(conn, "update", {"only": ["hagezi_pro"]})
    w.step()
    assert store.meta_get(conn, "lm_dirty")
    enqueue(conn, "update")
    w.step()
    assert store.meta_get(conn, "lm_dirty") is None
