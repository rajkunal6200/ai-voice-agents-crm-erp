"""State shared across every agent on a call.
Specialists hand off to each other mid-conversation, so anything that must
survive a handoff lives here rather than on an agent instance. LiveKit carries
it as the session's ``userdata``, reachable from any tool through
``context.userdata``.
The offered appointment slots are the clearest example: scheduling reads them
out, the caller says "the first one", and the booking may well happen after a
detour through another agent. Held on the agent, that mapping would vanish.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.services.companies import Company
from app.services.hubspot import Contact, HubSpotClient


@dataclass
class CallState:
    call_id: str
    caller_phone: str | None = None
    customer_name: str | None = None
    customer_email: str | None = None
    company: Company | None = None
    conversation_id: str | None = None
    sip_participant_identity: str | None = None
    hubspot: HubSpotClient | None = None
    contact: Contact | None = None
    offered_slots: dict[int, datetime] = field(default_factory=dict)
    offered_calendars: dict[int, tuple[str | None, str | None]] = field(default_factory=dict)
    cancellation_candidates: dict[int, int] = field(default_factory=dict)
    pending_cancellation_id: int | None = None
    pending_cancellation_turn: int | None = None
    pending_cancellation_number: int | None = None
    user_turn_count: int = 0
    summary_logged: bool = False
    deal_id: str | None = None
    is_test: bool = False
    handoffs_since_user_turn: int = 0
    @property
    def crm_connected(self) -> bool:
        return self.hubspot is not None
