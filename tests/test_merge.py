"""Merging two applications into one, and taking the merge back."""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from piper_jobs.api import create_app
from piper_jobs.db import Application, Email, Event, MergeRecord, get_engine
from piper_jobs.resolver import apply_event

T0 = datetime(2026, 11, 5)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def add(settings, company, role, stages, *, start=0, notes=""):
    """An application with one event per stage, a day apart. Returns its id."""
    with Session(get_engine(settings.db_path)) as s:
        app = None
        for i, stage in enumerate(stages):
            app = apply_event(s, company=company, role=role, stage=stage, source="ats",
                              occurred_at=T0 + timedelta(days=start + i), application_id=app.id if app else None)
            if i == 0:
                s.flush()
        app.notes = notes
        s.commit()
        return app.id


def apps(client):
    return {a["id"]: a for a in client.get("/api/applications", params={"range": "all"}).json()}


@pytest.fixture
def pair(client, settings):
    keep = add(settings, "Cutshort", "Founding Product Designer", ["shortlisted"], notes="from Nikita")
    other = add(settings, "Lightning", "Product Designer", ["applied", "paused"], start=1, notes="role paused")
    return keep, other


def test_preview_shows_the_result_without_changing_anything(client, pair):
    keep, other = pair
    before = apps(client)
    preview = client.get(f"/api/applications/{keep}/merge-preview", params={"source_id": other}).json()
    assert preview["stage"] == "paused"
    assert [e["stage"] for e in preview["events"]] == ["shortlisted", "applied", "paused"]
    assert apps(client) == before
    assert client.get(f"/api/applications/{keep}/merges").json() == []


def test_merge_combines_timeline_notes_and_status(client, pair):
    keep, other = pair
    merged = client.post(f"/api/applications/{keep}/merge", json={"source_id": other}).json()
    assert list(apps(client)) == [keep]
    assert (merged["id"], merged["company"], merged["role"], merged["stage"]) == (
        keep, "Cutshort", "Founding Product Designer", "paused")
    assert merged["notes"] == "from Nikita\n\nrole paused"
    assert len(merged["events"]) == 3
    assert merged["first_seen"] == T0.isoformat() and merged["last_event_at"] == (T0 + timedelta(days=2)).isoformat()
    (record,) = client.get(f"/api/applications/{keep}/merges").json()
    assert (record["company"], record["role"]) == ("Lightning", "Product Designer")


def test_merge_can_take_the_other_role_title(client, pair):
    keep, other = pair
    merged = client.post(f"/api/applications/{keep}/merge",
                         json={"source_id": other, "role": "Product Designer"}).json()
    assert merged["role"] == "Product Designer"


def test_merge_keeps_a_stage_set_by_hand(client, pair):
    keep, other = pair
    client.patch(f"/api/applications/{keep}", json={"stage": "interview"})
    merged = client.post(f"/api/applications/{keep}/merge", json={"source_id": other}).json()
    assert (merged["stage"], merged["manual_override"]) == ("interview", True)


def test_unmerge_restores_both(client, pair):
    keep, other = pair
    before = apps(client)
    client.post(f"/api/applications/{keep}/merge", json={"source_id": other, "role": "Product Designer"})
    r = client.post(f"/api/applications/{keep}/unmerge")
    assert r.status_code == 200 and r.json()["application"]["id"] == keep
    assert apps(client) == before
    assert client.post(f"/api/applications/{keep}/unmerge").status_code == 409


def test_unmerge_keeps_later_emails_and_edits(client, settings, pair):
    keep, other = pair
    client.post(f"/api/applications/{keep}/merge", json={"source_id": other})
    client.patch(f"/api/applications/{keep}", json={"notes": "edited since"})
    with Session(get_engine(settings.db_path)) as s:
        apply_event(s, company="Cutshort", role=None, stage="interview", source="ats",
                    occurred_at=T0 + timedelta(days=9), application_id=keep)
        s.commit()
    result = client.post(f"/api/applications/{keep}/unmerge").json()
    now = apps(client)
    assert now[keep]["notes"] == "edited since"
    assert [e["stage"] for e in now[keep]["events"]] == ["shortlisted", "interview"]
    assert [e["stage"] for e in now[result["restored"]["id"]]["events"]] == ["applied", "paused"]


def test_unmerge_works_when_the_old_id_was_reused(client, settings, pair):
    keep, other = pair  # `other` has the highest id, so SQLite hands it out again
    client.post(f"/api/applications/{keep}/merge", json={"source_id": other})
    newcomer = add(settings, "Initrode", "Engineer", ["applied"], start=4)
    assert newcomer == other
    restored = client.post(f"/api/applications/{keep}/unmerge").json()["restored"]
    assert restored["id"] != newcomer and restored["company"] == "Lightning"
    assert apps(client)[newcomer]["company"] == "Initrode"


def test_merges_are_undone_latest_first_even_through_a_second_merge(client, settings, pair):
    keep, other = pair
    third = add(settings, "Hooli", "Designer", ["applied"], start=5)
    client.post(f"/api/applications/{other}/merge", json={"source_id": third})  # Hooli into Lightning
    client.post(f"/api/applications/{keep}/merge", json={"source_id": other})   # Lightning into Cutshort
    lightning = client.post(f"/api/applications/{keep}/unmerge").json()["restored"]["id"]
    assert [m["company"] for m in client.get(f"/api/applications/{lightning}/merges").json()] == ["Hooli"]
    client.post(f"/api/applications/{lightning}/unmerge")
    assert sorted(a["company"] for a in apps(client).values()) == ["Cutshort", "Hooli", "Lightning"]


def test_deleting_a_merged_application_forgets_its_merges(client, settings, pair):
    keep, other = pair
    third = add(settings, "Hooli", "Designer", ["applied"], start=5)
    client.post(f"/api/applications/{other}/merge", json={"source_id": third})
    client.post(f"/api/applications/{keep}/merge", json={"source_id": other})
    assert client.delete(f"/api/applications/{keep}").status_code == 204
    with Session(get_engine(settings.db_path)) as s:
        assert s.exec(select(MergeRecord)).all() == []


def test_merge_rejects_itself_and_unknown_applications(client, pair):
    keep, _ = pair
    assert client.post(f"/api/applications/{keep}/merge", json={"source_id": keep}).status_code == 422
    assert client.post(f"/api/applications/{keep}/merge", json={"source_id": 999}).status_code == 404
    assert client.post("/api/applications/999/merge", json={"source_id": keep}).status_code == 404
