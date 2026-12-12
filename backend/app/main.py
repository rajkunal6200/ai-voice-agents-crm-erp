"""Dashboard API.
Read-only over the call history the agent writes. The call record is local and
stays readable when HubSpot is down — which is exactly when you most want to
look at it.
The one CRM read is deliberate and narrow. A call row records the number that
*rang*, frozen at the time; the contact's number can change afterwards, and a
page showing only the frozen one disagrees with the CRM and reads as a bug. So
the list enriches rows with the contact's current details, in a single batch
request for the whole page, best-effort: if HubSpot is unreachable the rows
lose their current number and nothing else. Never let the CRM take the page
down with it.
Run with ``uv run uvicorn app.main:app --reload``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any, cast
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.base import RequestResponseEndpoint

from app.config import settings
from app.db import engine
from app.errors import AgentError, NotFoundError, UserFacingError, ValidationError
from app.observability.logging import configure_logging, get_logger
from app.observability.sentry import capture, init_error_reporting
from app.services import (
    agent_tests,
    appointment_links,
    audit,
    auth,
    calls,
    channels,
    companies,
    erp,
    escalations,
    human_agents,
    knowledge,
    phone_routes,
    scheduling,
)
from app.services.hubspot import HubSpotClient, hubspot_token_for_company

log = get_logger(__name__)
def _appointment_management_link(appointment_id: int, company_id: str) -> str | None:
    return appointment_links.management_url(appointment_id, company_id)


async def _wake_agent_worker() -> None:
    """Wake the on-demand Render worker before dispatching a browser test call."""
    worker_url = settings.agent_worker_url.strip().rstrip("/")
    if not worker_url:
        return

    deadline = asyncio.get_running_loop().time() + 120
    async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5)) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                response = await client.get(f"{worker_url}/")
                if response.status_code == 200 and response.text.strip() == "OK":
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(3)

    raise RuntimeError("The voice agent is still starting. Please try again in a moment.")


def _allowed_dashboard_origin(origin: str | None) -> bool:
    allowed = {
        item.strip()
        for item in settings.dashboard_allowed_origins.split(",")
        if item.strip()
    }
    return origin in allowed


def _dashboard_auth_error(request: Request, status_code: int, detail: str) -> JSONResponse:
    """Keep auth errors readable to the allowlisted cross-origin dashboard."""
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    origin = request.headers.get("origin")
    if _allowed_dashboard_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = cast(str, origin)
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers.add_vary_header("Origin")
    return response


def _set_dashboard_session_cookie(response: Response, token: str) -> None:
    """Set a partitioned cookie for cross-site dashboard-to-API requests."""
    secure = settings.environment not in {"development", "local"}
    response.set_cookie(
        "agent_dashboard_session",
        token,
        max_age=max(3600, min(settings.dashboard_session_hours, 168) * 3600),
        httponly=True,
        secure=secure,
        # The Render dashboard and API are treated as separate sites by
        # browsers. CHIPS keeps this credential scoped to this dashboard while
        # allowing credentialed API requests when third-party cookies are
        # blocked. Add the attribute manually: Starlette only supports its
        # ``partitioned`` argument on Python 3.14+, while Render runs 3.12.
        samesite="none" if secure else "lax",
        path="/api",
    )
    if secure:
        response.headers["set-cookie"] = f"{response.headers['set-cookie']}; Partitioned"


def _delete_dashboard_session_cookie(response: Response) -> None:
    secure = settings.environment not in {"development", "local"}
    response.delete_cookie(
        "agent_dashboard_session",
        path="/api",
        httponly=True,
        secure=secure,
        samesite="none" if secure else "lax",
    )
    if secure:
        response.headers["set-cookie"] = f"{response.headers['set-cookie']}; Partitioned"
async def _reminder_loop() -> None:
    while True:
        try:
            delivered = await scheduling.send_due_reminders()
            delivered += await channels.dispatch_ready_notifications()
            if delivered:
                log.info("notifications_dispatched", count=delivered)
        except Exception as exc:
            log.error("appointment_reminder_cycle_failed", error=str(exc))
        await asyncio.sleep(60)
async def _process_whatsapp_media_job(job: dict[str, Any]) -> None:
    job_id = int(job["job_id"])
    try:
        context = await channels.get_whatsapp_media_context(job_id)
        if context is None:
            state = await channels.finish_whatsapp_media_job(
                job_id=job_id, success=False, error="Conversation message was not found"
            )
            log.error("whatsapp_media_context_missing", job_id=job_id, status=state)
            return
        company = await companies.get_company(str(context["company_id"]))
        message_payload = context.get("message_payload") or {}
        if isinstance(message_payload, str):
            message_payload = json.loads(message_payload)
        phone_number_id = str(
            company.whatsapp_phone_number_id
            or message_payload.get("phone_number_id")
            or ""
        ) or None
        data, mime_type, _size = await channels.download_whatsapp_media(
            str(context["media_id"]), phone_number_id=phone_number_id
        )
        media_type = str(context["media_type"])
        filename = str(context.get("filename") or "document")
        if filename == "document" or "." not in filename:
            extensions = {
                "application/pdf": ".pdf",
                "text/plain": ".txt",
                "text/csv": ".csv",
                "application/json": ".json",
                "text/html": ".html",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
                    ".pptx"
                ),
            }
            filename = f"{filename}{extensions.get(mime_type, '')}"
        document_text: str | None = None
        if media_type == "audio":
            transcript = await channels.transcribe_whatsapp_audio(
                data,
                language="multi" if len(company.languages) > 1 else settings.stt_language,
            )
            prompt = transcript
            inbound_body = f"[Voice note transcript]\n{transcript}"
            processing_status = "transcribed"
        else:
            document_text = await channels.extract_whatsapp_document_text(data, filename)
            prompt = str(context.get("caption") or "").strip()
            if not prompt:
                prompt = (
                    "कृपया इस दस्तावेज़ का सारांश दें और इसकी मुख्य जानकारी बताएं।"
                    if str(context.get("language") or "en") == "hi"
                    else "Please summarize this document and highlight its key information."
                )
            inbound_body = f"[Document received: {filename}]\nExtracted text:\n{document_text}"
            processing_status = "extracted"
        await channels.update_whatsapp_media_message(
            company_id=company.id,
            message_id=str(context["message_id"]),
            body=inbound_body,
            processing_status=processing_status,
        )
        message = {
            "phone": str(context.get("customer_phone") or ""),
            "contact_name": str(context.get("customer_name") or ""),
            "message_id": str(context["message_id"]),
            "text": prompt,
            "message_type": media_type,
            "attachment_id": str(context["media_id"]),
            "filename": filename,
            "caption": str(context.get("caption") or ""),
            "phone_number_id": company.whatsapp_phone_number_id or "",
        }
        await _process_whatsapp_message(
            message,
            company,
            str(context["conversation_id"]),
            document_text=document_text,
        )
        await channels.finish_whatsapp_media_job(job_id=job_id, success=True)
    except Exception as exc:
        log.error("whatsapp_media_processing_failed", job_id=job_id, error=str(exc))
        state = await channels.finish_whatsapp_media_job(
            job_id=job_id, success=False, error=str(exc)
        )
        if state != "failed":
            return
        context = await channels.get_whatsapp_media_context(job_id)
        if context is None:
            return
        company = await companies.get_company(str(context["company_id"]))
        media_type = str(context["media_type"])
        filename = str(context.get("filename") or "document")
        fallback_text = (
            str(context.get("caption") or "Please review this voice note.")
            if media_type == "audio"
            else str(context.get("caption") or f"Please review the document {filename}.")
        )
        await channels.update_whatsapp_media_message(
            company_id=company.id,
            message_id=str(context["message_id"]),
            body=f"[Attachment could not be processed: {str(exc)[:300]}]",
            processing_status="failed",
        )
        message = {
            "phone": str(context.get("customer_phone") or ""),
            "contact_name": str(context.get("customer_name") or ""),
            "message_id": str(context["message_id"]),
            "text": fallback_text,
            "message_type": media_type,
            "attachment_id": str(context["media_id"]),
            "filename": filename,
            "caption": str(context.get("caption") or ""),
            "phone_number_id": company.whatsapp_phone_number_id or "",
        }
        try:
            await _process_whatsapp_message(
                message,
                company,
                str(context["conversation_id"]),
                force_escalation=True,
            )
        except Exception as followup_exc:
            log.error(
                "whatsapp_media_escalation_failed",
                job_id=job_id,
                error=str(followup_exc),
            )
async def _whatsapp_media_loop() -> None:
    while True:
        try:
            jobs = await channels.claim_whatsapp_media_jobs(limit=2)
            for job in jobs:
                await _process_whatsapp_media_job(job)
        except Exception as exc:
            log.error("whatsapp_media_worker_cycle_failed", error=str(exc))
        await asyncio.sleep(5)
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    init_error_reporting()
    log.info("api_starting")
    await auth.bootstrap_owner()
    reminder_task = asyncio.create_task(_reminder_loop())
    media_task = asyncio.create_task(_whatsapp_media_loop())
    try:
        yield
    finally:
        for task in (reminder_task, media_task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await engine.dispose()
        log.info("api_stopped")
app = FastAPI(title="Voice Agent Dashboard", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in settings.dashboard_allowed_origins.split(",")
        if origin.strip()
    ],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
    allow_credentials=True,
)
@app.middleware("http")
async def dashboard_authentication(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    """Require a role-bearing session for dashboard APIs; leave provider hooks public."""
    path = request.url.path
    public_paths = {
        "/api/health",
        "/api/auth/login",
        "/api/auth/me",
        "/api/auth/logout",
        "/api/auth/signup/otp",
        "/api/auth/signup",
        "/api/whatsapp/webhook",
    }
    if (
        not path.startswith("/api/")
        or path in public_paths
        or path.startswith("/api/public/appointments/")
        or request.method == "OPTIONS"
    ):
        response = await call_next(request)
        if path.startswith("/api/auth/"):
            response.headers["Cache-Control"] = "no-store"
        return response
    actor = await auth.session_user(request.cookies.get("agent_dashboard_session"))
    if actor is None:
        return _dashboard_auth_error(request, 401, "Sign in required")
    role = str(actor["role"])
    segments = path.strip("/").split("/")
    scoped_path_company = (
        segments[2]
        if len(segments) > 2 and segments[1] == "companies"
        else None
    )
    if role != "owner" and actor.get("company_id") and path != "/api/auth/password":
        requested_company = (
            scoped_path_company
            or request.query_params.get("company_id")
            or "default"
        )
        if path != "/api/companies" and requested_company != actor["company_id"]:
            return _dashboard_auth_error(request, 403, "Company access denied")
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if not _allowed_dashboard_origin(origin):
            return _dashboard_auth_error(request, 403, "Request origin denied")
        if path == "/api/auth/password":
            allowed = True
        elif path.startswith("/api/auth/users"):
            allowed = role in {"owner", "manager"}
        elif path.startswith("/api/conversations/"):
            allowed = role in {"owner", "manager", "support"}
        elif path.startswith("/api/escalations/") and path.endswith("/status"):
            allowed = role in {"owner", "manager", "support"}
        elif path.startswith("/api/human-agents/") and path.endswith("/availability"):
            allowed = role in {"owner", "manager", "support"}
        elif path.startswith("/api/unanswered-questions/") and path.endswith("/resolve"):
            allowed = role in {"owner", "manager", "support"}
        elif "/agent-test/" in path:
            allowed = role in {"owner", "manager", "support"}
        else:
            allowed = role in {"owner", "manager"}
        if not allowed:
            return _dashboard_auth_error(
                request, 403, "Role does not allow this action"
            )
    if path.startswith("/api/auth/users") and role not in {"owner", "manager"}:
        return _dashboard_auth_error(request, 403, "Manager role required")
    request.state.actor = actor
    response = await call_next(request)
    if path.startswith("/api/auth/"):
        response.headers["Cache-Control"] = "no-store"
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not path.startswith(
        "/api/public/appointments/"
    ):
        company_segments = path.strip("/").split("/")
        scoped_company = (
            company_segments[2]
            if len(company_segments) > 2 and company_segments[1] == "companies"
            else None
        )
        company_id = (
            scoped_company
            or request.query_params.get("company_id")
            or actor.get("company_id")
        )
        await audit.record_mutation(
            company_id=company_id,
            actor_user_id=cast(int, actor["id"]),
            actor_email=str(actor["email"]),
            action=f"{request.method} {path}",
            http_method=request.method,
            path=path,
            status_code=response.status_code,
        )
    return response
@app.exception_handler(NotFoundError)
async def _not_found(request: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": exc.message})
@app.exception_handler(ValidationError)
async def _validation_error(request: Request, exc: ValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": exc.message})
@app.exception_handler(AgentError)
async def _agent_error(request: Request, exc: AgentError) -> JSONResponse:
    log.error("api_error", path=request.url.path, reason=exc.message, **exc.context)
    capture(exc, path=request.url.path)
    return JSONResponse(status_code=502, content={"detail": exc.message})
@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
@app.post("/api/auth/login")
async def login(request: Request, payload: dict[str, Any]) -> Response:
    if not _allowed_dashboard_origin(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"detail": "Request origin denied"})
    actor = await auth.authenticate(
        str(payload.get("email", "")), str(payload.get("password", ""))
    )
    if actor is None:
        return JSONResponse(status_code=401, content={"detail": "Email or password is incorrect"})
    token = await auth.create_session(int(actor["id"]))
    response = JSONResponse(content={"user": actor})
    _set_dashboard_session_cookie(response, token)
    return response


@app.post("/api/auth/signup/otp")
async def request_signup_otp(request: Request, payload: dict[str, Any]) -> Response:
    if not _allowed_dashboard_origin(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"detail": "Request origin denied"})
    client_ip = request.client.host if request.client else "unknown"
    try:
        status = await auth.request_signup_otp(
            email=str(payload.get("email", "")), client_ip=client_ip
        )
    except auth.SignupUnavailableError as exc:
        return JSONResponse(status_code=503, content={"detail": str(exc)})
    if status == "throttled":
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many verification requests. Try again later."},
        )
    return JSONResponse(
        content={
            "status": "accepted",
            "message": "If this address can be registered, a verification code will be sent.",
        }
    )


@app.post("/api/auth/signup")
async def signup(request: Request, payload: dict[str, Any]) -> Response:
    if not _allowed_dashboard_origin(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"detail": "Request origin denied"})
    try:
        actor = await auth.complete_signup(
            email=str(payload.get("email", "")),
            code=str(payload.get("code", "")),
            password=str(payload.get("password", "")),
            workspace_name=str(payload.get("workspace_name", "")),
        )
    except ValidationError as exc:
        return JSONResponse(status_code=400, content={"detail": exc.message})
    if actor is None:
        return JSONResponse(
            status_code=400,
            content={"detail": "Verification code is invalid or expired."},
        )
    token = await auth.create_session(int(actor["id"]))
    response = JSONResponse(content={"user": actor})
    _set_dashboard_session_cookie(response, token)
    return response


@app.get("/api/auth/me")
async def current_dashboard_user(request: Request) -> dict[str, Any] | None:
    return await auth.session_user(request.cookies.get("agent_dashboard_session"))
@app.post("/api/auth/logout")
async def logout(request: Request) -> Response:
    if not _allowed_dashboard_origin(request.headers.get("origin")):
        return JSONResponse(status_code=403, content={"detail": "Request origin denied"})
    await auth.revoke_session(request.cookies.get("agent_dashboard_session"))
    response = JSONResponse(content={"status": "signed_out"})
    _delete_dashboard_session_cookie(response)
    return response
@app.post("/api/auth/password")
async def change_dashboard_password(
    request: Request, payload: dict[str, Any]
) -> Any:
    new_password = str(payload.get("new_password", ""))
    if len(new_password) < 12:
        return JSONResponse(
            status_code=400,
            content={"detail": "Password must be at least 12 characters"},
        )
    changed = await auth.change_password(
        user_id=int(request.state.actor["id"]),
        current_password=str(payload.get("current_password", "")),
        new_password=new_password,
    )
    if not changed:
        return JSONResponse(
            status_code=400, content={"detail": "Current password is incorrect"}
        )
    return {"status": "password_changed"}
@app.get("/api/auth/users")
async def dashboard_users(
    request: Request, company_id: str | None = None
) -> list[dict[str, Any]]:
    actor = request.state.actor
    scope = actor.get("company_id") or company_id
    return await auth.list_users(company_id=scope)
@app.post("/api/auth/users")
async def create_dashboard_user(
    request: Request, payload: dict[str, Any]
) -> Any:
    actor = request.state.actor
    requested_company = str(payload.get("company_id") or "")
    if actor["role"] != "owner" and requested_company != actor.get("company_id"):
        return JSONResponse(status_code=403, content={"detail": "Company access denied"})
    role = str(payload.get("role", "support"))
    if actor["role"] == "manager" and role not in {"support", "auditor"}:
        return JSONResponse(
            status_code=403,
            content={"detail": "Managers can add support staff or auditors"},
        )
    company_id = requested_company or None
    if company_id:
        await companies.get_company(company_id)
    return await auth.create_user(
        email=str(payload.get("email", "")),
        password=str(payload.get("password", "")),
        role=role,
        company_id=company_id,
    )
@app.post("/api/auth/users/{user_id}/active")
async def set_dashboard_user_active(
    request: Request, user_id: int, payload: dict[str, Any]
) -> Any:
    actor = request.state.actor
    active = bool(payload.get("active", False))
    if user_id == int(actor["id"]):
        return JSONResponse(
            status_code=400, content={"detail": "You cannot disable your own account"}
        )
    updated = await auth.set_user_active(
        user_id=user_id,
        active=active,
        company_id=actor.get("company_id"),
        actor_role=str(actor["role"]),
    )
    if not updated:
        return JSONResponse(status_code=404, content={"detail": "User not found"})
    return {"active": active}
@app.get("/api/stats")
async def get_stats(company_id: str = "default") -> dict[str, Any]:
    return await calls.stats(company_id=company_id)
async def _current_contacts(
    contact_ids: list[str], *, company_id: str
) -> dict[str, Any]:
    """Current CRM details for the rows on this page, or nothing.
    Best-effort by design: the call history is local precisely so it survives
    the CRM being down, and enriching it must not undo that.
    """
    unique = sorted({cid for cid in contact_ids if cid})
    token = hubspot_token_for_company(company_id)
    if not unique or not token:
        return {}
    client = HubSpotClient(access_token=token)
    try:
        return await client.batch_read_contacts(unique)
    except Exception as exc:
        log.warning("crm_enrichment_failed", error=str(exc), contacts=len(unique))
        return {}
    finally:
        await client.aclose()
@app.get("/api/calls")
async def list_calls(
    limit: int = 50, offset: int = 0, company_id: str = "default"
) -> list[dict[str, Any]]:
    rows = await calls.list_calls(
        limit=min(limit, 200), offset=offset, company_id=company_id
    )
    produced = await calls.outcomes([row.call_id for row in rows])
    contacts = await _current_contacts(
        [row.hubspot_contact_id or "" for row in rows], company_id=company_id
    )
    enriched: list[dict[str, Any]] = []
    for row in rows:
        contact = contacts.get(row.hubspot_contact_id or "")
        enriched.append(
            {
                **vars(row),
                "outcomes": produced.get(row.call_id, []),
                "crm_phone": contact.phone if contact else None,
                "crm_name": contact.display_name if contact else None,
            }
        )
    return enriched
@app.get("/api/calls/{call_id}")
async def get_call(call_id: str, company_id: str = "default") -> dict[str, Any]:
    return vars(await calls.get_call(call_id, company_id=company_id))
@app.get("/api/calls/{call_id}/events")
async def get_call_events(
    call_id: str, company_id: str = "default"
) -> list[dict[str, Any]]:
    await calls.get_call(call_id, company_id=company_id)
    return await calls.get_events(call_id, company_id=company_id)
@app.get("/api/errors")
async def list_errors(limit: int = 50, company_id: str = "default") -> list[dict[str, Any]]:
    return await calls.recent_errors(limit=min(limit, 200), company_id=company_id)
@app.get("/api/customer-feedback")
async def list_customer_feedback(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await calls.list_customer_feedback(
        company_id=company_id, limit=limit
    )
@app.get("/api/audit", response_model=None)
async def list_audit_events(
    request: Request, company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]] | JSONResponse:
    await companies.get_company(company_id)
    actor = request.state.actor
    if actor.get("company_id") and actor["company_id"] != company_id:
        return JSONResponse(status_code=403, content={"detail": "Company access denied"})
    return await audit.list_events(company_id=company_id, limit=limit)
@app.get("/api/companies")
async def list_companies(request: Request) -> list[dict[str, Any]]:
    actor = request.state.actor
    rows = await companies.list_companies()
    if actor.get("company_id"):
        rows = [company for company in rows if company.id == actor["company_id"]]
    return [
        {
            **vars(company),
            "crm_configured": bool(hubspot_token_for_company(company.id)),
        }
        for company in rows
    ]
@app.post("/api/companies")
async def create_company(request: Request, payload: dict[str, Any]) -> Any:
    actor = request.state.actor
    company_id = str(payload["id"])
    if actor["role"] != "owner":
        if actor.get("company_id") != company_id:
            return JSONResponse(status_code=403, content={"detail": "Company access denied"})
        await companies.get_company(company_id)
    company = await companies.create_company(
        id=company_id,
        name=str(payload["name"]),
        slug=str(payload["slug"]),
        industry=str(payload.get("industry", "general")),
        phone_number=payload.get("phone_number"),
        whatsapp_number=payload.get("whatsapp_number"),
        whatsapp_phone_number_id=payload.get("whatsapp_phone_number_id"),
        google_calendar_id=payload.get("google_calendar_id"),
        google_calendars=payload.get("google_calendars"),
        appointment_location=payload.get("appointment_location"),
        meeting_url=payload.get("meeting_url"),
        timezone=str(payload.get("timezone", "Asia/Kolkata")),
        languages=payload.get("languages"),
        greeting=payload.get("greeting"),
        instructions=str(payload.get("instructions", "")),
        escalation_phone=payload.get("escalation_phone"),
        escalation_email=payload.get("escalation_email"),
    )
    return vars(company)


@app.get("/api/companies/{company_id}/phone-routes")
async def list_company_phone_routes(company_id: str) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await phone_routes.list_company_phone_routes(company_id=company_id)


@app.post("/api/companies/{company_id}/phone-routes")
async def add_company_phone_route(
    company_id: str, payload: dict[str, Any]
) -> Any:
    await companies.get_company(company_id)
    try:
        return await phone_routes.configure_company_phone_route(
            company_id=company_id,
            phone_number=str(payload.get("phone_number", "")),
        )
    except phone_routes.PhoneRouteConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except phone_routes.PhoneRouteUnavailableError as exc:
        return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.delete("/api/companies/{company_id}/phone-routes/{route_id}")
async def delete_company_phone_route(company_id: str, route_id: int) -> Any:
    await companies.get_company(company_id)
    try:
        removed = await phone_routes.remove_company_phone_route(
            company_id=company_id, route_id=route_id
        )
    except phone_routes.PhoneRouteConflictError as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except phone_routes.PhoneRouteUnavailableError as exc:
        return JSONResponse(status_code=502, content={"detail": str(exc)})
    if not removed:
        return JSONResponse(status_code=404, content={"detail": "Phone route not found"})
    return {"removed": True}


@app.get("/api/companies/{company_id}/agent-test")
async def get_agent_test(company_id: str) -> dict[str, Any]:
    await companies.get_company(company_id)
    return await agent_tests.get_test_snapshot(company_id=company_id)


@app.post("/api/companies/{company_id}/agent-test/start")
async def start_agent_test(company_id: str) -> Any:
    await companies.get_company(company_id)
    if not (settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret):
        return JSONResponse(
            status_code=503,
            content={
                "detail": (
                    "Browser test calls need LIVEKIT_URL, LIVEKIT_API_KEY, and "
                    "LIVEKIT_API_SECRET on the backend."
                )
            },
        )
    try:
        await _wake_agent_worker()
    except RuntimeError as exc:
        return JSONResponse(status_code=503, content={"detail": str(exc)})
    from livekit import api

    reservation: dict[str, Any] | None = None
    lk: Any = None
    room_created = False
    try:
        company = await companies.get_company(company_id)
        reservation = await agent_tests.reserve_test_session(company=company)
        lk = api.LiveKitAPI(
            url=settings.livekit_url,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
        await lk.room.create_room(
            api.CreateRoomRequest(
                name=reservation["room_name"],
                empty_timeout=60,
                max_participants=2,
            )
        )
        room_created = True
        from agent.main import AGENT_NAME

        await lk.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=AGENT_NAME,
                room=reservation["room_name"],
                metadata=json.dumps(
                    {
                        "company_id": reservation["sandbox_company_id"],
                        "test_session_id": str(reservation["session_id"]),
                    }
                ),
            )
        )
        token = (
            api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity(f"dashboard-test-{reservation['session_id']}")
            .with_name("Agent test call")
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=reservation["room_name"],
                    can_publish=True,
                    can_subscribe=True,
                    can_publish_data=False,
                    can_publish_sources=["microphone"],
                    can_update_own_metadata=False,
                )
            )
            .with_ttl(timedelta(seconds=reservation["allocated_seconds"] + 120))
            .to_jwt()
        )
        livekit_url = settings.livekit_url
        if livekit_url.startswith("https://"):
            livekit_url = "wss://" + livekit_url.removeprefix("https://")
        elif livekit_url.startswith("http://"):
            livekit_url = "ws://" + livekit_url.removeprefix("http://")
        return {
            "session_id": str(reservation["session_id"]),
            "room_name": reservation["room_name"],
            "token": token,
            "livekit_url": livekit_url,
            "remaining_seconds": reservation["allocated_seconds"],
        }
    except agent_tests.AgentTestAlreadyRunning as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    except agent_tests.AgentTestLimitReached as exc:
        return JSONResponse(status_code=403, content={"detail": str(exc)})
    except Exception:
        log.exception("agent_test_start_failed", company_id=company_id)
        if reservation:
            await agent_tests.finish_test_session(
                session_id=str(reservation["session_id"]), status="failed"
            )
        if room_created and lk is not None and reservation:
            try:
                await lk.room.delete_room(
                    api.DeleteRoomRequest(room=reservation["room_name"])
                )
            except Exception:
                pass
        return JSONResponse(
            status_code=502,
            content={
                "detail": (
                    "Could not start the browser test call. Check the LiveKit agent "
                    "and server configuration."
                )
            },
        )
    finally:
        if lk is not None:
            await lk.aclose()


@app.post("/api/companies/{company_id}/agent-test/stop")
async def stop_agent_test(company_id: str) -> dict[str, bool]:
    await companies.get_company(company_id)
    active = await agent_tests.test_session_for_stop(company_id=company_id)
    if not active:
        return {"stopped": False}
    await agent_tests.finish_test_session(session_id=str(active["id"]))
    if settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret:
        from livekit import api

        lk = api.LiveKitAPI(
            url=settings.livekit_url,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
        try:
            await lk.room.delete_room(api.DeleteRoomRequest(room=str(active["room_name"])))
        except Exception as exc:
            log.info("agent_test_room_already_closed", error=str(exc))
        finally:
            await lk.aclose()
    return {"stopped": True}


@app.get("/api/companies/{company_id}")
async def get_company(company_id: str) -> dict[str, Any]:
    company = await companies.get_company(company_id)
    return {
        **vars(company),
        "crm_configured": bool(hubspot_token_for_company(company.id)),
    }
@app.get("/api/companies/{company_id}/products")
async def list_company_products(company_id: str) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return [vars(item) for item in await erp.list_catalogue(company_id=company_id)]
@app.post("/api/companies/{company_id}/products")
async def save_company_product(
    company_id: str, payload: dict[str, Any]
) -> Any:
    await companies.get_company(company_id)
    sku = str(payload.get("sku", "")).strip()
    name = str(payload.get("name", "")).strip()
    raw_price = payload.get("price_cents")
    raw_stock = payload.get("stock_qty")
    if any(
        value is None
        or isinstance(value, bool)
        or (isinstance(value, float) and not value.is_integer())
        for value in (raw_price, raw_stock)
    ):
        return JSONResponse(
            status_code=400,
            content={"detail": "Price and stock must be whole-number values"},
        )
    try:
        price_cents = int(cast(int | float | str, raw_price))
        stock_qty = int(cast(int | float | str, raw_stock))
    except (TypeError, ValueError):
        return JSONResponse(
            status_code=400,
            content={"detail": "Price and stock must be whole-number values"},
        )
    if not sku or not name or price_cents < 0 or stock_qty < 0:
        return JSONResponse(
            status_code=400,
            content={"detail": "SKU, name, non-negative price, and stock are required"},
        )
    item = await erp.save_product(
        company_id=company_id,
        sku=sku,
        name=name,
        price_cents=price_cents,
        stock_qty=stock_qty,
    )
    return vars(item)
@app.delete("/api/companies/{company_id}/products/{sku}")
async def delete_company_product(company_id: str, sku: str) -> Any:
    await companies.get_company(company_id)
    if not await erp.delete_product(company_id=company_id, sku=sku):
        return JSONResponse(
            status_code=409,
            content={"detail": "Product is missing or has order history"},
        )
    return {"deleted": True}
@app.get("/api/companies/{company_id}/orders")
async def list_company_orders(
    company_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return [
        vars(order)
        for order in await erp.list_orders(
            company_id=company_id, limit=max(1, min(limit, 200))
        )
    ]
@app.post("/api/companies/{company_id}/orders/{order_ref}/payment")
async def update_company_order_payment(
    company_id: str, order_ref: str, payload: dict[str, Any]
) -> Any:
    company = await companies.get_company(company_id)
    status = payload.get("payment_status")
    invoice_url = payload.get("invoice_url")
    if not isinstance(status, str):
        return JSONResponse(
            status_code=400,
            content={"detail": "Payment status is required"},
        )
    if invoice_url is not None and not isinstance(invoice_url, str):
        return JSONResponse(
            status_code=400,
            content={"detail": "Invoice URL must be text"},
        )
    previous = await erp.get_order(order_ref, company_id=company_id)
    order = await erp.update_order_payment(
        company_id=company_id,
        order_ref=order_ref,
        payment_status=status,
        invoice_url=invoice_url,
    )
    if (
        previous.payment_status != order.payment_status
        or previous.invoice_url != order.invoice_url
    ):
        await channels.notify_company_status(
            company_id=company.id,
            subject=f"Order payment updated — {order.order_ref}",
            body=(
                f"Order: {order.order_ref}\n"
                f"Payment status: {previous.payment_status} → {order.payment_status}\n"
                f"Order status: {order.status}\n"
                f"Total: ${order.total_cents / 100:,.2f}\n"
                f"Tracking: {order.tracking_ref or 'Not available'}\n"
                f"ETA: {order.eta or 'Not available'}\n"
                f"Invoice: {order.invoice_url or 'Not provided'}"
            ),
        )
    return vars(order)
@app.post("/api/companies/{company_id}/orders/{order_ref}/status")
async def update_company_order_status(
    company_id: str, order_ref: str, payload: dict[str, Any]
) -> Any:
    company = await companies.get_company(company_id)
    status = payload.get("status")
    if not isinstance(status, str) or status.strip().lower() not in {
        "processing", "shipped", "delivered", "cancelled"
    }:
        return JSONResponse(
            status_code=400,
            content={
                "detail": "Status must be processing, shipped, delivered, or cancelled"
            },
        )
    previous = await erp.get_order(order_ref, company_id=company_id)
    order = await erp.update_order_status(
        company_id=company_id, order_ref=order_ref, status=status
    )
    if previous.status != order.status:
        await channels.notify_company_status(
            company_id=company.id,
            subject=f"Order status updated — {order.order_ref}",
            body=(
                f"Order: {order.order_ref}\n"
                f"Previous status: {previous.status}\n"
                f"New status: {order.status}\n"
                f"Payment status: {order.payment_status}\n"
                f"Total: ${order.total_cents / 100:,.2f}\n"
                f"Tracking: {order.tracking_ref or 'Not available'}\n"
                f"ETA: {order.eta or 'Not available'}"
            ),
        )
    return vars(order)
@app.get("/api/appointments/slots")
async def appointment_slots(
    company_id: str = "default", limit: int = 4, date: str | None = None
) -> list[dict[str, Any]]:
    company = await companies.get_company(company_id)
    on_or_after = None
    if date:
        on_or_after = datetime.fromisoformat(date)
    slots = await scheduling.available_slots(
        company_id=company_id,
        limit=min(limit, 20),
        on_or_after=on_or_after,
        timezone=company.timezone,
        google_calendar_id=company.google_calendar_id,
        google_calendars=company.google_calendars,
    )
    return [
        {
            "slot_id": index,
            "when": slot.spoken,
            "starts_at": slot.starts_at.isoformat(),
            "calendar_id": slot.calendar_id,
            "calendar_name": slot.calendar_name,
        }
        for index, slot in enumerate(slots, start=1)
    ]
@app.post("/api/appointments")
async def create_appointment(request: Request, payload: dict[str, Any]) -> Any:
    starts_at = datetime.fromisoformat(str(payload["starts_at"]))
    company_id = str(payload.get("company_id") or "default")
    actor = getattr(request.state, "actor", None)
    if actor and actor.get("company_id") and company_id != actor["company_id"]:
        return JSONResponse(status_code=403, content={"detail": "Company access denied"})
    company = await companies.get_company(company_id)
    appointment_timezone = company.timezone
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=ZoneInfo(appointment_timezone))
    appointment = await scheduling.book(
        starts_at=starts_at,
        call_id=payload.get("call_id"),
        notes=payload.get("notes"),
        company_id=company.id,
        customer_name=payload.get("customer_name"),
        customer_phone=payload.get("customer_phone"),
        customer_email=payload.get("customer_email"),
        timezone=appointment_timezone,
        calendar_id=payload.get("calendar_id"),
        calendar_name=payload.get("calendar_name"),
    )
    local_time = appointment.starts_at.astimezone(ZoneInfo(appointment_timezone))
    staff = f" with {appointment.calendar_name}" if appointment.calendar_name else ""
    appointment_details = "\n".join(
        line for line in (
            f"Location: {company.appointment_location}" if company.appointment_location else "",
            f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
        ) if line
    )
    details_block = f"\n{appointment_details}" if appointment_details else ""
    confirmation = (
        f"Appointment confirmed with {company.name}{staff} for "
        f"{local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}.{details_block}"
    )
    manage_link = _appointment_management_link(appointment.id, company.id)
    if manage_link:
        confirmation += f"\nCancel or reschedule: {manage_link}"
    notification_ids: list[int] = []
    if payload.get("customer_email"):
        notification_ids.append(await channels.queue_notification(
            channel="email",
            recipient=str(payload["customer_email"]),
            subject=f"Appointment confirmation — {company.name}",
            body=confirmation,
            company_id=company.id,
            appointment_id=appointment.id,
        ))
    company_status = await channels.notify_company_status(
        company_id=company.id,
        appointment_id=appointment.id,
        subject=f"Appointment booked — {company.name}",
        body=(
            f"Appointment ID: {appointment.id}\n"
            f"Customer: {payload.get('customer_name') or 'Not provided'}\n"
            f"Phone: {payload.get('customer_phone') or 'Not provided'}\n"
            f"Email: {payload.get('customer_email') or 'Not provided'}\n"
            f"When: {local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}\n"
            f"Staff calendar: {appointment.calendar_name or 'Not assigned'}\n"
            f"Notes: {payload.get('notes') or 'None'}"
        ),
    )
    if payload.get("customer_phone"):
        notification_ids.append(await channels.queue_notification(
            channel="sms",
            recipient=str(payload["customer_phone"]),
            body=confirmation,
            company_id=company.id,
            appointment_id=appointment.id,
        ))
        if company.whatsapp_phone_number_id or (
            company.id == "default" and settings.whatsapp_phone_number_id
        ):
            notification_ids.append(await channels.queue_notification(
                channel="whatsapp",
                recipient=str(payload["customer_phone"]),
                body=confirmation,
                company_id=company.id,
                appointment_id=appointment.id,
            ))
    delivery = {
        str(notification_id): await channels.dispatch_notification(notification_id)
        for notification_id in notification_ids
    }
    delivery["company_email"] = company_status
    return {
        "appointment_id": appointment.id,
        "starts_at": appointment.starts_at.isoformat(),
        "calendar_name": appointment.calendar_name,
        "confirmed": True,
        "notifications": delivery,
    }
async def _notify_appointment_change(
    *, company: companies.Company, appointment: dict[str, Any], body: str,
    subject: str, include_management_link: bool = True,
) -> dict[str, str]:
    if include_management_link:
        manage_link = _appointment_management_link(int(appointment["id"]), company.id)
        if manage_link:
            body += f"\nCancel or reschedule: {manage_link}"
    ids: list[int] = []
    if appointment.get("customer_email"):
        ids.append(await channels.queue_notification(
            channel="email",
            recipient=str(appointment["customer_email"]),
            subject=subject,
            body=body,
            company_id=company.id,
            appointment_id=int(appointment["id"]),
        ))
    if appointment.get("customer_phone"):
        ids.append(await channels.queue_notification(
            channel="sms",
            recipient=str(appointment["customer_phone"]),
            body=body,
            company_id=company.id,
            appointment_id=int(appointment["id"]),
        ))
        if company.whatsapp_phone_number_id or (
            company.id == "default" and settings.whatsapp_phone_number_id
        ):
            ids.append(await channels.queue_notification(
                channel="whatsapp",
                recipient=str(appointment["customer_phone"]),
                body=body,
                company_id=company.id,
                appointment_id=int(appointment["id"]),
            ))
    delivery = {
        str(notification_id): await channels.dispatch_notification(notification_id)
        for notification_id in ids
    }
    delivery["company_email"] = await channels.notify_company_status(
        company_id=company.id,
        appointment_id=int(appointment["id"]),
        conversation_id=appointment.get("conversation_id"),
        subject=subject,
        body=(
            f"Appointment ID: {appointment['id']}\n"
            f"Customer: {appointment.get('customer_name') or 'Not provided'}\n"
            f"Phone: {appointment.get('customer_phone') or 'Not provided'}\n"
            f"Email: {appointment.get('customer_email') or 'Not provided'}\n"
            f"Change: {body}"
        ),
    )
    return delivery
def _public_appointment_page(title: str, content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        status_code=status_code,
        headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
        content=(
            "<!doctype html><html lang='en'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)}</title>"
            "<style>body{margin:0;background:#f4f6fa;color:#182230;"
            "font:16px/1.5 system-ui,sans-serif}"
            ".card{max-width:540px;margin:8vh auto;padding:32px;background:white;"
            "border:1px solid #e2e8f0;"
            "border-radius:18px;box-shadow:0 18px 55px #1b2b4412}h1{font-size:25px;margin:0 0 8px}"
            ".muted{color:#667085}form{margin-top:22px}label{display:block;font-weight:600;margin-bottom:8px}"
            "select{width:100%;padding:12px;border:1px solid #cbd5e1;"
            "border-radius:9px;background:#fff}"
            "button{padding:11px 16px;border:0;border-radius:9px;"
            "background:#234f86;color:white;font-weight:650;cursor:pointer}"
            ".cancel{background:#fff;color:#a42a2a;border:1px solid #e5b9b9}"
            "</style><main class='card'>"
            f"<h1>{escape(title)}</h1>{content}</main></html>"
        ),
    )
async def _public_appointment_context(
    token: str,
) -> tuple[str, companies.Company, dict[str, Any]] | None:
    verified = appointment_links.verify_management_token(token)
    if verified is None:
        return None
    appointment_id, company_id = verified
    try:
        company = await companies.get_company(company_id)
    except NotFoundError:
        return None
    appointment = await scheduling.get_appointment(
        appointment_id=appointment_id, company_id=company_id
    )
    if appointment is None or appointment["starts_at"] <= datetime.now(UTC):
        return None
    return company_id, company, appointment
@app.get("/api/public/appointments/{token}", response_class=HTMLResponse)
async def public_appointment_management(token: str) -> HTMLResponse:
    context = await _public_appointment_context(token)
    if context is None:
        return _public_appointment_page(
            "Appointment unavailable",
            "<p class='muted'>This appointment is no longer available for changes.</p>",
            404,
        )
    company_id, company, appointment = context
    local_time = appointment["starts_at"].astimezone(ZoneInfo(company.timezone))
    slots = await scheduling.available_slots(
        company_id=company_id,
        limit=20,
        timezone=company.timezone,
        google_calendar_id=company.google_calendar_id,
        google_calendars=company.google_calendars,
    )
    options = "".join(
        "<option value='" + escape(json.dumps({
            "starts_at": slot.starts_at.isoformat(),
            "calendar_id": slot.calendar_id,
            "calendar_name": slot.calendar_name,
        }, separators=(",", ":")), quote=True) + "'>"
        + escape(slot.spoken) + "</option>"
        for slot in slots
    )
    display = escape(local_time.strftime("%A, %d %B %Y at %-I:%M %p %Z"))
    safe_token = escape(token, quote=True)
    current = f"<p class='muted'>{escape(company.name)} · Current time: {display}</p>"
    if slots:
        content = (
            current
            + "<form method='post' action='/api/public/appointments/" + safe_token + "/reschedule'>"
            + "<label for='slot'>Choose a new available time</label>"
            + (
                f"<select id='slot' name='slot' required><option value='' disabled "
                f"selected>Select a time</option>{options}</select>"
            )
            + "<p><button type='submit'>Reschedule appointment</button></p></form>"
            + "<form method='post' action='/api/public/appointments/" + safe_token + "/cancel'>"
            + "<button class='cancel' type='submit'>Cancel appointment</button></form>"
        )
    else:
        content = (
            current
            + (
                "<p class='muted'>No new appointment times are available right now. "
                "Contact the company for help.</p>"
            )
            + "<form method='post' action='/api/public/appointments/" + safe_token + "/cancel'>"
            + "<button class='cancel' type='submit'>Cancel appointment</button></form>"
        )
    return _public_appointment_page("Manage your appointment", content)
@app.post("/api/public/appointments/{token}/cancel", response_class=HTMLResponse)
async def public_cancel_appointment(token: str) -> HTMLResponse:
    context = await _public_appointment_context(token)
    if context is None:
        return _public_appointment_page(
            "Appointment unavailable",
            "<p class='muted'>This appointment is no longer available for changes.</p>",
            404,
        )
    company_id, company, appointment = context
    if not await scheduling.cancel(
        appointment_id=int(appointment["id"]), company_id=company_id
    ):
        return _public_appointment_page(
            "Appointment unavailable",
            "<p class='muted'>This appointment is no longer available for changes.</p>",
            409,
        )
    local_time = appointment["starts_at"].astimezone(ZoneInfo(company.timezone))
    body = (
        f"Your appointment with {company.name} on "
        f"{local_time.strftime('%A, %d %B at %-I:%M %p %Z')} was cancelled."
    )
    await _notify_appointment_change(
        company=company,
        appointment=appointment,
        body=body,
        subject=f"Appointment cancelled — {company.name}",
        include_management_link=False,
    )
    return _public_appointment_page(
        "Appointment cancelled",
        f"<p class='muted'>Your appointment with {escape(company.name)} has been cancelled.</p>",
    )
@app.post("/api/public/appointments/{token}/reschedule", response_class=HTMLResponse)
async def public_reschedule_appointment(token: str, request: Request) -> HTMLResponse:
    context = await _public_appointment_context(token)
    if context is None:
        return _public_appointment_page(
            "Appointment unavailable",
            "<p class='muted'>This appointment is no longer available for changes.</p>",
            404,
        )
    company_id, company, appointment = context
    form = await request.form()
    try:
        slot_data = json.loads(str(form.get("slot") or ""))
        starts_at = datetime.fromisoformat(str(slot_data["starts_at"]))
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return _public_appointment_page(
            "Choose another time",
            (
                "<p class='muted'>That time could not be read. Please reopen the "
                "appointment link and choose again.</p>"
            ),
            400,
        )
    available = await scheduling.available_slots(
        company_id=company_id,
        limit=20,
        timezone=company.timezone,
        google_calendar_id=company.google_calendar_id,
        google_calendars=company.google_calendars,
    )
    if not any(
        slot.starts_at == starts_at and slot.calendar_id == slot_data.get("calendar_id")
        for slot in available
    ):
        return _public_appointment_page(
            "That time is no longer available",
            (
                "<p class='muted'>Please reopen the appointment link and choose a "
                "current available time.</p>"
            ),
            409,
        )
    try:
        moved = await scheduling.reschedule(
            appointment_id=int(appointment["id"]),
            company_id=company_id,
            starts_at=starts_at,
            calendar_id=slot_data.get("calendar_id"),
            calendar_name=slot_data.get("calendar_name"),
        )
    except UserFacingError:
        moved = None
    if moved is None:
        return _public_appointment_page(
            "That time is no longer available",
            (
                "<p class='muted'>Please reopen the appointment link and choose a "
                "current available time.</p>"
            ),
            409,
        )
    local_time = moved.starts_at.astimezone(ZoneInfo(company.timezone))
    body = (
        f"Your appointment with {company.name} has been rescheduled to "
        f"{local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}."
    )
    await _notify_appointment_change(
        company=company,
        appointment=appointment,
        body=body,
        subject=f"Appointment rescheduled — {company.name}",
    )
    return _public_appointment_page(
        "Appointment rescheduled",
        (
            f"<p class='muted'>Your appointment with {escape(company.name)} is now "
            f"{escape(local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z'))}.</p>"
        ),
    )
@app.post("/api/appointments/{appointment_id}/cancel")
async def cancel_appointment(
    appointment_id: int, company_id: str = "default"
) -> dict[str, Any]:
    company = await companies.get_company(company_id)
    appointment = await scheduling.get_appointment(
        appointment_id=appointment_id, company_id=company_id
    )
    if appointment is None:
        raise NotFoundError("Confirmed appointment not found", appointment_id=appointment_id)
    if not await scheduling.cancel(appointment_id=appointment_id, company_id=company_id):
        raise NotFoundError("Confirmed appointment not found", appointment_id=appointment_id)
    local_time = appointment["starts_at"].astimezone(
        ZoneInfo(str(appointment["timezone"] or company.timezone))
    )
    staff = f" with {appointment['calendar_name']}" if appointment.get("calendar_name") else ""
    body = (
        f"Your appointment with {company.name}{staff} on "
        f"{local_time.strftime('%A, %d %B at %-I:%M %p %Z')} was cancelled."
    )
    delivery = await _notify_appointment_change(
        company=company,
        appointment=appointment,
        body=body,
        subject=f"Appointment cancelled — {company.name}",
        include_management_link=False,
    )
    return {"cancelled": True, "notifications": delivery}
@app.post("/api/appointments/{appointment_id}/no-show")
async def mark_appointment_no_show(
    appointment_id: int, company_id: str = "default"
) -> dict[str, Any]:
    company = await companies.get_company(company_id)
    appointment = await scheduling.get_appointment(
        appointment_id=appointment_id, company_id=company_id
    )
    if appointment is None or appointment["starts_at"] >= datetime.now(UTC):
        raise NotFoundError("Past confirmed appointment not found", appointment_id=appointment_id)
    if not await scheduling.mark_no_show(
        appointment_id=appointment_id, company_id=company_id
    ):
        raise NotFoundError("Past confirmed appointment not found", appointment_id=appointment_id)
    body = (
        f"We missed you at your appointment with {company.name}. "
        "Contact us if you would like to arrange another time."
    )
    delivery = await _notify_appointment_change(
        company=company,
        appointment=appointment,
        body=body,
        subject=f"Missed appointment — {company.name}",
        include_management_link=False,
    )
    return {"no_show": True, "notifications": delivery}
@app.post("/api/appointments/{appointment_id}/reschedule")
async def reschedule_appointment(
    appointment_id: int, payload: dict[str, Any], company_id: str = "default"
) -> dict[str, Any]:
    company = await companies.get_company(company_id)
    appointment = await scheduling.get_appointment(
        appointment_id=appointment_id, company_id=company_id
    )
    if appointment is None:
        raise NotFoundError("Confirmed appointment not found", appointment_id=appointment_id)
    starts_at = datetime.fromisoformat(str(payload["starts_at"]))
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=ZoneInfo(company.timezone))
    moved = await scheduling.reschedule(
        appointment_id=appointment_id,
        company_id=company_id,
        starts_at=starts_at,
        calendar_id=payload.get("calendar_id"),
        calendar_name=payload.get("calendar_name"),
    )
    if moved is None:
        raise NotFoundError("Confirmed appointment not found", appointment_id=appointment_id)
    local_time = moved.starts_at.astimezone(
        ZoneInfo(str(appointment["timezone"] or company.timezone))
    )
    staff = f" with {moved.calendar_name}" if moved.calendar_name else ""
    appointment_details = "\n".join(
        line for line in (
            f"Location: {company.appointment_location}" if company.appointment_location else "",
            f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
        ) if line
    )
    details_block = f"\n{appointment_details}" if appointment_details else ""
    body = (
        f"Your appointment with {company.name}{staff} has been rescheduled to "
        f"{local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}.{details_block}"
    )
    delivery = await _notify_appointment_change(
        company=company,
        appointment=appointment,
        body=body,
        subject=f"Appointment rescheduled — {company.name}",
    )
    return {
        "appointment_id": moved.id,
        "starts_at": moved.starts_at.isoformat(),
        "calendar_name": moved.calendar_name,
        "notifications": delivery,
    }
@app.get("/api/appointments")
async def list_appointments(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await channels.list_appointments(
        company_id=company_id, limit=min(limit, 500)
    )
@app.get("/api/conversations")
async def list_conversations(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await channels.list_conversations(
        company_id=company_id, limit=min(limit, 500)
    )
@app.get("/api/conversations/{conversation_id}/messages")
async def conversation_messages(
    conversation_id: str, company_id: str = "default"
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await channels.list_messages(
        company_id=company_id, conversation_id=conversation_id
    )
@app.post("/api/conversations/{conversation_id}/takeover")
async def set_human_takeover(
    conversation_id: str,
    payload: dict[str, Any],
    company_id: str = "default",
) -> dict[str, bool]:
    await companies.get_company(company_id)
    details = await channels.conversation_details(
        company_id=company_id, conversation_id=conversation_id
    )
    if details is None:
        raise NotFoundError("Conversation not found", conversation_id=conversation_id)
    enabled = bool(payload.get("enabled", True))
    metadata = dict(details.get("metadata") or {})
    metadata["human_takeover"] = enabled
    await channels.update_conversation_metadata(
        company_id=company_id, conversation_id=conversation_id, metadata=metadata
    )
    await channels.set_conversation_status(
        company_id=company_id,
        conversation_id=conversation_id,
        status="waiting" if enabled else "open",
    )
    return {"human_takeover": enabled}
@app.post("/api/conversations/{conversation_id}/messages", response_model=None)
async def send_human_message(
    conversation_id: str,
    payload: dict[str, Any],
    company_id: str = "default",
) -> dict[str, str] | JSONResponse:
    company = await companies.get_company(company_id)
    body = str(payload.get("body", "")).strip()
    if not body:
        return JSONResponse(status_code=400, content={"detail": "Message body is required"})
    details = await channels.conversation_details(
        company_id=company_id, conversation_id=conversation_id
    )
    if details is None:
        raise NotFoundError("Conversation not found", conversation_id=conversation_id)
    if not details.get("customer_phone"):
        return JSONResponse(
            status_code=400,
            content={"detail": "This conversation has no WhatsApp phone number"},
        )
    metadata = dict(details.get("metadata") or {})
    metadata["human_takeover"] = True
    await channels.record_message(
        conversation_id=conversation_id,
        direction="outbound",
        sender="human",
        body=body,
    )
    await channels.update_conversation_metadata(
        company_id=company_id, conversation_id=conversation_id, metadata=metadata
    )
    await channels.set_conversation_status(
        company_id=company_id, conversation_id=conversation_id, status="waiting"
    )
    notification_id = await channels.queue_notification(
        channel="whatsapp",
        recipient=str(details["customer_phone"]),
        body=body,
        company_id=company.id,
        conversation_id=conversation_id,
    )
    status = await channels.dispatch_notification(notification_id)
    return {"status": status, "conversation_id": conversation_id}
@app.get("/api/notifications")
async def list_notifications(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await channels.list_notifications(
        company_id=company_id, limit=min(limit, 500)
    )
@app.post("/api/notifications/{notification_id}/retry")
async def retry_notification(
    notification_id: int, company_id: str = "default"
) -> Any:
    await companies.get_company(company_id)
    status = await channels.retry_notification(
        company_id=company_id, notification_id=notification_id
    )
    if status is None:
        return JSONResponse(
            status_code=404,
            content={"detail": "Failed notification not found for this company"},
        )
    return {"status": status}
@app.get("/api/human-agents")
async def list_human_agents(company_id: str = "default") -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await human_agents.list_agents(company_id=company_id)
@app.post("/api/human-agents")
async def add_human_agent(
    payload: dict[str, Any], company_id: str = "default"
) -> dict[str, Any]:
    await companies.get_company(company_id)
    return await human_agents.add_agent(
        company_id=company_id,
        name=str(payload.get("name", "")),
        phone=str(payload.get("phone", "")),
        email=str(payload.get("email", "")) or None,
    )
@app.post("/api/human-agents/{agent_id}/availability")
async def set_human_agent_availability(
    agent_id: int, payload: dict[str, Any], company_id: str = "default"
) -> dict[str, Any]:
    await companies.get_company(company_id)
    return await human_agents.set_availability(
        company_id=company_id,
        agent_id=agent_id,
        availability=str(payload.get("availability", "")),
    )
@app.delete("/api/human-agents/{agent_id}")
async def delete_human_agent(
    agent_id: int, company_id: str = "default"
) -> dict[str, bool]:
    await companies.get_company(company_id)
    if not await human_agents.remove_agent(company_id=company_id, agent_id=agent_id):
        raise NotFoundError("Human agent not found", agent_id=agent_id)
    return {"deleted": True}
@app.get("/api/escalations")
async def list_escalations(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await escalations.list_escalations(
        company_id=company_id, limit=min(limit, 500)
    )
@app.post("/api/escalations/{escalation_id}/status")
async def update_escalation_status(
    escalation_id: int,
    payload: dict[str, Any],
    company_id: str = "default",
) -> Any:
    company = await companies.get_company(company_id)
    status = str(payload.get("status", ""))
    if status not in {"open", "assigned", "resolved"}:
        return JSONResponse(
            status_code=400,
            content={"detail": "Status must be open, assigned, or resolved"},
        )
    existing = next(
        (
            item for item in await escalations.list_escalations(
                company_id=company_id, limit=500
            )
            if int(item["id"]) == escalation_id
        ),
        None,
    )
    updated = await escalations.set_escalation_status(
        company_id=company_id, escalation_id=escalation_id, status=status
    )
    if not updated:
        raise NotFoundError("Escalation not found", escalation_id=escalation_id)
    company_email = "unchanged"
    if existing and existing.get("status") != status:
        company_email = await channels.notify_company_status(
            company_id=company.id,
            conversation_id=existing.get("conversation_id"),
            subject=f"Escalation {status} — {company.name}",
            body=(
                f"Escalation: {escalation_id}\n"
                f"Previous status: {existing.get('status')}\n"
                f"New status: {status}\n"
                f"Urgent: {'Yes' if existing.get('urgent') else 'No'}\n"
                f"Customer: {existing.get('caller_name') or 'Not provided'}\n"
                f"Phone: {existing.get('caller_phone') or 'Not provided'}\n"
                f"Reason: {existing.get('reason') or 'Not provided'}"
            ),
        )
    return {"status": status, "company_email": company_email}
@app.get("/api/companies/{company_id}/documents")
async def list_company_documents(company_id: str) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await knowledge.list_documents(company_id=company_id)
@app.get("/api/unanswered-questions")
async def list_unanswered_questions(
    company_id: str = "default", limit: int = 100
) -> list[dict[str, Any]]:
    await companies.get_company(company_id)
    return await knowledge.list_unanswered_questions(
        company_id=company_id, limit=limit
    )
@app.post("/api/unanswered-questions/{question_id}/resolve")
async def resolve_unanswered_question(
    question_id: int, company_id: str = "default"
) -> dict[str, bool]:
    await companies.get_company(company_id)
    resolved = await knowledge.resolve_unanswered_question(
        company_id=company_id, question_id=question_id
    )
    if not resolved:
        raise NotFoundError("Unanswered question not found", question_id=question_id)
    return {"resolved": True}
@app.post("/api/companies/{company_id}/documents")
async def index_company_document(
    company_id: str, payload: dict[str, Any]
) -> dict[str, str]:
    await companies.get_company(company_id)
    await knowledge.index_document(
        company_id=company_id,
        title=str(payload.get("title", "")).strip(),
        body=str(payload.get("body", "")).strip(),
    )
    return {"status": "indexed"}
@app.delete("/api/companies/{company_id}/documents/{document_id}")
async def delete_company_document(
    company_id: str, document_id: int
) -> dict[str, bool]:
    await companies.get_company(company_id)
    return {
        "deleted": await knowledge.delete_document(
            company_id=company_id, document_id=document_id
        )
    }
@app.get("/api/whatsapp/webhook")
async def verify_whatsapp_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    if (
        settings.whatsapp_verify_token
        and hub_mode == "subscribe"
        and hmac.compare_digest(hub_verify_token, settings.whatsapp_verify_token)
    ):
        return Response(content=hub_challenge, media_type="text/plain")
    return JSONResponse(status_code=403, content={"detail": "Verification failed"})
@app.post("/api/whatsapp/webhook")
async def whatsapp_webhook(request: Request) -> Any:
    if not settings.whatsapp_app_secret:
        return JSONResponse(
            status_code=503,
            content={"detail": "WhatsApp webhook signature validation is not configured"},
        )
    raw_body = await request.body()
    signature = request.headers.get("x-hub-signature-256", "")
    expected = "sha256=" + hmac.new(
        settings.whatsapp_app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return JSONResponse(status_code=403, content={"detail": "Invalid signature"})
    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON"})
    message = channels.parse_whatsapp_payload(payload)
    if message is None:
        return {"status": "ignored"}
    try:
        company = await companies.get_company_by_whatsapp_phone_number_id(
            message["phone_number_id"]
        )
    except NotFoundError:
        log.warning(
            "whatsapp_message_for_unconfigured_number",
            phone_number_id=message["phone_number_id"],
        )
        return {"status": "unconfigured_number"}
    lower_text = message["text"].casefold()
    language = "hi" if any("\u0900" <= ch <= "\u097f" for ch in lower_text) else "en"
    conversation_id = await channels.open_conversation(
        company_id=company.id,
        channel="whatsapp",
        customer_name=message["contact_name"] or None,
        customer_phone=message["phone"],
        language=language,
    )
    inserted = await channels.record_message(
        conversation_id=conversation_id,
        direction="inbound",
        sender="customer",
        body=message["text"],
        payload={
            "message_id": message["message_id"],
            "message_type": message["message_type"],
            "attachment_id": message["attachment_id"],
            "filename": message["filename"],
            "mime_type": message["mime_type"],
            "caption": message["caption"],
            "phone_number_id": message["phone_number_id"],
        },
    )
    if not inserted:
        return {"status": "duplicate"}
    if message["message_type"] in {"audio", "document"}:
        if not message["attachment_id"]:
            await channels.update_whatsapp_media_message(
                company_id=company.id,
                message_id=message["message_id"],
                body="[Attachment could not be processed: Meta did not provide a media ID]",
                processing_status="failed",
            )
            return await _process_whatsapp_message(
                message, company, conversation_id, force_escalation=True
            )
        metadata = await channels.get_conversation_metadata(
            company_id=company.id, conversation_id=conversation_id
        )
        if metadata.get("human_takeover"):
            await channels.set_conversation_status(
                company_id=company.id, conversation_id=conversation_id, status="waiting"
            )
            return {"status": "awaiting_human", "conversation_id": conversation_id}
        await channels.enqueue_whatsapp_media_job(
            company_id=company.id,
            conversation_id=conversation_id,
            message_id=message["message_id"],
            media_id=message["attachment_id"],
            media_type=message["message_type"],
            filename=message["filename"] or None,
            caption=message["caption"] or None,
        )
        return {"status": "media_queued", "conversation_id": conversation_id}
    return await _process_whatsapp_message(message, company, conversation_id)
async def _process_whatsapp_message(
    message: dict[str, Any],
    company: companies.Company,
    conversation_id: str,
    *,
    document_text: str | None = None,
    force_escalation: bool = False,
) -> dict[str, Any]:
    lower_text = message["text"].casefold()
    language = "hi" if any("\u0900" <= ch <= "\u097f" for ch in lower_text) else "en"
    metadata = await channels.get_conversation_metadata(
        company_id=company.id, conversation_id=conversation_id
    )
    if metadata.get("human_takeover"):
        await channels.set_conversation_status(
            company_id=company.id,
            conversation_id=conversation_id,
            status="waiting",
        )
        return {"status": "awaiting_human", "conversation_id": conversation_id}
    answer: str | None = None
    should_escalate = False
    urgent = False
    appointment_id: int | None = None
    text_lower = message["text"].casefold()
    human_terms = (
        "human", "real person", "talk to a person", "speak to someone",
        "representative", "emergency", "urgent", "refund dispute",
        "complaint", "insaan", "व्यक्ति", "इंसान", "आपातकाल", "शिकायत",
    )
    if force_escalation:
        should_escalate = True
        answer = (
            "I could not process that attachment. I have sent it to the support team for review."
            if language != "hi"
            else "मैं इस फ़ाइल को पढ़ नहीं सका। मैंने इसे सहायता टीम को समीक्षा के लिए भेज दिया है।"
        )
    elif message["message_type"] == "image":
        should_escalate = True
        answer = (
            "I received your image and sent it to the support team for review."
            if language != "hi"
            else "मुझे आपकी तस्वीर मिली है और मैंने इसे सहायता टीम को समीक्षा के लिए भेज दिया है।"
        )
    elif any(term in text_lower for term in human_terms):
        should_escalate = True
        urgent = any(term in text_lower for term in ("emergency", "urgent", "आपातकाल"))
        answer = (
            "मैंने आपकी बात अधिकृत सहायता टीम को भेज दी है। वे आपसे संपर्क करेंगे।"
            if language == "hi"
            else "I've sent this to the authorized support team. They will follow up with you."
        )
    else:
        pending_slots = metadata.get("appointment_slots")
        try:
            choice = int(message["text"].strip())
        except ValueError:
            choice = 0
        if isinstance(pending_slots, list) and 1 <= choice <= len(pending_slots):
            chosen_slot = pending_slots[choice - 1]
            slot_data = chosen_slot if isinstance(chosen_slot, dict) else {}
            starts_at = datetime.fromisoformat(
                str(slot_data.get("starts_at") if slot_data else chosen_slot)
            )
            try:
                appointment = await scheduling.book(
                    starts_at=starts_at,
                    company_id=company.id,
                    customer_name=message["contact_name"] or None,
                    customer_phone=message["phone"],
                    timezone=company.timezone,
                    calendar_id=slot_data.get("calendar_id"),
                    calendar_name=slot_data.get("calendar_name"),
                )
                local_time = appointment.starts_at.astimezone(ZoneInfo(company.timezone))
                staff = f" with {appointment.calendar_name}" if appointment.calendar_name else ""
                appointment_details = "\n".join(
                    line for line in (
                        f"Location: {company.appointment_location}"
                        if company.appointment_location
                        else "",
                        f"Meeting link: {company.meeting_url}" if company.meeting_url else "",
                    ) if line
                )
                details_block = f"\n{appointment_details}" if appointment_details else ""
                answer = (
                    f"Your appointment with {company.name}{staff} is confirmed for "
                    f"{local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}.{details_block}"
                )
                manage_link = _appointment_management_link(appointment.id, company.id)
                if manage_link:
                    answer += f"\nCancel or reschedule: {manage_link}"
                metadata.pop("appointment_slots", None)
                appointment_id = appointment.id
                await channels.notify_company_status(
                    company_id=company.id,
                    appointment_id=appointment.id,
                    conversation_id=conversation_id,
                    subject=f"Appointment booked — {company.name}",
                    body=(
                        f"Appointment ID: {appointment.id}\n"
                        f"Customer: {message['contact_name'] or 'Not provided'}\n"
                        f"WhatsApp: {message['phone']}\n"
                        f"When: {local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}\n"
                        f"Staff calendar: {appointment.calendar_name or 'Not assigned'}"
                    ),
                )
                await channels.update_conversation_metadata(
                    company_id=company.id,
                    conversation_id=conversation_id,
                    metadata=metadata,
                )
            except UserFacingError:
                metadata.pop("appointment_slots", None)
                await channels.update_conversation_metadata(
                    company_id=company.id,
                    conversation_id=conversation_id,
                    metadata=metadata,
                )
                answer = (
                    "That time is no longer available. Send 'appointment' and I will "
                    "show current openings."
                )
        if answer is None:
            appointment_terms = (
                "appointment", "book", "schedule", "meeting", "available slot",
                "अपॉइंटमेंट", "बुक", "मुलाकात",
            )
            if any(term in text_lower for term in appointment_terms):
                slots = await scheduling.available_slots(
                    company_id=company.id,
                    timezone=company.timezone,
                    google_calendar_id=company.google_calendar_id,
                    google_calendars=company.google_calendars,
                )
                if slots:
                    slot_values = [
                        {
                            "starts_at": slot.starts_at.isoformat(),
                            "calendar_id": slot.calendar_id,
                            "calendar_name": slot.calendar_name,
                        }
                        for slot in slots
                    ]
                    metadata["appointment_slots"] = slot_values
                    await channels.update_conversation_metadata(
                        company_id=company.id,
                        conversation_id=conversation_id,
                        metadata=metadata,
                    )
                    lines = [f"{index}. {slot.spoken}" for index, slot in enumerate(slots, 1)]
                    answer = (
                        "ये उपलब्ध समय हैं:\n" + "\n".join(lines) + "\nबुक करने के लिए नंबर भेजें।"
                        if language == "hi"
                        else "These times are available (company local time):\n"
                        + "\n".join(lines)
                        + "\nReply with a number to book."
                    )
                else:
                    answer = (
                        "No appointment times are available right now. I'll ask the "
                        "support team to follow up."
                    )
                    should_escalate = True
            elif document_text:
                answer = await channels.answer_from_whatsapp_document(
                    company_name=company.name,
                    company_instructions=company.instructions,
                    prompt=message["text"],
                    document_text=document_text,
                )
                if any(
                    term in answer.casefold()
                    for term in ("contact support", "ask support", "does not answer")
                ):
                    should_escalate = True
            else:
                passages = await knowledge.search(
                    message["text"], top_k=3, company_id=company.id
                )
                if passages:
                    answer = " ".join(p.body.strip() for p in passages[:2])
                    if len(answer) > 700:
                        answer = answer[:697].rstrip() + "..."
                else:
                    await knowledge.flag_unanswered_question(
                        company_id=company.id,
                        conversation_id=conversation_id,
                        source="whatsapp",
                        question=message["text"],
                    )
                    answer = (
                        f"I cannot verify that with {company.name} from its information. "
                        "I've sent your question to authorized support for follow-up."
                    )
                    should_escalate = True
    if should_escalate:
        reason = message["text"]
        escalation_id = await escalations.create_escalation(
            conversation_id=conversation_id,
            company_id=company.id,
            reason=reason,
            urgent=urgent,
            caller_name=message["contact_name"] or None,
            caller_phone=message["phone"],
        )
        notification_ids: list[int] = []
        if company.escalation_email:
            notification_ids.append(await channels.queue_notification(
                channel="email",
                recipient=company.escalation_email,
                subject=f"{'Urgent ' if urgent else ''}WhatsApp follow-up — {company.name}",
                body=(
                    f"{reason}\n\nCaller: {message['contact_name']}\n"
                    f"Phone: {message['phone']}\nEscalation: {escalation_id}"
                ),
                company_id=company.id,
                conversation_id=conversation_id,
            ))
        if company.escalation_phone:
            notification_ids.append(await channels.queue_notification(
                channel="sms",
                recipient=company.escalation_phone,
                body=(
                    f"{'URGENT: ' if urgent else ''}WhatsApp follow-up: {reason}. "
                    f"Caller {message['phone']}."
                ),
                company_id=company.id,
                conversation_id=conversation_id,
            ))
        for notification_id in notification_ids:
            await channels.dispatch_notification(notification_id)
    if answer is None:
        answer = "I have recorded that for the support team."
    await channels.record_message(
        conversation_id=conversation_id,
        direction="outbound",
        sender="agent",
        body=answer,
        payload={"message_id": f"reply-{message['message_id']}"},
    )
    notification_id = await channels.queue_notification(
        channel="whatsapp",
        recipient=message["phone"],
        body=answer,
        company_id=company.id,
        conversation_id=conversation_id,
        appointment_id=appointment_id,
        idempotency_key=f"whatsapp-reply:{company.id}:{message['message_id']}",
    )
    status = await channels.dispatch_notification(notification_id)
    if should_escalate:
        await channels.set_conversation_status(
            company_id=company.id,
            conversation_id=conversation_id,
            status="escalated",
        )
    return {"status": status, "conversation_id": conversation_id}
