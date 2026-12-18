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
    status = json.loads(store.meta_get(conn, "list_status") or "{}")
    assert status["version"] == "3.2.0" and status["lists"][0]["name"] == "hagezi_pro"
    assert [ln["kind"] for ln in json.loads(store.meta_get(conn, "list_env") or "[]")][2] == "list"
    assert store.meta_get(conn, "list_error") is None
    assert not w.step()  # next snapshot is 5 minutes away


def test_snapshot_failure_is_reported(fake_lists) -> None:  # type: ignore[no-untyped-def]
    env, fake = fake_lists()
    fake.script.unlink()
    w, conn = worker(env)
    w.step()
    assert "list_status" not in store.meta_all(conn)
    assert store.meta_get(conn, "list_error")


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
    assert [e[2] for e in events] == ["progress", "progress", "log", "progress", "progress"]
    assert json.loads(events[1][3])["list"] == "hagezi_pro"
    assert conn.execute("SELECT COUNT(*) FROM pull_requests WHERE claimed IS NULL").fetchone()[0]
    assert "list_status" in store.meta_all(conn)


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
