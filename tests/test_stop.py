"""Stopping and deleting queued or running videos."""

from sqlalchemy import func, select

from app.db import Assessment, ProcessingJob, VideoSession
from app.gemini.mock import MockEngine
from app.pipeline import cancel_job, run_job
from app.rubric import load_rubric
from app.storage import make_storage
from app.worker import claim_next
from tests.test_app_flow import app, csrf_of, fake_mp4, login, upload  # noqa: F401  (app is a fixture)

SECOND = "UP_BUSINESSFUNDAMENTALS_TR001_S002_20261105.mp4"


def _state(a):
    with a.state.sm() as db:
        return [(s.status, j.status) for s in db.scalars(select(VideoSession).order_by(VideoSession.id))
                for j in s.jobs]


def test_operator_stops_retries_and_deletes_own_queued_video(app):  # noqa: F811
    op = login(app, "operator")
    upload(op)
    token = {"csrf": csrf_of(op, "/sessions")}
    assert ">Stop</button>" in op.get("/sessions").text
    assert ">Delete</button>" in op.get("/sessions").text
    assert op.post("/sessions/1/stop", data=token).status_code == 303
    assert _state(app) == [("cancelled", "cancelled")] and claim_next(app.state.sm) is None
    page = op.get("/sessions").text
    assert "Stopped" in page and ">Retry</button>" in page
    op.post("/sessions/1/retry", data=token)
    assert _state(app) == [("queued", "queued")]
    op.post("/sessions/1/stop", data=token)
    assert op.post("/sessions/1/delete", data=token).status_code == 303
    assert _state(app) == []


def test_stop_all_scans_and_only_your_own(app):  # noqa: F811
    admin, op = login(app, "admin"), login(app, "operator")
    upload(admin)
    upload(op, name=SECOND, data=fake_mp4(2))
    assert op.post("/sessions/1/stop", data={"csrf": csrf_of(op)}).status_code == 403  # someone else's
    assert login(app, "reviewer").post("/sessions/1/stop", data={}).status_code == 403
    op.post("/sessions/stop-all", data={"csrf": csrf_of(op)})
    assert _state(app) == [("queued", "queued"), ("cancelled", "cancelled")]
    admin.post("/sessions/stop-all", data={"csrf": csrf_of(admin)})
    assert _state(app) == [("cancelled", "cancelled")] * 2


def test_stopping_a_running_job_prevents_further_paid_calls(app, settings):  # noqa: F811
    upload(login(app, "operator"))
    sm = app.state.sm
    calls = []

    class Engine(MockEngine):
        def extract(self, handle, prompt, ctx):
            calls.append("extract")
            with sm() as db:  # the person presses Stop while Gemini is watching the video
                assert cancel_job(db, db.get(VideoSession, 1), "tester")
            return super().extract(handle, prompt, ctx)

        def score(self, prompt, ctx):
            calls.append("score")
            return super().score(prompt, ctx)

    job_id = claim_next(sm)
    run_job(job_id, sm=sm, settings=settings, storage=make_storage(settings), engine=Engine(settings),
            rubric=load_rubric(), sleep=lambda s: None)
    assert calls == ["extract"]
    with sm() as db:
        job = db.get(ProcessingJob, job_id)
        assert job.status == "cancelled" and job.finished_at and job.session.status == "cancelled"
        assert db.scalar(select(func.count()).select_from(Assessment)) == 0


def test_sessions_page_shows_when_each_scan_ran_in_indian_time(app):  # noqa: F811
    import datetime as dt

    op = login(app, "operator")
    upload(op)
    assert "Not scanned yet" in op.get("/sessions").text
    with app.state.sm() as db:
        db.scalar(select(ProcessingJob)).started_at = dt.datetime(2026, 12, 1, 14, 5, tzinfo=dt.UTC)
        db.commit()
    assert "Scanned 01 Dec 2026, 07:35 PM IST" in op.get("/sessions").text


def test_delete_while_running_removes_it_and_the_worker_carries_on(app, settings):  # noqa: F811
    op = login(app, "operator")
    upload(op)
    token = {"csrf": csrf_of(op)}
    sm = app.state.sm
    seen = []

    class Engine(MockEngine):
        def extract(self, handle, prompt, ctx):
            assert ctx["should_stop"]() is False
            assert op.post("/sessions/1/delete", data=token).status_code == 303
            seen.append(ctx["should_stop"]())
            return super().extract(handle, prompt, ctx)

    run_job(claim_next(sm), sm=sm, settings=settings, storage=make_storage(settings), engine=Engine(settings),
            rubric=load_rubric(), sleep=lambda s: None)
    assert seen == [True] and _state(app) == []
    with sm() as db:
        assert db.scalar(select(func.count()).select_from(Assessment)) == 0


def test_stop_cancels_the_gemini_analysis_and_never_falls_back(settings):
    from types import SimpleNamespace as NS

    import pytest

    from app.gemini.base import Stopped, VideoHandle
    from app.gemini.live import LiveEngine

    cancelled = []
    engine = LiveEngine.__new__(LiveEngine)
    engine.model = "m"
    engine.settings = NS(video_resolution="", interaction_timeout_seconds=60, poll_interval_seconds=0,
                         extraction_fallback=True)
    engine.client = NS(interactions=NS(create=lambda **k: NS(id="i1", status="in_progress"),
                                       cancel=cancelled.append))
    with pytest.raises(Stopped):
        engine.extract(VideoHandle("f", "u", "video/mp4"), "p", {"should_stop": lambda: True})
    assert cancelled == ["i1"]


def test_rows_never_stay_on_running_after_the_job_has_ended(app):  # noqa: F811
    from app.worker import recover_interrupted

    admin = login(app, "admin")
    upload(admin)
    upload(admin, name=SECOND, data=fake_mp4(2))
    sm = app.state.sm
    with sm() as db:  # job 1: crashed the server twice; job 2: left stale by the earlier version
        first, second = list(db.scalars(select(VideoSession).order_by(VideoSession.id)))
        first.status, first.jobs[0].status, first.jobs[0].attempts = "running", "running", 2
        second.status, second.jobs[0].status = "running", "failed"
        db.commit()
    recover_interrupted(sm)
    assert _state(app) == [("failed", "failed")] * 2
    with sm() as db:  # pressing Stop on a stale row also repairs it
        db.get(VideoSession, 1).status = "running"
        db.commit()
    admin.post("/sessions/1/stop", data={"csrf": csrf_of(admin)})
    assert _state(app)[0] == ("failed", "failed")


def test_retry_all_queues_failed_and_stopped_videos_of_your_own_only(app):  # noqa: F811
    admin, op = login(app, "admin"), login(app, "operator")
    upload(admin)
    upload(op, name=SECOND, data=fake_mp4(2))
    admin.post("/sessions/stop-all", data={"csrf": csrf_of(admin)})
    with app.state.sm() as db:
        first = db.get(VideoSession, 1)
        first.status, first.jobs[0].status, first.jobs[0].attempts = "failed", "failed", 2
        db.commit()
    assert "Retry all (1)" in op.get("/sessions").text and "Retry all (2)" in admin.get("/sessions").text
    op.post("/sessions/retry-all", data={"csrf": csrf_of(op)})
    assert _state(app) == [("failed", "failed"), ("queued", "queued")]
    admin.post("/sessions/retry-all", data={"csrf": csrf_of(admin)})
    assert _state(app) == [("queued", "queued")] * 2
    with app.state.sm() as db:
        assert db.get(VideoSession, 1).jobs[0].attempts == 0
    assert "Retry all" not in admin.get("/sessions").text
