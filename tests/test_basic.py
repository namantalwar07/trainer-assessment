"""Basic report mode (no scores or coaching)."""

from dataclasses import replace

from sqlalchemy import select

from app.db import Assessment, ModelOutputRaw, ProcessingJob
from app.gemini.mock import MockEngine
from app.pipeline import run_job
from app.rubric import load_rubric
from app.storage import make_storage
from app.worker import claim_next
from tests.test_app_flow import app, login, upload  # noqa: F401  (app is a fixture)


class Observations(MockEngine):
    """Returns observations in the real video-stage shape, and fails if the scoring step is ever called."""

    def extract(self, handle, prompt, ctx):
        r = super().extract(handle, prompt, ctx)
        end = int(ctx["duration_seconds"])
        r.text = ('{"mentor_name": "Asha", "participants": [{"name": "Ravi", "first_seen": "00:00:01"}], '
                  '"activity_timeline": [{"start": "00:00:00", "end": "00:00:%02d", "state": "teaching"}], '
                  '"clock_readings": [], "integrity": {"clock_visible": false}}' % end)
        return r

    def score(self, prompt, ctx):
        raise AssertionError("basic report must not pay for scoring")


def test_basic_report_skips_scoring_and_still_gives_pdf_page_and_excel(app, settings):  # noqa: F811
    op = login(app, "admin")
    upload(op)
    st = replace(settings, full_analysis=False)
    sm = app.state.sm
    run_job(claim_next(sm), sm=sm, settings=st, storage=make_storage(st), engine=Observations(st),
            rubric=load_rubric(), sleep=lambda s: None)
    with sm() as db:
        job = db.scalar(select(ProcessingJob))
        assert job.status == "completed", job.error
        a = db.scalar(select(Assessment))
        assert a.scores == [] and a.overall_score is None and a.band == "Not assessed"
        assert a.mentor_name == "Asha" and a.participants[0]["name"] == "Ravi" and a.time_analysis
        assert [m.stage for m in db.scalars(select(ModelOutputRaw))] == ["extract"]
        aid = a.id
    sessions = op.get("/sessions").text  # mentee and mentor names replace the codes once the scan is done
    assert "<b title=\"Ravi\">Ravi</b>" in sessions and "<b>Asha</b>" in sessions and 'data-text="vid-0001' in sessions
    assert "ravi" in sessions.lower().split('data-text="')[1].split('"')[0]
    page = op.get(f"/assessments/{aid}")
    assert page.status_code == 200 and "Competency scorecard" not in page.text and "Human review</h2>" not in page.text
    pdf = op.get(f"/assessments/{aid}/report.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    x = op.get("/exports/master.xlsx")
    assert x.status_code == 200 and x.content.startswith(b"PK")  # reading it back needs expat, broken on this Mac


def _f(path, size=100):
    return {"path": path, "name": path.rsplit("/", 1)[-1], "size": size}


def test_one_recording_per_session_is_picked_and_the_rest_are_listed():
    from app.dedupe import pick_recordings

    files = [_f("A/Raju/GMT20261019-080327_Recording_avo_640x360 (1).mp4", 265),
             _f("A/Raju/GMT20261019-080327_Recording_gvo_1280x720 (1).mp4", 276),
             _f("A(1)/Raju/GMT20261019-080327_Recording_gvo_1280x720 (1).mp4", 276),
             _f("B/GMT20261028-122405_Recording_1920x1200.mp4", 344),
             _f("B/GMT20261028-122405_Recording_as_1920x1200.mp4", 900),
             _f("C/session-Meeting Recording (1).mp4", 740), _f("C/session-Meeting Recording.mp4", 740),
             _f("C/other.mp4", 5), _f("D/other.mp4", 6)]
    kept, skipped = pick_recordings(files)
    assert [f["path"] for f in kept] == [
        "A/Raju/GMT20261019-080327_Recording_gvo_1280x720 (1).mp4",
        "B/GMT20261028-122405_Recording_1920x1200.mp4", "C/session-Meeting Recording.mp4", "C/other.mp4",
        "D/other.mp4"]  # same name but different size is a different recording
    assert len(skipped) == 4 and len(kept) + len(skipped) == len(files)


def test_the_same_file_can_be_scanned_again_once_its_scan_has_ended(app, settings):  # noqa: F811
    from app.db import VideoSession
    from tests.test_app_flow import csrf_of

    op = login(app, "operator")
    assert "Queued" in upload(op).text
    assert "Duplicate: VID-0001 is already queued" in upload(op).text  # still waiting: nothing to requeue yet
    sm = app.state.sm
    with sm() as db:  # its scan finished and the stored copy was deleted afterwards (as on the website)
        s = db.scalar(select(VideoSession))
        s.status, s.jobs[0].status, s.video_deleted_at = "completed", "completed", s.created_at
        db.commit()
    assert "Queued for a new scan" in upload(op).text
    with sm() as db:
        s = db.scalar(select(VideoSession))
        assert (s.status, s.video_deleted_at, len(s.jobs), db.query(VideoSession).count()) == ("queued", None, 2, 1)
    assert "Duplicate: VID-0001 is already queued" in upload(op).text
    other = login(app, "admin")  # an admin may rescan anyone's file; an uploader only their own
    with sm() as db:
        s = db.scalar(select(VideoSession))
        s.status = "completed"
        for j in s.jobs:
            j.status = "completed"
        db.commit()
    assert "Queued for a new scan" in upload(other).text

    # the Re-scan button for a stored recording
    with sm() as db:
        s = db.scalar(select(VideoSession))
        s.status = "completed"
        for j in s.jobs:
            j.status = "completed"
        db.commit()
    assert ">Re-scan</button>" in op.get("/sessions").text
    assert op.post("/sessions/1/rescan", data={"csrf": csrf_of(op)}).status_code == 303
    with sm() as db:
        assert len(db.scalar(select(VideoSession)).jobs) == 4  # first scan, upload, admin upload, button
