"""Merge two applications into one, keeping enough to take the merge back."""

from __future__ import annotations

from sqlmodel import Session, select

from .db import Application, Event, MergeRecord
from .resolver import normalize_role, recompute_category, recompute_stage

# What a merge can change on the application you keep. Unmerge puts each back unless you changed it since.
_MERGED_FIELDS = ("role_display", "role_norm", "notes", "job_url", "category", "category_manual")


def merge_records(session: Session, app_id: int) -> list[MergeRecord]:
    """Merges into this application, latest first (the order they can be undone in)."""
    query = select(MergeRecord).where(MergeRecord.target_id == app_id).order_by(MergeRecord.id.desc())
    return list(session.exec(query).all())


def _events(session: Session, app_id: int) -> list[Event]:
    return list(session.exec(select(Event).where(Event.application_id == app_id)).all())


def _refresh(session: Session, app: Application) -> None:
    """Bring dates, status and role type in line with the application's events."""
    times = [e.occurred_at for e in _events(session, app.id)]
    if times:
        app.first_seen, app.last_event_at = min(times), max(times)
    if not app.manual_override:
        recompute_stage(session, app)
    recompute_category(session, app)
    session.add(app)


def merge(session: Session, target: Application, source: Application, role: str | None = None) -> None:
    """Move everything from `source` into `target` and remove `source`. The caller commits.

    `role` is the title to keep; by default the target's, or the source's if the target has none."""
    before = {f: getattr(target, f) for f in _MERGED_FIELDS}
    snapshot = source.model_dump(mode="json")
    moved = _events(session, source.id)
    earlier = merge_records(session, source.id)

    target.role_display = (role if role is not None else target.role_display or source.role_display).strip()
    target.role_norm = normalize_role(target.role_display)
    target.notes = "\n\n".join(dict.fromkeys(n for n in (target.notes, source.notes) if n))
    target.job_url = target.job_url or source.job_url
    if source.category_manual and not target.category_manual:  # a role type you chose beats a guessed one
        target.category, target.category_manual = source.category, True

    for event in moved:
        event.application_id = target.id
        session.add(event)
    session.flush()  # events must have left before their application is deleted (foreign key)
    session.delete(source)
    _refresh(session, target)

    record = MergeRecord(target_id=target.id, source_company=snapshot["company_display"],
                         source_role=snapshot["role_display"])
    record.snapshot = {
        "source": snapshot,
        "event_ids": [e.id for e in moved],
        "before": before,
        "after": {f: getattr(target, f) for f in _MERGED_FIELDS},
    }
    session.add(record)
    session.flush()
    # The source's own merges wait under this record (a negative id), so a new application that gets
    # the source's old id doesn't inherit them.
    for r in earlier:
        r.target_id = -record.id
        session.add(r)
    session.flush()


def unmerge(session: Session, target: Application) -> Application | None:
    """Undo the latest merge into `target`; returns the restored application, or None if there is
    nothing to undo. Emails and edits that came after the merge stay with `target`. The caller commits."""
    records = merge_records(session, target.id)
    if not records:
        return None
    record = records[0]
    snap = record.snapshot

    old = Application.model_validate(snap["source"])
    if session.get(Application, old.id) is not None:
        old.id = None  # the old id has been given to a newer application
    session.add(old)
    session.flush()
    for event_id in snap["event_ids"]:
        event = session.get(Event, event_id)
        if event is not None and event.application_id == target.id:
            event.application_id = old.id
            session.add(event)
    for field in _MERGED_FIELDS:
        if getattr(target, field) == snap["after"][field]:
            setattr(target, field, snap["before"][field])
    session.flush()
    _refresh(session, old)
    _refresh(session, target)

    for r in merge_records(session, -record.id):
        r.target_id = old.id
        session.add(r)
    session.delete(record)
    session.flush()
    return old


def forget_merges(session: Session, app_id: int) -> None:
    """Drop the undo history of an application that is being deleted."""
    for record in merge_records(session, app_id):
        forget_merges(session, -record.id)
        session.delete(record)
