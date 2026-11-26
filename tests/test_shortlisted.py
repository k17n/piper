"""The `shortlisted` stage, and the rules that decide `shortlisted` and `viewed` from an email's words."""

from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, select

from piper_jobs.db import Application, Email, get_engine
from piper_jobs.filters import Filters, load_rows
from piper_jobs.llm.prompt import SYSTEM_PROMPT
from piper_jobs.pipeline import sync
from piper_jobs.resolver import apply_event, fix_missed_shortlisted, mentions_shortlisted, mentions_viewed
from piper_jobs.sankey import path_for
from piper_jobs.schema import PROGRESS, Stage
from piper_jobs.stages import compute_current_stage, effective_stage
from piper_jobs.stats import compute_stats
from test_pipeline import FakeGmail, FakeModel, ev, mail

T0 = datetime(2026, 5, 1)
d = lambda n: T0 + timedelta(days=n)  # noqa: E731


def test_shortlisted_sits_between_viewed_and_assessment():
    order = [s.value for s in PROGRESS]
    assert order.index("viewed") < order.index("shortlisted") < order.index("assessment")
    assert compute_current_stage([("applied", d(0)), ("shortlisted", d(2))]) == "shortlisted"
    assert compute_current_stage([("assessment", d(1)), ("shortlisted", d(2))]) == "assessment"
    assert compute_current_stage([("shortlisted", d(1)), ("rejected", d(2))]) == "rejected"
    assert effective_stage("shortlisted", d(0), False, d(40), 30) == "ghosted"


def test_shortlisted_counts_as_active_response_but_not_interview(session, settings):
    apply_event(session, company="Acme", role="Designer", stage="applied", source="ats", occurred_at=d(0))
    apply_event(session, company="Acme", role="Designer", stage="shortlisted", source="ats", occurred_at=d(3))
    session.commit()
    rows = load_rows(session, Filters(range="all"), settings, now=d(5))
    stats = compute_stats(rows)
    assert (stats["active"], stats["response_rate"], stats["interview_rate"]) == (1, 1.0, 0.0)
    assert stats["median_days_to_first_response"] == 3.0
    assert path_for(rows[0]) == ["Company site / ATS", "Applied", "Shortlisted"]


def test_model_is_told_about_shortlisted():
    assert "\n  shortlisted" in SYSTEM_PROMPT


@pytest.mark.parametrize("text", [
    "You've been shortlisted for the Product Manager role and we'd love to meet you.",
    "You’re shortlisted — book your interview",
    'Your application for job "Founding Product Designer" was shortlisted by Nikita Sinha',
    "Congratulations! You have been shortlisted.",
    "We have shortlisted your profile for the next round.",
    "We are pleased to inform you that your profile has been shortlisted.",
])
def test_shortlist_wording_is_recognised(text):
    assert mentions_shortlisted(text)


@pytest.mark.parametrize("text", [
    "Your profile has not been shortlisted for the role.",
    "If your profile is shortlisted, we will contact you.",
    "If you have been shortlisted, you will hear from us.",
    "We will contact you once you are shortlisted for the next steps.",
    "We'll review the applications and get back to shortlisted candidates.",
    "Your weekly shortlist of tech roles, matched to your skills.",
])
def test_possible_or_negative_shortlisting_is_not_shortlisted(text):
    assert not mentions_shortlisted(text)


@pytest.mark.parametrize("text", [
    "Your application has been received and will soon be looked at by one of our team.",
    "Your application will be viewed by the hiring team.",
    "Once your application has been viewed, we will contact you.",
    "If you haven't seen our careers page, take a look.",
    "We have opened applications for this role.",
])
def test_future_or_unrelated_wording_is_not_viewed(text):
    assert not mentions_viewed(text)


@pytest.mark.parametrize("text", [
    "Your application was viewed by Initrode",
    "Your application has been viewed.",
    "A recruiter viewed your application.",
    "We have seen your portfolio.",
])
def test_completed_view_is_viewed(text):
    assert mentions_viewed(text)


def test_sync_stage_follows_the_wording(settings, monkeypatch):
    emails = [
        mail("yes", "Cutshort <no-reply@cutshort.io>", "Your application for job Designer was shortlisted", 1,
             "Your application for job Designer was shortlisted by Nikita."),
        mail("maybe", "Sarvam <jobs@sarvam.ai>", "Thank You for Your Application", 2,
             "We will contact you if you are shortlisted for the next steps."),
    ]
    FakeGmail(emails, by_query={"newer_than": ["yes", "maybe"]}).install(monkeypatch)
    settings.include_sent_threads = settings.follow_company_domains = False
    # the model gets both backwards
    model = FakeModel({"yes": ev("Initrode", "applied", role="Designer"),
                       "maybe": ev("Sarvam", "shortlisted", role="Associate")})
    sync(settings, service=object(), extractor=model)
    with Session(get_engine(settings.db_path)) as s:
        stages = {a.company_display: a.current_stage for a in s.exec(select(Application)).all()}
    assert stages == {"Initrode": "shortlisted", "Sarvam": "applied"}


def test_fix_missed_shortlisted_repairs_old_data(session):
    for id, subject in [("a", "Your application for job Designer was shortlisted"), ("b", "Thank you for applying")]:
        session.add(Email(id=id, subject=subject, received_at=T0, snippet=""))
    session.commit()
    a = apply_event(session, company="Initrode", role="Designer", stage="applied", source="other",
                    occurred_at=T0, email_id="a")
    b = apply_event(session, company="Sarvam", role="Associate", stage="applied", source="ats",
                    occurred_at=T0, email_id="b")
    session.commit()
    assert fix_missed_shortlisted(session) == 1
    assert (session.get(Application, a.id).current_stage, session.get(Application, b.id).current_stage) == (
        Stage.shortlisted, "applied")
    assert fix_missed_shortlisted(session) == 0
