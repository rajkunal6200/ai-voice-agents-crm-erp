"""Shared behaviour for every agent on a call.
Splitting one agent into specialists is a reliability measure, not tidiness.
A small model picking from three tools is markedly more accurate than the same
model picking from eight, and every specialist here carries two or three. The
tradeoff is that routing can now go wrong, which is why triage exists and why
every specialist can hand back.
Two rules are shared rather than repeated, because they apply on every turn no
matter which agent is speaking: how to talk on a phone, and that facts come
from tools rather than from the model's own knowledge.
"""
from __future__ import annotations

from typing import Any

from livekit.agents import Agent, RunContext, function_tool

from agent.state import CallState
from agent.tooling import instrumented
from app.observability.logging import get_logger
from app.services import calls, channels, erp, escalations, human_agents, telephony
from app.services.hubspot import normalise_spoken_phone

log = get_logger(__name__)
MAX_CONSECUTIVE_HANDOFFS = 3
def handoff_would_loop(state: CallState) -> bool:
    return state.handoffs_since_user_turn >= MAX_CONSECUTIVE_HANDOFFS
LOOP_BROKEN = {
    "handoff_refused": True,
    "reason": (
        "This request has already been passed between agents several times. "
        "Do not hand off again. Answer with a tool you have, or tell the "
        "caller plainly that you cannot help with this and offer to have "
        "someone call them back."
    ),
}
SPEECH_RULES = """
How to speak, since this is a phone call and your words are read aloud:
- Keep replies to a sentence or two. Long answers are hard to follow by ear.
- Write plain spoken English. No markdown, no bullet points, no asterisks,
  no emoji, and no symbols the listener cannot hear.
- Say prices and numbers as words, like "one hundred and twenty nine dollars".
- Do not read out SKUs, identifiers or internal references unless the caller
  used one first.
- If a tool says something was not found, say so plainly and offer the next
  best step. Do not apologise repeatedly.
- If the caller interrupts, stop speaking and listen until they finish. Keep
  the unfinished request and what you already said in context. Then answer the
  new point and any unresolved part of the earlier request together, without
  repeating what the caller already heard. Follow corrections to the request.
- Before ending a routine support call, ask once for an optional 1-to-5 service
  rating. Do not ask during an emergency, a warm transfer, or when the caller
  is in a hurry. If the caller declines, move on without asking again.
- If the caller becomes abusive, stay calm and set a brief respectful boundary.
  Do not retaliate. For threats or continued abuse, request urgent human
  follow-up and end the interaction safely.
"""
GROUNDING_RULES = """
You do not know anything about this company's products, prices, stock, orders,
policies or availability. That information exists only in the tools. Anything
you say about them must come from a tool result in this conversation. Never
fill a gap from your own knowledge — "I don't have that" is a correct answer.
"""
HANDOFF_RULE = """
You handle one area. If the caller moves to something outside it, hand back
with return_to_reception rather than guessing or answering from memory.
Two things you can always do yourself, whatever your area: take or correct the
caller's own contact details with save_caller_details, and close the call with
log_call_summary. Never hand those on or promise a colleague will do them.
"""
class BaseAgent(Agent):
    """Common tools and speech rules. Not used directly."""
    replies_on_enter = True
    def __init__(self, instructions: str, chat_ctx: Any = None) -> None:
        super().__init__(instructions=instructions, chat_ctx=chat_ctx)
    async def on_enter(self) -> None:
        """Record the handoff, then pick up where the caller left off."""
        state: CallState = self.session.userdata
        name = type(self).__name__
        state.handoffs_since_user_turn += 1
        log.info(
            "agent_entered", agent=name, consecutive=state.handoffs_since_user_turn
        )
        await calls.record_event(
            call_id=state.call_id, kind="tool_result", name="__handoff",
            payload={"agent": name},
        )
        if self.replies_on_enter:
            self.session.generate_reply(
                instructions=(
                    "Answer the caller's most recent question using your tools. "
                    "Do not greet them again and do not mention being "
                    "transferred — from their side this is one conversation."
                )
            )
    @function_tool()
    @instrumented
    async def return_to_reception(self, context: RunContext[CallState]) -> Any:
        """Hand the caller back when their question is outside your area.
        Use this rather than answering something you have no tool for.
        """
        state = context.userdata
        if handoff_would_loop(state):
            log.warning(
                "handoff_loop_broken",
                agent=type(self).__name__,
                handoffs=state.handoffs_since_user_turn,
            )
            return LOOP_BROKEN
        from agent.specialists import ReceptionAgent
        return (
            ReceptionAgent(chat_ctx=self.chat_ctx.copy(exclude_instructions=True)),
            "Handing back to reception. Do not announce this.",
        )
    @function_tool()
    @instrumented
    async def request_human_callback(
        self, context: RunContext[CallState], reason: str, urgent: bool = False
    ) -> dict[str, Any]:
        """Create a human follow-up ticket and alert the company's authorized contact.
        Use immediately when the caller asks for a person, reports an
        emergency, raises a serious complaint or refund dispute, or needs a
        decision that requires authorization. For routine requests, use the
        available company tools first. This is a last resort: never use it for
        something another tool does.
        Args:
            reason: What the caller needs and any detail they gave.
            urgent: True if they are unhappy or the matter is time-sensitive.
        """
        state = context.userdata
        caller = state.customer_name or (
            state.contact.display_name if state.contact else "an unidentified caller"
        )
        subject = f"Call back {caller}" + (" (urgent)" if urgent else "")
        company = state.company
        company_id = company.id if company else "default"
        available_agent = await human_agents.next_available(company_id=company_id)
        agent_claimed = False
        handoff_phone = (
            str(available_agent["phone"])
            if available_agent
            else company.escalation_phone if company else None
        )
        handoff_email = (
            str(available_agent["email"])
            if available_agent and available_agent.get("email")
            else company.escalation_email if company else None
        )
        handoff_name = (
            str(available_agent["name"])
            if available_agent
            else "the authorized support team"
        )
        await calls.record_event(
            call_id=state.call_id,
            kind="tool_result",
            name="callback_requested",
            payload={"reason": reason, "urgent": urgent, "phone": state.caller_phone},
        )
        escalation_id = await escalations.create_escalation(
            call_id=state.call_id,
            company_id=company_id,
            reason=reason,
            urgent=urgent,
            caller_name=caller,
            caller_phone=state.caller_phone,
        )
        notification_ids: list[int] = []
        if handoff_email and not state.is_test:
            notification_ids.append(await channels.queue_notification(
                channel="email",
                recipient=handoff_email,
                subject=subject,
                body=(
                    f"{reason}\n\nCaller: {caller}\n"
                    f"Phone: {state.caller_phone or 'unknown'}\n"
                    f"Assigned contact: {handoff_name}\n"
                    f"Call ID: {state.call_id}\n"
                    f"Priority: {'urgent' if urgent else 'normal'}"
                ),
                company_id=company_id,
            ))
        if handoff_phone and not state.is_test:
            notification_ids.append(await channels.queue_notification(
                channel="sms",
                recipient=handoff_phone,
                body=(
                    f"{'URGENT: ' if urgent else ''}{reason}. Caller "
                    f"{state.caller_phone or 'unknown'}. Call {state.call_id}. "
                    f"Assigned contact: {handoff_name}."
                ),
                company_id=company_id,
            ))
        notification_status = {
            notification_id: await channels.dispatch_notification(notification_id)
            for notification_id in notification_ids
        }
        if (
            state.sip_participant_identity
            and company
            and not state.is_test
        ):
            try:
                if available_agent:
                    staff_phone = str(available_agent["phone"])
                    if telephony.outbound_trunk_id_for_number(staff_phone):
                        claimed_agent = await human_agents.claim_agent(
                            company_id=company_id,
                            agent_id=int(available_agent["id"]),
                        )
                    else:
                        claimed_agent = None
                    if claimed_agent:
                        available_agent = claimed_agent
                        handoff_phone = str(claimed_agent["phone"])
                        handoff_name = str(claimed_agent["name"])
                        agent_claimed = True
                    else:
                        available_agent = None
                        handoff_phone = company.escalation_phone
                        handoff_name = "the authorized support team"
                transfer_trunk_id = (
                    telephony.outbound_trunk_id_for_number(handoff_phone)
                    if handoff_phone
                    else ""
                )
                if handoff_phone and transfer_trunk_id:
                    from livekit.agents.beta.workflows import WarmTransferTask
                    await WarmTransferTask(
                        sip_call_to=handoff_phone,
                        sip_trunk_id=transfer_trunk_id,
                        chat_ctx=self.chat_ctx,
                        ringing_timeout=20.0,
                        extra_instructions=(
                            f"Connect {handoff_name}. The customer is {caller}. Their phone is "
                            f"{state.caller_phone or 'unknown'}. They need help with: {reason}. "
                            "Summarize the conversation briefly, then ask the authorized person "
                            "to connect to the caller."
                        ),
                    )
                    await escalations.set_escalation_status(
                        company_id=company_id,
                        escalation_id=escalation_id,
                        status="assigned",
                    )
                    return {
                        "escalation_id": escalation_id,
                        "transferred": True,
                        "assigned_to": handoff_name,
                        "notifications": notification_status,
                    }
                if agent_claimed and available_agent:
                    await human_agents.release_claim(
                        company_id=company_id,
                        agent_id=int(available_agent["id"]),
                    )
            except Exception as exc:
                if agent_claimed and available_agent:
                    try:
                        await human_agents.release_claim(
                            company_id=company_id,
                            agent_id=int(available_agent["id"]),
                        )
                    except Exception as availability_exc:
                        log.warning(
                            "handoff_availability_release_failed",
                            agent_id=available_agent["id"],
                            error=str(availability_exc),
                        )
                log.warning(
                    "warm_transfer_failed",
                    escalation_id=escalation_id,
                    error=str(exc),
                )
        created_in_crm = False
        if state.hubspot is not None:
            try:
                await state.hubspot.create_task(
                    subject=subject,
                    body=(
                        f"Raised by the voice agent during a call.\n\n{reason}\n\n"
                        f"Caller number: {state.caller_phone or 'unknown'}"
                    ),
                    contact_id=state.contact.id if state.contact else None,
                    priority="HIGH" if urgent else "MEDIUM",
                )
                created_in_crm = True
            except Exception as exc:
                log.warning("human_callback_crm_task_failed", error=str(exc))
        return {
            "escalation_id": escalation_id,
            "created_in_crm": created_in_crm,
            "notifications": notification_status,
            "note": "A callback ticket was recorded for an authorized person.",
        }
    @function_tool()
    @instrumented
    async def save_caller_details(
        self,
        context: RunContext[CallState],
        first_name: str = "",
        last_name: str = "",
        email: str = "",
        company: str = "",
        phone: str = "",
    ) -> dict[str, Any]:
        """Record or correct the caller's contact details.
        Works for both an unrecognised caller and a known one who gives
        something we do not hold — one tool rather than two near-identical
        ones, which a model picking under time pressure would confuse.
        Args:
            first_name: The caller's first name.
            last_name: The caller's surname, if given.
            email: The caller's email address, if given or corrected.
            company: The caller's company, if given or corrected.
            phone: A new phone number, if they are changing it. Read it back
                to them before saving — a misheard digit loses the record.
        """
        state = context.userdata
        name_parts = [part.strip() for part in (first_name, last_name) if part.strip()]
        updated_name = " ".join(name_parts) or state.customer_name
        updated_email = email.strip() or state.customer_email
        if state.hubspot is None:
            await calls.record_event(
                call_id=state.call_id,
                kind="tool_result",
                name="caller_details",
                payload={"first_name": first_name, "last_name": last_name, "email": email},
            )
            state.customer_name = updated_name
            state.customer_email = updated_email
            if state.conversation_id and state.company:
                await channels.update_conversation_customer(
                    company_id=state.company.id,
                    conversation_id=state.conversation_id,
                    customer_name=state.customer_name,
                    customer_email=state.customer_email,
                    customer_phone=state.caller_phone,
                )
            return {
                "saved_to_crm": False,
                "reason": "no CRM is connected; details saved to this company conversation",
            }
        if state.contact is not None:
            new_phone = normalise_spoken_phone(phone) if phone else None
            await state.hubspot.update_contact(
                contact_id=state.contact.id,
                email=email or None,
                company=company or None,
                first_name=first_name or None,
                last_name=last_name or None,
                phone=new_phone,
            )
            moved = 0
            if new_phone and state.caller_phone and new_phone != state.caller_phone:
                moved = await erp.relink_orders(
                    old_phone=state.caller_phone,
                    new_phone=new_phone,
                    company_id=state.company.id if state.company else "default",
                )
                state.caller_phone = new_phone
            state.customer_name = updated_name or state.contact.display_name
            state.customer_email = updated_email
            if state.conversation_id and state.company:
                await channels.update_conversation_customer(
                    company_id=state.company.id,
                    conversation_id=state.conversation_id,
                    customer_name=state.customer_name,
                    customer_email=state.customer_email,
                    customer_phone=state.caller_phone,
                )
            return {
                "saved_to_crm": True,
                "updated_existing": True,
                "phone_changed": bool(new_phone),
                "orders_moved": moved,
                **(
                    {"note": "That number did not sound complete, so it was not saved."}
                    if phone and not new_phone
                    else {}
                ),
            }
        dictated = normalise_spoken_phone(phone) if phone else None
        contact = await state.hubspot.create_contact(
            phone=dictated or state.caller_phone or "",
            first_name=first_name or None,
            last_name=last_name or None,
            email=email or None,
        )
        state.contact = contact
        state.customer_name = contact.display_name
        state.customer_email = contact.email
        if dictated:
            state.caller_phone = dictated
        await calls.attach_contact(
            call_id=state.call_id,
            hubspot_contact_id=contact.id,
            caller_name=contact.display_name,
        )
        if state.conversation_id and state.company:
            await channels.update_conversation_customer(
                company_id=state.company.id,
                conversation_id=state.conversation_id,
                customer_name=state.customer_name,
                customer_email=state.customer_email,
                customer_phone=state.caller_phone,
            )
        return {
            "saved_to_crm": True,
            "created_new_record": True,
            "name": contact.display_name,
            **(
                {"note": "That number did not sound complete, so it was not saved."}
                if phone and not dictated
                else {}
            ),
        }
    @function_tool()
    @instrumented
    async def record_customer_feedback(
        self,
        context: RunContext[CallState],
        rating: int,
        comment: str = "",
    ) -> dict[str, Any]:
        """Save the caller's voluntary 1-to-5 service rating.
        Call only after the customer has said a rating themselves. Never infer
        or invent a rating from tone or the conversation outcome.
        Args:
            rating: The rating the customer gave, from 1 (poor) to 5 (great).
            comment: Optional short feedback the customer volunteered.
        """
        state = context.userdata
        company_id = state.company.id if state.company else "default"
        result = await calls.record_customer_feedback(
            company_id=company_id,
            call_id=state.call_id,
            rating=rating,
            comment=comment,
        )
        return {"recorded": True, "rating": int(result["rating"])}
    @function_tool()
    @instrumented
    async def log_call_summary(
        self, context: RunContext[CallState], summary: str
    ) -> dict[str, Any]:
        """Write a summary of this call before it ends.
        Call this once, at the end, after recording a voluntary rating if the
        caller gave one. Skip the rating step if the caller declines.
        Args:
            summary: Two sentences on what the caller wanted and what was done.
        """
        state = context.userdata
        await calls.end_call(
            call_id=state.call_id, status="completed", summary=summary
        )
        state.summary_logged = True
        summary_email_status: str | None = None
        if state.company and state.company.escalation_email and not state.is_test:
            notification_id = await channels.queue_notification(
                channel="email",
                recipient=state.company.escalation_email,
                subject=f"Call summary — {state.company.name}",
                body=(
                    f"Voice agent call summary\n\n{summary}\n\n"
                    f"Caller: {state.customer_name or state.caller_phone or 'Unknown'}\n"
                    f"Call ID: {state.call_id}"
                ),
                company_id=state.company.id,
            )
            summary_email_status = await channels.dispatch_notification(notification_id)
        if state.hubspot is None:
            return {
                "logged_to_crm": False,
                "reason": "no CRM is connected",
                "summary_email": summary_email_status,
            }
        if state.contact is None:
            return {
                "logged_to_crm": False,
                "reason": "no contact record for this caller",
                "summary_email": summary_email_status,
            }
        await state.hubspot.log_call_note(
            contact_id=state.contact.id,
            body=f"Voice agent call summary:\n\n{summary}",
        )
        return {"logged_to_crm": True, "summary_email": summary_email_status}
