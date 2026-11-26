"""FastAPI app: JSON API under /api, the built React SPA at /."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select

from .config import Settings, load_settings
from .db import Application, Email, Event, ReviewItem, SavedView, get_engine, get_state, set_state, utcnow
from . import gmail_client
from .gmail_client import message_url
from .job_page import JobPageError, normalize_url, read_job_page
from .filters import AppRow, Filters, RangeKey, load_rows
from .merge import forget_merges, merge, merge_records, unmerge
from .pipeline import SyncRunner
from .resolver import (apply_event, normalize_role, recompute_all_categories, recompute_category,
                       fix_missed_paused, fix_missed_shortlisted, fix_unfounded_viewed, merge_orphan_updates, recompute_stage, split_merged_confirmations)
from .sankey import build_sankey
from .schema import Source, Stage
from .stats import compute_insights, compute_stats
from .analytics import compute_analytics, previous_filters
from .insights import PROMPT_VERSION
from .summaries import SummaryService, prune_stale

STATIC_DIR = Path(__file__).parent / "static"


class UIFiles(StaticFiles):
    """The built UI. index.html is always revalidated, so a rebuilt UI is picked up on the next load
    (a cached index.html would point at asset files that no longer exist). Hashed assets never change."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if path.replace("\\", "/").startswith("assets/"):  # Windows passes OS separators
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


class ApplicationPatch(BaseModel):
    stage: Stage | None = None
    notes: str | None = None
    manual_override: bool | None = None  # false clears the override and recomputes
    category: Literal["design", "product", "vc", "other"] | None = None  # sets it by hand
    category_auto: bool | None = None  # true goes back to the automatic role type
    role: str | None = None  # name the role, e.g. for a confirmation that didn't say which one
    job_url: str | None = None  # link to the posting; "" removes it


class ApplicationIn(BaseModel):
    """An application added by hand, for ones that never produced an email."""
    company: str
    role: str | None = None
    source: Source = "other"
    stage: Stage = Stage.applied
    applied_on: date
    notes: str = ""
    job_url: str = ""


class UpdateIn(BaseModel):
    """Something that happened off email: a call, a referral, a verbal offer."""
    stage: Stage
    occurred_on: date
    note: str = ""


class MergeIn(BaseModel):
    source_id: int  # the application that is merged in and disappears
    role: str | None = None  # title to keep; None keeps this application's (or takes the other's if blank)


class ResolveIn(BaseModel):
    action: str = "apply"  # apply | dismiss
    company: str | None = None
    role: str | None = None
    stage: Stage | None = None
    source: Source | None = None
    application_id: int | None = None  # attach to this application (when the email named no role)


class ViewIn(BaseModel):
    name: str
    filters: Filters
    is_default: bool = False


class ViewPatch(BaseModel):
    name: str | None = None
    filters: Filters | None = None
    is_default: bool | None = None


def clean_job_url(raw: str) -> str:
    try:
        return normalize_url(raw)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class JobLinkIn(BaseModel):
    url: str


def get_filters(
    range: RangeKey = "90d",
    from_: date | None = Query(None, alias="from"),
    to: date | None = None,
    sources: list[str] = Query([]),
    stages: list[str] = Query([]),
    categories: list[str] = Query([]),
    q: str | None = None,
    include_ghosted: bool = True,
) -> Filters:
    return Filters(range=range, from_=from_, to=to, sources=sources, stages=stages, categories=categories,
                   q=q, include_ghosted=include_ghosted)


def application_json(row: AppRow, emails: dict[str, Email] | None = None, account: str | None = None) -> dict:
    """`emails` (id → Email) adds each event's subject and a Gmail link."""
    a = row.app
    emails = emails or {}

    def event_json(e: Event) -> dict:
        email = emails.get(e.email_id or "")
        real = email is not None and not email.id.startswith("seed-")
        return {
            "stage": e.stage,
            "occurred_at": e.occurred_at.isoformat(),
            "email_id": email.id if real else None,
            "subject": email.subject if email else None,
            "gmail_url": message_url(email.id, account) if real else None,
            "note": e.note,
        }

    return {
        "id": a.id,
        "company": a.company_display,
        "role": a.role_display,
        "source": a.source,
        "stage": row.stage,
        "current_stage": a.current_stage,
        "manual_override": a.manual_override,
        "category": a.category,
        "job_url": a.job_url,
        "category_manual": a.category_manual,
        "first_seen": a.first_seen.isoformat(),
        "last_event_at": a.last_event_at.isoformat(),
        "notes": a.notes,
        "events": [event_json(e) for e in row.events],
    }


def view_json(v: SavedView) -> dict:
    return {"id": v.id, "name": v.name, "filters": Filters.model_validate(v.filters).to_json(),
            "is_default": v.is_default, "updated_at": v.updated_at.isoformat()}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    engine = get_engine(settings.db_path)
    runner = SyncRunner(settings)
    with Session(engine) as session:  # fill in role types (new column) and apply rule updates
        recompute_all_categories(session)
        if not get_state(session, "split_confirmations_v1"):  # one-time repair, see resolver
            split_merged_confirmations(session)
            set_state(session, "split_confirmations_v1", utcnow().isoformat())
            session.commit()
        if not get_state(session, "merge_orphan_updates_v1"):  # one-time repair, see resolver
            merge_orphan_updates(session)
            set_state(session, "merge_orphan_updates_v1", utcnow().isoformat())
            session.commit()
        if not get_state(session, "fix_unfounded_viewed_v2"):  # one-time repair, see resolver
            fix_unfounded_viewed(session)
            set_state(session, "fix_unfounded_viewed_v2", utcnow().isoformat())
            session.commit()
        if not get_state(session, "fix_missed_shortlisted_v1"):  # one-time repair, see resolver
            fix_missed_shortlisted(session)
            set_state(session, "fix_missed_shortlisted_v1", utcnow().isoformat())
            session.commit()
        if not get_state(session, "fix_missed_paused_v1"):  # one-time repair, see resolver
            fix_missed_paused(session)
            set_state(session, "fix_missed_paused_v1", utcnow().isoformat())
            session.commit()

    app = FastAPI(title="P.I.P.E.R.", version="0.1.0")
    app.state.settings = settings
    app.state.runner = runner
    with Session(engine) as s:
        prune_stale(s, settings.ollama_model, PROMPT_VERSION)
    app.state.summaries = SummaryService(settings, engine, lambda: runner.running)

    def session_dep():
        with Session(engine) as session:
            yield session

    def rows_for(session: Session, filters: Filters) -> list[AppRow]:
        return load_rows(session, filters, settings)

    # --- read endpoints -------------------------------------------------------
    @app.get("/api/meta")
    def meta(session: Session = Depends(session_dep)):
        earliest_email = session.exec(select(func.min(Email.received_at))).one()
        earliest_app = session.exec(select(func.min(Application.first_seen))).one()
        earliest = min((d for d in (earliest_email, earliest_app) if d), default=None)
        return {
            "data_since": earliest.date().isoformat() if earliest else None,
            "last_sync_at": get_state(session, "last_sync_at"),
            "provider": settings.llm_provider,
            "model": settings.ollama_model if settings.llm_provider == "ollama" else settings.anthropic_model,
            "gmail_connected": settings.token_path.is_file(),
            "ghost_days": settings.ghost_days,
            "sync_interval_hours": settings.sync_interval_hours,
        }

    @app.get("/api/sankey")
    def sankey(filters: Filters = Depends(get_filters), session: Session = Depends(session_dep)):
        return build_sankey(rows_for(session, filters))

    @app.get("/api/stats")
    def stats(filters: Filters = Depends(get_filters), session: Session = Depends(session_dep)):
        return compute_stats(rows_for(session, filters))

    @app.get("/api/insights")
    def insights(filters: Filters = Depends(get_filters), session: Session = Depends(session_dep)):
        return compute_insights(rows_for(session, filters))

    def analytics_data(session: Session, filters: Filters, granularity: str, tz_offset: int) -> dict:
        now = utcnow()
        # same UTC-date window as load_rows, so totals agree with /api/stats; tz_offset only shifts local days
        start, end = filters.date_bounds(now.date())
        previous = previous_filters(filters, now.date())
        previous_total = len(rows_for(session, previous)) if previous else None
        return compute_analytics(rows_for(session, filters), now, tz_offset, granularity, start, end, previous_total)

    @app.get("/api/analytics")
    def analytics(
        filters: Filters = Depends(get_filters),
        granularity: Literal["day", "week", "month"] = "day",
        tz_offset: int = Query(0, ge=-840, le=840),  # minutes ahead of UTC, so days match the user's
        session: Session = Depends(session_dep),
    ):
        return analytics_data(session, filters, granularity, tz_offset)

    @app.get("/api/analytics/summary")
    def analytics_summary(
        filters: Filters = Depends(get_filters),
        tz_offset: int = Query(0, ge=-840, le=840),
        session: Session = Depends(session_dep),
    ):
        return app.state.summaries.status(analytics_data(session, filters, "day", tz_offset))

    @app.post("/api/analytics/summary/refresh")
    def analytics_summary_refresh(
        filters: Filters = Depends(get_filters),
        tz_offset: int = Query(0, ge=-840, le=840),
        session: Session = Depends(session_dep),
    ):
        return app.state.summaries.refresh(analytics_data(session, filters, "day", tz_offset))

    @app.get("/api/applications")
    def applications(
        filters: Filters = Depends(get_filters),
        ids: list[int] = Query([]),
        session: Session = Depends(session_dep),
    ):
        rows = rows_for(session, filters)
        if ids:
            wanted = set(ids)
            rows = [r for r in rows if r.app.id in wanted]
        rows.sort(key=lambda r: r.app.last_event_at, reverse=True)
        emails, account = emails_for(session, rows)
        return [application_json(r, emails, account) for r in rows]

    def emails_for(session: Session, rows: list[AppRow]) -> tuple[dict[str, Email], str | None]:
        ids = list({e.email_id for r in rows for e in r.events if e.email_id})
        found: dict[str, Email] = {}
        for i in range(0, len(ids), 500):
            found.update({m.id: m for m in session.exec(select(Email).where(Email.id.in_(ids[i : i + 500]))).all()})
        return found, get_state(session, "gmail_address")

    @app.get("/api/emails/{email_id}/thread")
    def email_thread(email_id: str, session: Session = Depends(session_dep)):
        """The whole Gmail thread of one email, fetched live (read-only) and never stored."""
        email = session.get(Email, email_id)
        if not email or email.id.startswith("seed-"):
            raise HTTPException(404, "Email not found")
        try:
            service = gmail_client.get_service(settings, interactive=False)
            messages = gmail_client.fetch_thread(service, email.thread_id or email.id)
        except gmail_client.GmailNotConfigured as exc:
            raise HTTPException(409, str(exc)) from exc
        account = get_state(session, "gmail_address")
        # Gmail groups identical subjects ("Thanks for applying to X") into one thread, even when they
        # are for different roles. Hide messages that belong to another application; keep the rest.
        owners: dict[str, set[int]] = {}
        for eid, app_id in session.exec(
            select(Event.email_id, Event.application_id).where(Event.email_id.in_([m.id for m in messages]))
        ).all():
            owners.setdefault(eid, set()).add(app_id)
        mine = owners.get(email.id, set())
        shown = [m for m in messages if not mine or not owners.get(m.id) or owners[m.id] & mine]
        return {
            "subject": shown[0].subject if shown else email.subject,
            "gmail_url": message_url(email.id, account),
            "hidden": len(messages) - len(shown),
            "messages": [
                {"id": m.id, "from": m.from_addr, "to": m.to_addr, "date": m.received_at.isoformat(),
                 "outgoing": m.outgoing, "body": m.body, "highlight": m.id == email.id}
                for m in shown
            ],
        }

    def application_response(session: Session, a: Application) -> dict:
        events = session.exec(select(Event).where(Event.application_id == a.id).order_by(Event.occurred_at)).all()
        row = AppRow(app=a, events=list(events), stage=a.current_stage)
        return application_json(row, *emails_for(session, [row]))

    def model_fallback(text: str) -> dict:
        """Ask the local model for company/role/location when the page has no structured data."""
        import ollama

        schema = {"type": "object", "properties": {"company": {"type": "string"}, "role": {"type": "string"},
                                                   "location": {"type": "string"}},
                  "required": ["company", "role", "location"]}
        reply = ollama.Client(host=settings.ollama_host).chat(
            model=settings.ollama_model, format=schema, options={"temperature": 0},
            messages=[{"role": "system", "content": "This is the text of a job posting. Reply with JSON: the hiring "
                                                    "company, the job title, and the location (empty string if absent)."},
                      {"role": "user", "content": text[:6000]}])
        return json.loads(reply.message.content or "{}")

    @app.post("/api/job-link/preview")
    def preview_job_link(body: JobLinkIn):
        """Read company, role, location… from a job posting link. Only runs when the user asks."""
        try:
            return read_job_page(body.url, model_fallback=model_fallback).to_json()
        except JobPageError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/applications", status_code=201)
    def create_application(body: ApplicationIn, session: Session = Depends(session_dep)):
        company = body.company.strip()
        if not company:
            raise HTTPException(422, "Company is required")
        job_url = clean_job_url(body.job_url)  # validate before anything is created
        when = datetime.combine(body.applied_on, datetime.min.time()) + timedelta(hours=12)
        a = apply_event(session, company=company, role=(body.role or "").strip() or None, stage="applied",
                        source=body.source, occurred_at=when, note="Added by hand")
        if body.stage != Stage.applied:
            apply_event(session, company=company, role=None, stage=body.stage.value, source=body.source,
                        occurred_at=when, application_id=a.id, note="Stage when added")
        if body.notes:
            a.notes = body.notes
        a.job_url = job_url
        session.commit()
        session.refresh(a)
        return application_response(session, a)

    @app.post("/api/applications/{app_id}/events", status_code=201)
    def log_update(app_id: int, body: UpdateIn, session: Session = Depends(session_dep)):
        a = session.get(Application, app_id)
        if not a:
            raise HTTPException(404, "Application not found")
        when = datetime.combine(body.occurred_on, datetime.min.time()) + timedelta(hours=12)
        apply_event(session, company=a.company_display, role=None, stage=body.stage.value, source=a.source,
                    occurred_at=when, application_id=a.id, note=body.note.strip() or "Logged by hand")
        session.commit()
        session.refresh(a)
        return application_response(session, a)

    @app.delete("/api/applications/{app_id}", status_code=204)
    def delete_application(app_id: int, session: Session = Depends(session_dep)):
        """Remove an application and its timeline. Linked emails stay stored as 'dismissed', which no
        sync or re-check ever revisits, so the application doesn't come back."""
        a = session.get(Application, app_id)
        if not a:
            raise HTTPException(404, "Application not found")
        for e in session.exec(select(Event).where(Event.application_id == app_id)).all():
            if e.email_id and (email := session.get(Email, e.email_id)):
                email.llm_status = "dismissed"
                session.add(email)
            session.delete(e)
        session.flush()
        forget_merges(session, app_id)
        session.delete(a)
        session.commit()

    # --- merging -------------------------------------------------------------
    def find_application(session: Session, app_id: int) -> Application:
        a = session.get(Application, app_id)
        if not a:
            raise HTTPException(404, "Application not found")
        return a

    def merged(session: Session, app_id: int, source_id: int, role: str | None) -> Application:
        if app_id == source_id:
            raise HTTPException(422, "Choose a different application to merge in")
        target, source = find_application(session, app_id), find_application(session, source_id)
        merge(session, target, source, role)
        return target

    @app.get("/api/applications/{app_id}/merge-preview")
    def preview_merge(app_id: int, source_id: int, role: str | None = None,
                      session: Session = Depends(session_dep)):
        """What the merge would produce. Nothing is saved."""
        result = application_response(session, merged(session, app_id, source_id, role))
        session.rollback()
        return result

    @app.post("/api/applications/{app_id}/merge")
    def merge_applications(app_id: int, body: MergeIn, session: Session = Depends(session_dep)):
        target = merged(session, app_id, body.source_id, body.role)
        session.commit()
        session.refresh(target)
        return application_response(session, target)

    @app.get("/api/applications/{app_id}/merges")
    def list_merges(app_id: int, session: Session = Depends(session_dep)):
        return [{"id": r.id, "company": r.source_company, "role": r.source_role,
                 "merged_at": r.created_at.isoformat()} for r in merge_records(session, app_id)]

    @app.post("/api/applications/{app_id}/unmerge")
    def unmerge_application(app_id: int, session: Session = Depends(session_dep)):
        target = find_application(session, app_id)
        restored = unmerge(session, target)
        if restored is None:
            raise HTTPException(409, "There is nothing to unmerge")
        session.commit()
        session.refresh(target)
        session.refresh(restored)
        return {"application": application_response(session, target),
                "restored": application_response(session, restored)}

    @app.patch("/api/applications/{app_id}")
    def patch_application(app_id: int, body: ApplicationPatch, session: Session = Depends(session_dep)):
        a = session.get(Application, app_id)
        if not a:
            raise HTTPException(404, "Application not found")
        if body.notes is not None:
            a.notes = body.notes
        if body.job_url is not None:
            a.job_url = clean_job_url(body.job_url)
        if body.role is not None:
            a.role_display, a.role_norm = body.role.strip(), normalize_role(body.role)
            recompute_category(session, a)
        if body.category is not None:
            a.category, a.category_manual = body.category, True
        elif body.category_auto:
            a.category_manual = False
            recompute_category(session, a)
        if body.stage is not None:
            a.current_stage = body.stage.value
            a.manual_override = True
        elif body.manual_override is False:
            a.manual_override = False
            recompute_stage(session, a)
        session.add(a)
        session.commit()
        session.refresh(a)
        events = session.exec(select(Event).where(Event.application_id == a.id).order_by(Event.occurred_at)).all()
        row = AppRow(app=a, events=list(events), stage=a.current_stage)
        return application_json(row, *emails_for(session, [row]))

    # --- review queue ---------------------------------------------------------
    @app.get("/api/review-queue")
    def review_queue(session: Session = Depends(session_dep)):
        items = session.exec(select(ReviewItem).where(ReviewItem.resolved == False)).all()  # noqa: E712
        account = get_state(session, "gmail_address")
        out = []
        for item in items:
            email = session.get(Email, item.email_id)
            out.append({
                "id": item.id,
                "reason": item.reason,
                "extracted": item.extracted,
                "candidates": [
                    {"id": a.id, "role": a.role_display, "stage": a.current_stage,
                     "first_seen": a.first_seen.isoformat()}
                    for cid in (item.extracted or {}).get("candidates", [])
                    if (a := session.get(Application, cid)) is not None
                ],
                "email": {
                    "id": email.id, "from": email.from_addr, "subject": email.subject,
                    "received_at": email.received_at.isoformat(), "snippet": email.snippet,
                    "body": gmail_client.clean_text(item.excerpt or email.snippet),
                    "gmail_url": None if email.id.startswith("seed-") else message_url(email.id, account),
                } if email else None,
            })
        return out

    @app.post("/api/review-queue/{item_id}/resolve")
    def resolve_review(item_id: int, body: ResolveIn, session: Session = Depends(session_dep)):
        item = session.get(ReviewItem, item_id)
        if not item or item.resolved:
            raise HTTPException(404, "Review item not found")
        email = session.get(Email, item.email_id)
        if body.action == "apply":
            if not body.company or not body.stage:
                raise HTTPException(422, "company and stage are required")
            target = session.get(Application, body.application_id) if body.application_id else None
            if body.application_id and target is None:
                raise HTTPException(404, "Application not found")
            apply_event(session, company=target.company_display if target else body.company, role=body.role,
                        stage=body.stage.value, source=body.source, occurred_at=email.received_at,
                        email_id=email.id, application_id=body.application_id)
            email.llm_status = "ok"
        else:
            email.llm_status = "not_job"
        item.resolved = True
        session.add(item)
        session.add(email)
        session.commit()
        return {"ok": True}

    # --- saved views ----------------------------------------------------------
    def _clear_default(session: Session, keep_id: int | None) -> None:
        for v in session.exec(select(SavedView).where(SavedView.is_default == True)).all():  # noqa: E712
            if v.id != keep_id:
                v.is_default = False
                session.add(v)

    def _name_taken(session: Session, name: str, exclude_id: int | None = None) -> bool:
        existing = session.exec(select(SavedView).where(SavedView.name == name)).first()
        return existing is not None and existing.id != exclude_id

    @app.get("/api/views")
    def list_views(session: Session = Depends(session_dep)):
        return [view_json(v) for v in session.exec(select(SavedView).order_by(SavedView.name)).all()]

    @app.post("/api/views", status_code=201)
    def create_view(body: ViewIn, session: Session = Depends(session_dep)):
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "Name is required")
        if _name_taken(session, name):
            raise HTTPException(409, f"A view named '{name}' already exists")
        view = SavedView(name=name, filters=body.filters.to_json(), is_default=body.is_default)
        session.add(view)
        session.flush()
        if view.is_default:
            _clear_default(session, view.id)
        session.commit()
        session.refresh(view)
        return view_json(view)

    @app.patch("/api/views/{view_id}")
    def patch_view(view_id: int, body: ViewPatch, session: Session = Depends(session_dep)):
        view = session.get(SavedView, view_id)
        if not view:
            raise HTTPException(404, "View not found")
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise HTTPException(422, "Name is required")
            if _name_taken(session, name, view.id):
                raise HTTPException(409, f"A view named '{name}' already exists")
            view.name = name
        if body.filters is not None:
            view.filters = body.filters.to_json()
        if body.is_default is not None:
            view.is_default = body.is_default
            if body.is_default:
                _clear_default(session, view.id)
        view.updated_at = utcnow()
        session.add(view)
        session.commit()
        session.refresh(view)
        return view_json(view)

    @app.delete("/api/views/{view_id}", status_code=204)
    def delete_view(view_id: int, session: Session = Depends(session_dep)):
        view = session.get(SavedView, view_id)
        if not view:
            raise HTTPException(404, "View not found")
        session.delete(view)
        session.commit()

    # --- sync -----------------------------------------------------------------
    @app.post("/api/sync", status_code=202)
    def start_sync(full: bool = False):
        started = runner.start(full=full)
        return {"started": started, "status": runner.status}

    @app.get("/api/sync/status")
    def sync_status():
        return runner.status

    @app.get("/api/sync/stream")
    async def sync_stream(request: Request):
        async def events():
            last = -1
            while not await request.is_disconnected():
                if runner.version != last:
                    last = runner.version
                    yield f"data: {json.dumps(runner.status)}\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    # --- UI -------------------------------------------------------------------
    if (STATIC_DIR / "index.html").is_file():
        app.mount("/", UIFiles(directory=STATIC_DIR, html=True), name="ui")
    else:
        @app.get("/", response_class=HTMLResponse, include_in_schema=False)
        def ui_missing():
            return ("<h2>UI not built</h2><p>Run <code>cd web &amp;&amp; npm install &amp;&amp; "
                    "npm run build</code>, then restart. API docs: <a href='/docs'>/docs</a></p>")

    return app
