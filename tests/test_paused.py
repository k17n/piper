"""The `paused` ("Hiring paused") outcome."""

from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from piper_jobs.db import Application, Email, ReviewItem, get_engine
from piper_jobs.filters import Filters, load_rows
from piper_jobs.llm.prompt import SYSTEM_PROMPT
from piper_jobs.pipeline import sync
from piper_jobs.resolver import apply_event, fix_missed_paused, mentions_paused
from piper_jobs.sankey import build_sankey
from piper_jobs.stages import compute_current_stage, effective_stage
from piper_jobs.stats import compute_stats
from test_pipeline import FakeGmail, FakeModel, ev, mail

T0 = datetime(2026, 5, 1)
d = lambda n: T0 + timedelta(days=n)  # noqa: E731


def test_paused_is_an_outcome_that_never_ghosts():
    assert compute_current_stage([("applied", d(0)), ("interview", d(2)), ("paused", d(5))]) == "paused"
    assert compute_current_stage([("paused", d(1)), ("rejected", d(2))]) == "rejected"
    assert effective_stage("paused", d(0), False, d(90), 30) == "paused"


@pytest.mark.parametrize("later", ["shortlisted", "assessment", "interview", "offer"])
def test_hiring_resumes_on_a_later_progress_email(later):
    events = [("applied", d(0)), ("interview", d(2)), ("paused", d(5)), (later, d(9))]
    assert compute_current_stage(events) == ("offer" if later == "offer" else "interview")


def test_a_later_confirmation_does_not_resume_hiring():
    assert compute_current_stage([("applied", d(0)), ("paused", d(5)), ("applied", d(9))]) == "paused"


def test_paused_counts_as_response_not_active_or_interview(session, settings):
    apply_event(session, company="Acme", role="Designer", stage="applied", source="ats", occurred_at=d(0))
    apply_event(session, company="Acme", role="Designer", stage="paused", source="ats", occurred_at=d(4))
    session.commit()
    rows = load_rows(session, Filters(range="all"), settings, now=d(60))
    stats = compute_stats(rows)
    assert (stats["active"], stats["response_rate"], stats["interview_rate"]) == (0, 1.0, 0.0)
    nodes = {n["name"]: n["kind"] for n in build_sankey(rows)["nodes"]}
    assert nodes["Hiring paused"] == "paused"


def test_model_is_told_about_paused():
    assert "\n  paused" in SYSTEM_PROMPT


@pytest.mark.parametrize("text", [
    "Hiring for this position is currently paused.",
    "The Product Designer role has been put on hold.",
    "This position is on hold for now.",
    "We have paused hiring for this team.",
    "We've decided to put the role on hold.",
    "Unfortunately the opening has been temporarily paused.",
])
def test_paused_wording_is_recognised(text):
    assert mentions_paused(text)


@pytest.mark.parametrize("text", [
    "The client has temporarily paused Odin. Please stop work for now.",
    "If the role is put on hold, we will let you know.",
    "Hiring is not paused.",
    "Your subscription is on hold.",
    "Thank you for applying for the role.",
])
def test_other_pauses_are_not_hiring_paused(text):
    assert not mentions_paused(text)


def test_sync_stage_follows_the_wording(settings, monkeypatch):
    emails = [
        mail("p", "Nikita <nikita@cutshort.io>", "RE: Founding Product Designer", 1,
             "Hiring for this position is currently paused."),
        mail("u", "Sarvam <jobs@sarvam.ai>", "An update", 2, "We are taking a breather on this one."),
    ]
    FakeGmail(emails, by_query={"newer_than": ["p", "u"]}).install(monkeypatch)
    settings.include_sent_threads = settings.follow_company_domains = False
    model = FakeModel({"p": ev("Initrode", "applied", role="Designer"),
                       "u": ev("Sarvam", "paused", role="Associate")})
    sync(settings, service=object(), extractor=model)
    with Session(get_engine(settings.db_path)) as s:
        stages = {a.company_display: a.current_stage for a in s.exec(select(Application)).all()}
        (review,) = s.exec(select(ReviewItem)).all()
    assert stages == {"Initrode": "paused"}
    assert review.email_id == "u" and "paused" in review.reason


def test_fix_missed_paused_repairs_old_data(session):
    for id, snippet in [("a", "Hiring for this position is currently paused."), ("b", "Thank you for applying")]:
        session.add(Email(id=id, subject="Update", received_at=T0, snippet=snippet))
    session.commit()
    a = apply_event(session, company="Initrode", role="Designer", stage="applied", source="other",
                    occurred_at=T0, email_id="a")
    b = apply_event(session, company="Sarvam", role="Associate", stage="applied", source="ats",
                    occurred_at=T0, email_id="b")
    session.commit()
    assert fix_missed_paused(session) == 1
    assert (session.get(Application, a.id).current_stage, session.get(Application, b.id).current_stage) == (
        "paused", "applied")
    assert fix_missed_paused(session) == 0
