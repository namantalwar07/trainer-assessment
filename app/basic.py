"""Basic report mode (FULL_ANALYSIS=false): build the session review straight from the video observations.

The second model call (competency scores and coaching) is skipped. The observations are kept in the database, so
turning full analysis on later affects new scans without any change here.
"""

from __future__ import annotations

from app.timeline import PARTICIPANT_SOURCES, STATES, check_timeline
from app.timeutil import fmt_timestamp, parse_clock, parse_timestamp

BAND = "Not assessed"
_EDITS = {"jump_cut", "clock_jump", "background_change", "audio_discontinuity", "repeated_footage", "other"}
_CAUSES = {"cameras_off", "network", "unknown"}


def _list(value: object) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def basic_payload(data: dict, duration: float) -> dict | None:
    """Same shape as the scoring output, with the analysis parts empty. None if the timeline is unusable."""
    limit = duration + 2

    def at(v: object) -> int | None:
        s = parse_timestamp(str(v))
        return s if s is not None and s <= limit else None

    timeline = []
    for sp in _list(data.get("activity_timeline")):
        a, b = parse_timestamp(str(sp.get("start"))), parse_timestamp(str(sp.get("end")))
        if a is None or b is None or sp.get("state") not in STATES:
            return None
        b = min(b, int(duration))  # a last span that overshoots the end by a few seconds
        if b > a:
            timeline.append({"start": fmt_timestamp(a), "end": fmt_timestamp(b), "state": sp["state"],
                             **{k: str(sp[k]) for k in ("note", "before", "after") if sp.get(k)}})
    if not timeline or check_timeline(timeline, duration):
        return None
    integ = data.get("integrity") if isinstance(data.get("integrity"), dict) else {}
    return {
        "timeline": timeline,
        "clock_readings": [{"video_time": r["video_time"], "clock_time": r["clock_time"]}
                           for r in _list(data.get("clock_readings"))
                           if at(r.get("video_time")) is not None and parse_clock(str(r.get("clock_time"))) is not None],
        "integrity": {
            "clock_visible": bool(integ.get("clock_visible")),
            "clock_continuous": integ.get("clock_continuous"),
            "same_mentor_throughout": integ.get("same_mentor_throughout"),
            "same_participant_throughout": integ.get("same_participant_throughout"),
            "identity_summary": str(integ.get("identity_summary") or ""),
            "edit_signs": [{"timestamp": e["timestamp"], "type": e.get("type") if e.get("type") in _EDITS else "other",
                            "description": str(e.get("description") or "")}
                           for e in _list(integ.get("edit_signs")) if at(e.get("timestamp")) is not None],
            "freezes": [{"timestamp": e["timestamp"], "duration_seconds": int(e.get("duration_seconds") or 0),
                         "likely_cause": e.get("likely_cause") if e.get("likely_cause") in _CAUSES else "unknown",
                         "description": str(e.get("description") or "")}
                        for e in _list(integ.get("freezes")) if at(e.get("timestamp")) is not None],
        },
        "participants": [{"name": str(p["name"])[:100], "first_seen": p["first_seen"],
                          "source": p.get("source") if p.get("source") in PARTICIPANT_SOURCES else "spoken_in_session",
                          "confidence": p.get("confidence") if p.get("confidence") in ("High", "Medium", "Low") else "Low"}
                         for p in _list(data.get("participants")) if p.get("name") and at(p.get("first_seen")) is not None],
        "observation_note": str(data.get("possible_reason_for_gaps") or "")[:600],
        "mentor_name": str(data.get("mentor_name") or "")[:100],
        "competencies": [], "top_strengths": [], "development_areas": [], "coaching_plan": [], "critical_flags": [],
        "conduct_events": [],
    }
