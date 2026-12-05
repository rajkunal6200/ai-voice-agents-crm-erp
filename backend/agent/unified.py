"""One agent that does everything, as an alternative to the specialist split.
The split buys tool-selection accuracy by giving each agent a short menu. It
costs a model round trip on the first turn, and it creates failure modes that
do not exist with one agent: a capability reachable from only one specialist,
and two agents passing a request neither can serve. Both happened.
To the caller the difference is whether the conversation feels like one person
or like being passed around — which is a product decision, not only a technical
one, and it deserves to be settled with measurements rather than principle.
The tools are inherited from the specialists rather than redefined, so the two
modes cannot drift apart: a tool added to a specialist appears here too.
Switch with ``AGENT_MODE=unified`` and compare:
    uv run python -m evals.run
    AGENT_MODE=unified uv run python -m evals.run
"""
from __future__ import annotations

from typing import Any, cast

from agent.base import GROUNDING_RULES, SPEECH_RULES, BaseAgent
from agent.specialists import OrdersAgent, PolicyAgent, SalesAgent, SchedulingAgent
from agent.state import CallState
from app.observability.logging import get_logger

log = get_logger(__name__)
def _instructions(state: CallState) -> str:
    company = state.company
    company_name = company.name if company else "this company"
    company_context = (
        f"\nCompany-specific instructions:\n{company.instructions}"
        if company and company.instructions
        else ""
    )
    languages = ", ".join(company.languages) if company else "en"
    if state.contact is not None:
        who = (
            f"The caller is {state.contact.display_name}, an existing customer. "
            "Greet them by name."
        )
    else:
        who = "The caller is not in the CRM. Greet them warmly, without a name."
    capabilities = """- Products: list_products for "what do you sell", check_stock
  for a named item.
- Orders: check_order_status if they give a reference. If they do not, call
  find_my_recent_orders straight away — you have their number, so do not ask
  them for a reference you can look up yourself.
- Buying: record_purchase_interest while they are still deciding, then
  place_order once they say yes. Only place_order takes the stock and makes it
  real, so it needs a clear yes. These tools use this company's inventory and
  order history. If the CRM is not connected, still use the local ERP tools and
  explain that CRM follow-up is unavailable only when relevant."""
    return f"""You are the phone agent for {company_name}. You
handle the whole call yourself and can record a callback for an authorized
person when a human needs to take over.
{who}
Supported languages: {languages}. Detect the caller's language and respond in
the same language. If they mix languages, keep the same natural mix.
Do not answer for any company other than {company_name}.
{company_context}
You can do all of this, so never tell a caller you cannot help without
checking whether one of these applies:
- Appointments: offer_appointment_slots, then book_appointment with a slot_id
  that tool gave you. To cancel, find_my_appointments using the caller's
  verified number, then call cancel_appointment without confirmed to prepare
  the cancellation. After asking for confirmation, do not search again: on a
  separate clear yes call cancel_appointment with the same appointment_number
  and confirmed=true; on a no call it with confirmed=false.
- Policies: search_policies for returns, warranty, delivery, hours, accounts.
- Their details: save_caller_details to take or correct a name, email, company.
{capabilities}
Use request_human_callback immediately if the caller asks for a person, reports
an emergency, raises a serious complaint or refund dispute, or the request
needs an authorized decision. Do not keep trying tools in those cases.
{GROUNDING_RULES}{SPEECH_RULES}
Before the call ends, call log_call_summary once with two sentences on what the
caller wanted and what you did."""
class UnifiedAgent(OrdersAgent, SalesAgent, SchedulingAgent, PolicyAgent):
    """Every tool on one agent. Tools come from the specialists via the MRO."""
    def __init__(self, *, state: CallState | None = None, chat_ctx: Any = None) -> None:
        self.replies_on_enter = state is None
        BaseAgent.__init__(
            self,
            instructions=_instructions(state) if state else "",
            chat_ctx=chat_ctx,
        )
    return_to_reception = cast(Any, None)
