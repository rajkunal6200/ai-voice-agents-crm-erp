"""Voice agent worker.
Run with ``uv run python -m agent.main dev`` (or ``start`` in production).
One session per phone call. The entrypoint's job is to establish who is calling
before the agent says anything, so the greeting can use their name — that
lookup is the difference between "thanks for calling" and "hi Ada".
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from typing import Any

from dotenv import load_dotenv
from livekit import agents, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    TurnHandlingOptions,
    inference,
)
from livekit.agents.inference.tts import FallbackModel
from livekit.agents.voice.room_io import AudioOutputOptions, RoomOptions

from agent import entry_agent
from agent.outbound import OutboundQualificationAgent
from agent.state import CallState
from agent.tooling import current_call_id
from app.config import settings
from app.observability.logging import bind_call_context, configure_logging, get_logger
from app.observability.sentry import capture, init_error_reporting
from app.services import agent_tests, calls, channels, companies, telephony
from app.services.hubspot import (
    Contact,
    HubSpotClient,
    hubspot_token_for_company,
)

load_dotenv()
configure_logging()
init_error_reporting()
log = get_logger(__name__)
executor_name = os.environ.get("AGENT_JOB_EXECUTOR", "process").strip().lower()
try:
    job_executor_type = agents.JobExecutorType(executor_name)
except ValueError as exc:
    raise ValueError("AGENT_JOB_EXECUTOR must be 'process' or 'thread'") from exc
server = AgentServer(
    # Render Free has only 512 MB for the entire service. Running the job in a
    # thread avoids a second Python interpreter for the LiveKit session; the
    # job is I/O-bound (LiveKit inference and database calls), so it does not
    # need a separate process. Local development keeps the process default.
    job_executor_type=job_executor_type,
    port=int(os.environ.get("PORT", "8081")),
    num_idle_processes=0,
)
AGENT_NAME = "voice-agent"
SIP_PHONE_ATTRIBUTE = "sip.phoneNumber"
SIP_CALL_ID_ATTRIBUTE = "sip.callID"
AGENT_AUDIO_SAMPLE_RATE = 24_000
AGENT_AUDIO_CHANNELS = 1


def _room_options() -> RoomOptions:
    return RoomOptions(
        audio_output=AudioOutputOptions(
            sample_rate=AGENT_AUDIO_SAMPLE_RATE,
            num_channels=AGENT_AUDIO_CHANNELS,
        )
    )


def _caller_phone(participant: rtc.RemoteParticipant) -> str | None:
    """The caller's number, or None for a browser/test participant."""
    attributes: dict[str, str] = dict(participant.attributes or {})
    phone = attributes.get(SIP_PHONE_ATTRIBUTE)
    if phone:
        return phone
    if settings.console_caller_phone:
        log.info(
            "using_console_caller_phone",
            phone=settings.console_caller_phone,
            note="no SIP attributes; simulating a known caller",
        )
        return settings.console_caller_phone
    log.info(
        "no_sip_attributes",
        identity=participant.identity,
        note="not a SIP call and no CONSOLE_CALLER_PHONE; caller is unknown",
    )
    return None
async def _identify_caller(
    hubspot: HubSpotClient | None, phone: str | None
) -> Contact | None:
    """Best-effort CRM lookup.
    Deliberately never raises. A CRM outage should degrade the greeting from
    "hi Ada" to "thanks for calling" — it should not drop the call, which is
    what an exception here would do before the agent ever speaks.
    """
    if hubspot is None or not phone:
        return None
    try:
        return await hubspot.find_contact_by_phone(phone)
    except Exception as exc:
        log.error("caller_identification_failed", error=str(exc))
        capture(exc, stage="caller_identification")
        return None
def _build_session(state: CallState) -> AgentSession[CallState]:
    stt_language = settings.stt_language
    if state.company and len(state.company.languages) > 1:
        stt_language = "multi"
    tts_fallback: list[FallbackModel | str] = []
    if settings.tts_fallback_model.strip():
        tts_fallback.append(
            {
                "model": settings.tts_fallback_model.strip(),
                "voice": settings.tts_fallback_voice.strip(),
                "extra_kwargs": {"speed": "fast", "max_buffer_delay_ms": 120},
            }
        )
    return AgentSession[CallState](
        userdata=state,
        stt=inference.STT(model=settings.stt_model, language=stt_language),
        llm=inference.LLM(model=settings.llm_model),
        tts=inference.TTS(
            model=settings.tts_model,
            voice=settings.tts_voice,
            # Inference and RoomIO both use mono 24 kHz PCM16. Keeping the
            # stream format aligned avoids an unnecessary resample before
            # LiveKit publishes the WebRTC audio track.
            sample_rate=AGENT_AUDIO_SAMPLE_RATE,
            encoding="pcm_s16le",
            fallback=tts_fallback,
        ),
        turn_handling=TurnHandlingOptions(
            # A self-hosted worker otherwise defaults to the local mini EOT
            # model, which keeps about 108 MB resident and can push Render's
            # 512 MB free instance over its memory limit. The cloud detector
            # uses the same LiveKit credentials as STT/LLM/TTS and leaves the
            # local fallback disabled so an inference outage degrades to the
            # configured endpointing delay instead of loading that model.
            turn_detection=inference.TurnDetector(version="v1", local_fallback=False),
            # Let the LLM prepare early, but wait for a confirmed user turn
            # before synthesizing audio. This avoids clipped speech from a
            # speculative reply to a transcript that is still changing.
            preemptive_generation={
                "enabled": True,
                "preemptive_tts": False,
                "max_speech_duration": 6.0,
                "max_retries": 2,
            },
            # Adapt within a short window: the old 2.5s upper bound created
            # long silences after the caller had finished speaking.
            endpointing={
                "mode": "dynamic",
                "min_delay": settings.endpointing_min_delay,
                "max_delay": settings.endpointing_max_delay,
                "alpha": 0.75,
            },
            interruption={
                "mode": "adaptive",
                # Let a real barge-in stop speech quickly, without requiring
                # the transcript to finish before the agent yields the floor.
                "min_duration": 0.25,
                "min_words": 0,
                "resume_false_interruption": True,
                "false_interruption_timeout": 2.0,
            },
        ),
    )
def _wire_transcripts(
    session: AgentSession[CallState], call_id: str, state: CallState
) -> Any:
    """Persist the conversation and any runtime errors to the call timeline.
    LiveKit emits these events synchronously but the writes are async, so each
    handler spawns a task. The tasks are held in a set until they finish:
    asyncio only keeps a weak reference to a running task, so a bare
    ``create_task`` can be garbage-collected mid-write and silently lose the
    row. Failures inside ``record_event`` are swallowed there — a timeline
    write must never disturb a live call.
    """
    pending: set[asyncio.Task[Any]] = set()
    turn: dict[str, int] = {}
    def _spawn(coro: Any) -> None:
        try:
            task = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()
            return
        pending.add(task)
        task.add_done_callback(pending.discard)
    async def flush_pending() -> None:
        """Wait for outstanding transcript and event writes before teardown."""
        while pending:
            await asyncio.gather(*tuple(pending), return_exceptions=True)
    @session.on("conversation_item_added")
    def _on_item(event: Any) -> None:
        item = event.item
        role = getattr(item, "role", None)
        event_kinds: dict[str, calls.EventKind] = {
            "user": "user_speech",
            "assistant": "agent_speech",
        }
        kind = event_kinds.get(str(role))
        if kind is None:
            return
        if kind == "user_speech":
            state.handoffs_since_user_turn = 0
            state.user_turn_count += 1
        text = getattr(item, "text_content", None) or ""
        payload: dict[str, Any] = {
            "text": text,
            "interrupted": getattr(item, "interrupted", False),
        }
        latency_ms: int | None = None
        if kind == "agent_speech" and turn:
            payload["latency"] = dict(turn)
            latency_ms = (
                turn.get("end_of_utterance_ms", 0)
                + turn.get("llm_ttft_ms", 0)
                + turn.get("tts_ttfb_ms", 0)
            ) or None
            turn.clear()
        _spawn(
            calls.record_event(
                call_id=call_id,
                kind=kind,
                payload=payload,
                latency_ms=latency_ms,
            )
        )
        if state.conversation_id:
            _spawn(
                channels.record_message(
                    conversation_id=state.conversation_id,
                    direction="inbound" if kind == "user_speech" else "outbound",
                    sender="customer" if kind == "user_speech" else "agent",
                    body=text,
                    payload={"call_id": call_id},
                )
            )
    @session.on("metrics_collected")
    def _on_metrics(event: Any) -> None:
        m = event.metrics
        kind = type(m).__name__
        if kind == "EOUMetrics":
            turn["end_of_utterance_ms"] = round(m.end_of_utterance_delay * 1000)
            log.info(
                "latency_turn_detection",
                end_of_utterance_ms=turn["end_of_utterance_ms"],
                transcription_ms=round(m.transcription_delay * 1000),
            )
        elif kind == "LLMMetrics":
            turn["llm_ttft_ms"] = round(m.ttft * 1000)
            log.info(
                "latency_llm",
                ttft_ms=turn["llm_ttft_ms"],
                total_ms=round(m.duration * 1000),
                prompt_tokens=m.prompt_tokens,
                completion_tokens=m.completion_tokens,
                tokens_per_second=round(m.tokens_per_second, 1),
            )
        elif kind == "TTSMetrics":
            turn["tts_ttfb_ms"] = round(m.ttfb * 1000)
            log.info(
                "latency_tts",
                ttfb_ms=turn["tts_ttfb_ms"],
                total_ms=round(m.duration * 1000),
                characters=m.characters_count,
            )
        elif kind == "STTMetrics":
            log.info("latency_stt", duration_ms=round(m.duration * 1000))
    @session.on("error")
    def _on_error(event: Any) -> None:
        source = str(getattr(event, "source", ""))
        log.error("session_error", source=source, error=str(event.error))
        _spawn(
            calls.record_event(
                call_id=call_id,
                kind="error",
                name="session",
                payload={"error": str(event.error), "source": source},
            )
        )
    return flush_pending
@server.rtc_session(agent_name=AGENT_NAME)
async def voice_session(ctx: JobContext) -> None:
    """One entrypoint for both directions.
    AgentServer registers exactly one rtc_session, so direction is decided
    here. An inbound SIP job arrives from a dispatch rule with no metadata; an
    outbound job is created explicitly by the campaign runner and carries the
    number to dial. The presence of that number is the discriminator.
    """
    try:
        target = json.loads(ctx.job.metadata or "{}")
    except json.JSONDecodeError:
        log.error("bad_job_metadata", metadata=ctx.job.metadata)
        target = {}
    if target.get("phone"):
        await _outbound_session(ctx, target)
    else:
        await _inbound_session(ctx, target)
async def _inbound_session(ctx: JobContext, target: dict[str, Any]) -> None:
    call_id = ctx.room.name
    test_session_id = str(target.get("test_session_id") or "") or None
    is_test = test_session_id is not None
    current_call_id.set(call_id)
    bind_call_context(call_id=call_id, direction="inbound")
    await ctx.connect()
    participant = await ctx.wait_for_participant()
    phone = None if is_test else _caller_phone(participant)
    company = await companies.get_company(str(target.get("company_id", "default")))
    await calls.start_call(
        call_id=call_id,
        direction="inbound",
        from_number=phone,
        company_id=company.id,
        channel="web" if is_test else "phone",
    )
    hubspot_token = None if is_test else hubspot_token_for_company(company.id)
    hubspot = (
        HubSpotClient(access_token=hubspot_token)
        if hubspot_token
        else None
    )
    if hubspot is None:
        log.info("hubspot_not_configured", note="CRM lookups and writes disabled")
    contact = await _identify_caller(hubspot, phone)
    if contact:
        bind_call_context(contact_id=contact.id)
        await calls.attach_contact(
            call_id=call_id,
            hubspot_contact_id=contact.id,
            caller_name=contact.display_name,
        )
    conversation_id = await channels.open_conversation(
        company_id=company.id,
        channel="web" if is_test else "phone",
        customer_name=contact.display_name if contact else None,
        customer_phone=phone,
        customer_email=contact.email if contact else None,
    )
    log.info("session_starting", identified=contact is not None, has_phone=bool(phone))
    state = CallState(
        call_id=call_id,
        caller_phone=phone,
        customer_name=contact.display_name if contact else None,
        customer_email=contact.email if contact else None,
        hubspot=hubspot,
        contact=contact,
        company=company,
        conversation_id=conversation_id,
        is_test=is_test,
        sip_participant_identity=(
            participant.identity
            if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
            else None
        ),
    )
    test_seconds: int | None = None
    if test_session_id:
        test_seconds = await agent_tests.mark_test_session_started(
            session_id=test_session_id,
            call_id=call_id,
            conversation_id=conversation_id,
        )
        if test_seconds is None:
            log.error("agent_test_session_not_active", session_id=test_session_id)
            ctx.shutdown("test session expired before connection")
            return
    session = _build_session(state)
    flush_transcripts = _wire_transcripts(session, call_id, state)
    timeout_task: asyncio.Task[Any] | None = None

    async def _expire_test_call() -> None:
        assert test_session_id is not None and test_seconds is not None
        await asyncio.sleep(test_seconds)
        with contextlib.suppress(Exception):
            await agent_tests.finish_test_session(
                session_id=test_session_id, status="expired"
            )
        ctx.shutdown("free test-call limit reached")

    if test_session_id and test_seconds is not None:
        timeout_task = asyncio.create_task(_expire_test_call())

    async def _on_shutdown() -> None:
        if timeout_task is not None and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        with contextlib.suppress(Exception):
            await flush_transcripts()
        with contextlib.suppress(Exception):
            current = await calls.get_call(call_id)
            if current.status == "in_progress" and not state.summary_logged:
                await calls.end_call(
                    call_id=call_id,
                    status="completed",
                    summary="Call ended before a summary was recorded.",
                )
        if test_session_id:
            with contextlib.suppress(Exception):
                await agent_tests.finish_test_session(session_id=test_session_id)
        if hubspot is not None:
            await hubspot.aclose()
        log.info("session_shutdown")
    ctx.add_shutdown_callback(_on_shutdown)
    agent: Agent = entry_agent(state)
    await session.start(
        room=ctx.room,
        agent=agent,
        room_options=_room_options(),
    )
    greeting = company.greeting or "Hello! How can I help you today?"
    if contact:
        greeting = f"{greeting} Address them as {contact.display_name}."
    # The greeting is already known; send it directly to TTS instead of making
    # an LLM request before the caller hears the first response.
    await session.say(greeting, allow_interruptions=True).wait_for_playout()
async def _outbound_session(ctx: JobContext, target: dict[str, Any]) -> None:
    """Place a call and qualify the lead.
    Inverted from inbound: the job exists before anyone is on the line and we
    dial out. Who to call arrives as job metadata, written by
    ``scripts.run_campaign`` when it created the dispatch.
    """
    call_id = ctx.room.name
    current_call_id.set(call_id)
    bind_call_context(call_id=call_id, direction="outbound")
    phone = target["phone"]
    trunk_id = telephony.outbound_trunk_id_for_number(phone)
    if not trunk_id:
        log.error(
            "outbound_no_trunk",
            destination=phone,
            note="configure a country route in SIP_OUTBOUND_TRUNKS_JSON or SIP_OUTBOUND_TRUNK_ID",
        )
        return
    await ctx.connect()
    company = await companies.get_company(str(target.get("company_id", "default")))
    await calls.start_call(
        call_id=call_id,
        direction="outbound",
        to_number=phone,
        company_id=company.id,
    )
    hubspot_token = hubspot_token_for_company(company.id)
    hubspot = (
        HubSpotClient(access_token=hubspot_token)
        if hubspot_token
        else None
    )
    contact = await _identify_caller(hubspot, phone)
    conversation_id = await channels.open_conversation(
        company_id=company.id,
        channel="phone",
        customer_name=contact.display_name if contact else None,
        customer_phone=phone,
        customer_email=contact.email if contact else None,
    )
    state = CallState(
        call_id=call_id,
        caller_phone=phone,
        customer_name=contact.display_name if contact else None,
        customer_email=contact.email if contact else None,
        hubspot=hubspot,
        contact=contact,
        deal_id=target.get("deal_id"),
        company=company,
        conversation_id=conversation_id,
    )
    session = _build_session(state)
    flush_transcripts = _wire_transcripts(session, call_id, state)
    async def _on_shutdown() -> None:
        with contextlib.suppress(Exception):
            await flush_transcripts()
        with contextlib.suppress(Exception):
            current = await calls.get_call(call_id)
            if current.status == "in_progress" and not state.summary_logged:
                await calls.end_call(
                    call_id=call_id,
                    status="failed",
                    summary="Call ended before an outcome was recorded.",
                )
        if hubspot is not None:
            await hubspot.aclose()
        log.info("outbound_session_shutdown")
    ctx.add_shutdown_callback(_on_shutdown)
    agent: Agent = OutboundQualificationAgent(state=state)
    await session.start(
        room=ctx.room,
        agent=agent,
        room_options=_room_options(),
    )
    log.info("dialing", to=phone, deal_id=state.deal_id)
    await ctx.add_sip_participant(
        call_to=phone,
        trunk_id=trunk_id,
        participant_identity=f"caller-{call_id}",
    )
    who = contact.display_name if contact else "them"
    await session.generate_reply(
        instructions=(
            f"Introduce yourself to {who} and say why you are calling, then ask "
            "if it is a good time to talk."
        )
    )
if __name__ == "__main__":
    agents.cli.run_app(server)
