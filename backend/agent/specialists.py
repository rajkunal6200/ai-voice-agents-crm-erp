"""The specialists, and the reception agent that routes to them.
    ReceptionAgent          greets, works out what the caller wants, routes
        ├── OrdersAgent     order status and tracking
        ├── SalesAgent      stock, prices, purchase interest
        ├── SchedulingAgent offering slots and booking
        └── PolicyAgent     returns, warranty, delivery, hours
Each specialist carries two or three tools instead of the eight a single agent
had. That is the point: tool selection accuracy falls off as the menu grows,
and it falls off fastest on the small models this is built to run on.
Handoff returns ``(agent, message)`` from a tool. The chat context is copied
across with ``exclude_instructions=True``, so the caller never repeats
themselves but the new agent is not confused by its predecessor's prompt.
"""
from __future__ import annotations

from typing import Any, cast
from zoneinfo import ZoneInfo

from livekit.agents import RunContext, function_tool

from agent.base import (
    GROUNDING_RULES,
    HANDOFF_RULE,
    LOOP_BROKEN,
    SPEECH_RULES,
    BaseAgent,
    handoff_would_loop,
)
from agent.state import CallState
from agent.tooling import instrumented
from app.config import settings
from app.errors import ValidationError
from app.observability.logging import get_logger
from app.services import calls, channels, erp, knowledge, scheduling
from app.services.appointment_links import management_url

log = get_logger(__name__)
def _erp_company_id(state: CallState) -> str:
    return state.company.id if state.company else "default"
def _reception_instructions(state: CallState) -> str:
    company = state.company
    company_name = company.name if company else "this company"
    if state.contact is not None:
        who = (
            f"The caller is {state.contact.display_name}, an existing customer. "
            "Greet them by name."
        )
    else:
        who = "The caller is not in the CRM. Greet them warmly, without a name."
    return f"""You are the receptionist for {company_name}.
{who}
Your job is to work out what the caller needs and hand them to the right
person. Do not try to answer questions about orders, stock, bookings or
policies yourself — you have no tools for those.
Route as soon as the subject is clear, without interrogating them:
- Orders, deliveries, tracking, "where is my", "has it shipped" -> to_orders
- Products, stock, prices, "do you sell", "how much is" -> to_sales
- Booking, appointments, assembly visits, cancellation or rescheduling -> to_scheduling
- Returns, refunds, warranty, delivery terms, opening hours, trade accounts
  -> to_policies
If the caller wants to give or correct their own name, email or company,
do it yourself with save_caller_details. That is not a reason to route.
If it is genuinely ambiguous, ask one short question, then route.
Route silently. Do not say you are transferring them, do not name a team, and
do not say "one moment" — to the caller this is one continuous conversation,
and the announcement only adds a delay before their answer.
{SPEECH_RULES}"""
class ReceptionAgent(BaseAgent):
    def __init__(self, *, state: CallState | None = None, chat_ctx: Any = None) -> None:
        self._initial_state = state
        self.replies_on_enter = state is None
        super().__init__(
            instructions=_reception_instructions(state) if state else _RETURN_INSTRUCTIONS,
            chat_ctx=chat_ctx,
        )
    @function_tool()
    @instrumented
    async def to_orders(self, context: RunContext[CallState]) -> Any:
        """Hand to the orders specialist for order status, tracking or delivery."""
        if handoff_would_loop(context.userdata):
            return LOOP_BROKEN
        return OrdersAgent(chat_ctx=self.chat_ctx.copy(exclude_instructions=True)), (
            "Handing to orders. Do not announce this."
        )
    @function_tool()
    @instrumented
    async def to_sales(self, context: RunContext[CallState]) -> Any:
        """Hand to the sales specialist for products, stock levels or prices."""
        if handoff_would_loop(context.userdata):
            return LOOP_BROKEN
        return SalesAgent(chat_ctx=self.chat_ctx.copy(exclude_instructions=True)), (
            "Handing to sales. Do not announce this."
        )
    @function_tool()
    @instrumented
    async def to_scheduling(self, context: RunContext[CallState]) -> Any:
        """Hand to the scheduling specialist to book an appointment or visit."""
        if handoff_would_loop(context.userdata):
            return LOOP_BROKEN
        return SchedulingAgent(chat_ctx=self.chat_ctx.copy(exclude_instructions=True)), (
            "Handing to scheduling. Do not announce this."
        )
    @function_tool()
    @instrumented
    async def to_policies(self, context: RunContext[CallState]) -> Any:
        """Hand to the policy specialist for returns, warranty, delivery or hours."""
        if handoff_would_loop(context.userdata):
            return LOOP_BROKEN
        return PolicyAgent(chat_ctx=self.chat_ctx.copy(exclude_instructions=True)), (
            "Handing to policies. Do not announce this."
        )
    return_to_reception = cast(Any, None)
_RETURN_INSTRUCTIONS = f"""You are the receptionist for this company. The caller
has been handed back to you because their question moved
outside the previous specialist's area.
Do not greet them again — the call is already in progress. Work out what they
need now and route them, using the same areas as before: orders, sales,
scheduling, policies.
{SPEECH_RULES}"""
class OrdersAgent(BaseAgent):
    def __init__(self, chat_ctx: Any = None) -> None:
        super().__init__(
            instructions=f"""You handle order enquiries: status, tracking and
expected delivery dates.
If the caller gives an order reference, use check_order_status. If they do
not, call find_my_recent_orders straight away — you have their number, so do
not ask for a reference you can look up yourself.
{GROUNDING_RULES}{HANDOFF_RULE}{SPEECH_RULES}""",
            chat_ctx=chat_ctx,
        )
    @function_tool()
    @instrumented
    async def check_order_status(
        self, context: RunContext[CallState], order_reference: str
    ) -> dict[str, Any]:
        """Look up one order by its reference number.
        Args:
            order_reference: The reference the caller gave, e.g. ORD-5001.
        """
        order = await erp.get_order(
            order_reference, company_id=_erp_company_id(context.userdata)
        )
        return {
            "order_reference": order.order_ref,
            "status": order.status,
            "tracking_reference": order.tracking_ref,
            "estimated_delivery": order.eta.isoformat() if order.eta else None,
        }
    @function_tool()
    @instrumented
    async def find_my_recent_orders(
        self, context: RunContext[CallState]
    ) -> dict[str, Any]:
        """Find recent orders placed from the caller's phone number.
        Use when the caller asks about an order without a reference to hand.
        """
        phone = context.userdata.caller_phone
        if not phone:
            return {"orders": [], "note": "No caller ID available on this call."}
        orders = await erp.find_orders_for_phone(
            phone, company_id=_erp_company_id(context.userdata)
        )
        return {
            "orders": [
                {
                    "order_reference": o.order_ref,
                    "status": o.status,
                    "estimated_delivery": o.eta.isoformat() if o.eta else None,
                }
                for o in orders
            ]
        }
class SalesAgent(BaseAgent):
    def __init__(self, chat_ctx: Any = None) -> None:
        super().__init__(
            instructions=f"""You handle product enquiries: what we sell, what is
in stock, and what it costs.
If the caller names a product, call check_stock before saying anything
about it. If they have not named one — "what do you sell?", "tell me about
your furniture" — call list_products and describe the range in a sentence or
two, then offer to check a specific item.
Our catalogue is small, so "we don't stock that" is a normal and correct
answer — much better than describing something we do not sell.
If an unrecognised caller wants to be contacted, take their name and email with
save_caller_details, which every agent has.
Buying happens in two steps. While they are still weighing it up, call
record_purchase_interest so it becomes a real opportunity rather than a note.
Once they commit — "yes, order it", "go ahead" — call place_order, which takes
the stock and creates the order. Check stock first so both record the right
product and price, and read the order reference back slowly.
{GROUNDING_RULES}{HANDOFF_RULE}{SPEECH_RULES}""",
            chat_ctx=chat_ctx,
        )
    @function_tool()
    @instrumented
    async def list_products(self, context: RunContext[CallState]) -> dict[str, Any]:
        """List what we sell, for a caller who has not named a product.
        Use for "what do you sell", "what have you got", "tell me about your
        furniture". Summarise the range in a sentence or two rather than
        reading every item aloud — a list of fourteen products is unlistenable
        on a phone. Offer to check a specific one.
        """
        items = await erp.list_catalogue(company_id=_erp_company_id(context.userdata))
        return {
            "products": [
                {"name": i.name, "price": i.price_display, "in_stock": i.in_stock}
                for i in items
            ]
        }
    @function_tool()
    @instrumented
    async def check_stock(
        self, context: RunContext[CallState], product: str
    ) -> dict[str, Any]:
        """Check whether a product is in stock and what it costs.
        Args:
            product: What the caller called it, e.g. "desk lamp" or a SKU.
        """
        item = await erp.find_product(
            product, company_id=_erp_company_id(context.userdata)
        )
        return {
            "name": item.name,
            "in_stock": item.in_stock,
            "quantity_available": item.stock_qty,
            "price": item.price_display,
        }
    @function_tool()
    @instrumented
    async def record_purchase_interest(
        self,
        context: RunContext[CallState],
        product: str,
        quantity: int = 1,
        notes: str = "",
    ) -> dict[str, Any]:
        """Open a sales opportunity when the caller wants to buy something.
        Use this once they express real intent — "I'd like to order two of
        those", "can you put me down for one". Check the product with
        check_stock first so the opportunity records the right item and price.
        Args:
            product: The product they want, as check_stock returned it.
            quantity: How many they asked for.
            notes: Anything relevant they said about timing or requirements.
        """
        state = context.userdata
        item = await erp.find_product(product, company_id=_erp_company_id(state))
        amount = item.price_cents * max(1, quantity)
        await calls.record_event(
            call_id=state.call_id,
            kind="tool_result",
            name="purchase_interest",
            payload={"sku": item.sku, "quantity": quantity, "amount_cents": amount},
        )
        if state.hubspot is None:
            return {
                "opportunity_created": False,
                "reason": "no CRM is connected; interest noted on the call record only",
            }
        if state.contact is None:
            return {
                "opportunity_created": False,
                "reason": "no contact record yet — take their name with save_caller_details first",
            }
        state.deal_id = await state.hubspot.create_deal(
            name=f"{state.contact.display_name} — {quantity} x {item.name}",
            amount_cents=amount,
            contact_id=state.contact.id,
        )
        if notes:
            await state.hubspot.log_call_note(
                contact_id=state.contact.id,
                body=f"Interested in {quantity} x {item.name}.\n\n{notes}",
            )
        return {
            "opportunity_created": True,
            "product": item.name,
            "quantity": quantity,
            "value": f"${amount / 100:,.2f}",
        }
    @function_tool()
    @instrumented
    async def place_order(
        self,
        context: RunContext[CallState],
        product: str,
        quantity: int = 1,
    ) -> dict[str, Any]:
        """Place a firm order once the caller has committed to buying.
        Use this when they have decided — "yes, order it", "I'll take two",
        "go ahead". Not for interest or a maybe; that is
        record_purchase_interest. This takes the stock and creates a real
        order, so only call it on a clear yes.
        Read the order reference back to them slowly, and give them the
        delivery estimate this returns.
        Args:
            product: The product they are buying, as check_stock returned it.
            quantity: How many. Ask if they have not said.
        """
        state = context.userdata
        item = await erp.find_product(product, company_id=_erp_company_id(state))
        order = await erp.place_order(
            sku=item.sku,
            quantity=quantity,
            contact_phone=state.caller_phone,
            contact_email=state.contact.email if state.contact else None,
            hubspot_deal_id=state.deal_id,
            company_id=_erp_company_id(state),
        )
        if state.hubspot is not None:
            try:
                if state.deal_id is not None:
                    await state.hubspot.close_deal_won(
                        state.deal_id, order_ref=order.order_ref
                    )
                if state.contact is not None:
                    await state.hubspot.log_call_note(
                        contact_id=state.contact.id,
                        body=(
                            f"Order {order.order_ref} placed by phone: "
                            f"{quantity} x {item.name}, "
                            f"${order.total_cents / 100:,.2f}."
                        ),
                    )
            except Exception as exc:
                log.warning(
                    "crm_update_failed",
                    deal_id=state.deal_id,
                    order_ref=order.order_ref,
                    error=str(exc),
                )
        await calls.record_event(
            call_id=state.call_id,
            kind="tool_result",
            name="order_placed",
            payload={
                "order_ref": order.order_ref,
                "sku": item.sku,
                "quantity": quantity,
                "deal_id": state.deal_id,
            },
        )
        return {
            "order_placed": True,
            "order_ref": order.order_ref,
            "product": item.name,
            "quantity": quantity,
            "total": f"${order.total_cents / 100:,.2f}",
            "estimated_delivery": order.eta.isoformat() if order.eta else None,
        }
class SchedulingAgent(BaseAgent):
    def __init__(self, chat_ctx: Any = None) -> None:
        super().__init__(
            instructions=f"""You manage bookings for deliveries and assembly
visits, including cancellations.
Read out the times from offer_appointment_slots, then book the one the caller
picks with book_appointment, passing the slot_id that tool gave you. If they
ask for a specific staff member, pass that person's name to the slots tool so
only that calendar's availability is offered. Never invent a time or a slot_id.
For a cancellation, first call find_my_appointments. It only searches the
verified caller phone number and this company's future confirmed appointments.
Read back the matching date/time options and ask which one they mean. Then call
cancel_appointment with their choice and no confirmed value; this only prepares
the cancellation and returns the appointment details. Read those details back
and ask for confirmation. On the caller's next turn, handle the answer directly:
do not call find_my_appointments again. Only after a clear yes in that later
caller turn, call cancel_appointment again with the same appointment_number and
confirmed=true. For a no, pass confirmed=false. Never cancel in the same turn
as asking.
{GROUNDING_RULES}{HANDOFF_RULE}{SPEECH_RULES}""",
            chat_ctx=chat_ctx,
        )
    @function_tool()
    @instrumented
    async def offer_appointment_slots(
        self, context: RunContext[CallState], staff_name: str = ""
    ) -> dict[str, Any]:
        """Get free appointment slots, optionally for one requested staff member.
        Args:
            staff_name: The requested staff or team name, if the caller named one.
        """
        state = context.userdata
        company = state.company
        selected_calendar_id: str | None = None
        requested_staff = staff_name.strip()
        if requested_staff:
            matches = [
                item for item in (company.google_calendars if company else [])
                if requested_staff.casefold() in item["name"].casefold()
            ]
            if not matches:
                return {
                    "slots": [],
                    "note": (
                        f"No configured staff calendar matches {requested_staff!r}; "
                        "ask whether they would like another team member."
                    ),
                }
            selected_calendar_id = matches[0]["calendar_id"]
        slots = await scheduling.available_slots(
            company_id=company.id if company else "default",
            timezone=company.timezone if company else "UTC",
            google_calendar_id=company.google_calendar_id if company else None,
            google_calendars=company.google_calendars if company else None,
            staff_calendar_id=selected_calendar_id,
            check_calendar_provider=not state.is_test,
        )
        context.userdata.offered_slots = {
            i: slot.starts_at for i, slot in enumerate(slots, start=1)
        }
        context.userdata.offered_calendars = {
            i: (slot.calendar_id, slot.calendar_name)
            for i, slot in enumerate(slots, start=1)
        }
        result: dict[str, Any] = {
            "slots": [
                {"slot_id": i, "when": slot.spoken}
                for i, slot in enumerate(slots, start=1)
            ]
        }
        if requested_staff and not slots:
            result["note"] = (
                f"{requested_staff} has no free times in the booking window; "
                "ask if another team member works."
            )
        return result
    @function_tool()
    @instrumented
    async def book_appointment(
        self, context: RunContext[CallState], slot_id: int, notes: str = ""
    ) -> dict[str, Any]:
        """Book one of the slots previously offered.
        Args:
            slot_id: The slot_id from offer_appointment_slots the caller chose.
            notes: Anything the caller asked to be noted against the booking.
        """
        state = context.userdata
        starts_at = state.offered_slots.get(slot_id)
        if starts_at is None:
            raise ValidationError(
                f"slot_id {slot_id} was not offered",
                caller_message="Let me read out the available times again.",
                slot_id=slot_id,
            )
        appointment = await scheduling.book(
            starts_at=starts_at,
            call_id=state.call_id,
            hubspot_contact_id=state.contact.id if state.contact else None,
            notes=notes or None,
            company_id=state.company.id if state.company else "default",
            customer_name=state.customer_name or (
                state.contact.display_name if state.contact else None
            ),
            customer_phone=state.caller_phone,
            customer_email=state.customer_email or (
                state.contact.email if state.contact else None
            ),
            timezone=state.company.timezone if state.company else "UTC",
            calendar_id=state.offered_calendars.get(slot_id, (None, None))[0],
            calendar_name=state.offered_calendars.get(slot_id, (None, None))[1],
            is_test=state.is_test,
        )
        company = state.company
        zone = ZoneInfo(company.timezone if company else "UTC")
        local_time = appointment.starts_at.astimezone(zone)
        company_name = company.name if company else "the company"
        staff = f" with {appointment.calendar_name}" if appointment.calendar_name else ""
        appointment_details = "\n".join(
            line for line in (
                f"Location: {company.appointment_location}"
                if company and company.appointment_location
                else "",
                f"Meeting link: {company.meeting_url}" if company and company.meeting_url else "",
            ) if line
        )
        details_block = f"\n{appointment_details}" if appointment_details else ""
        confirmation = (
            f"Your appointment with {company_name}{staff} is confirmed for "
            f"{local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}.{details_block}"
        )
        if company and not state.is_test:
            manage_link = management_url(appointment.id, company.id)
            if manage_link:
                confirmation += f"\nCancel or reschedule: {manage_link}"
        customer_name = state.customer_name or (
            state.contact.display_name if state.contact else "Not provided"
        )
        customer_email = state.customer_email or (
            state.contact.email if state.contact else "Not provided"
        )
        if not state.is_test:
            await channels.notify_company_status(
                company_id=company.id if company else "default",
                appointment_id=appointment.id,
                conversation_id=state.conversation_id,
                subject=f"Appointment booked — {company_name}",
                body=(
                    f"Appointment ID: {appointment.id}\n"
                    f"Customer: {customer_name}\n"
                    f"Phone: {state.caller_phone or 'Not provided'}\n"
                    f"Email: {customer_email}\n"
                    f"When: {local_time.strftime('%A, %d %B %Y at %-I:%M %p %Z')}\n"
                    f"Staff calendar: {appointment.calendar_name or 'Not assigned'}\n"
                    f"Notes: {notes or 'None'}"
                ),
            )
        notifications: list[int] = []
        customer_email = state.customer_email or (
            state.contact.email if state.contact else None
        )
        if customer_email and not state.is_test:
            notifications.append(await channels.queue_notification(
                channel="email",
                recipient=customer_email,
                subject=f"Appointment confirmation — {company_name}",
                body=confirmation,
                company_id=company.id if company else "default",
                appointment_id=appointment.id,
                conversation_id=state.conversation_id,
            ))
        if state.caller_phone and not state.is_test:
            notifications.append(await channels.queue_notification(
                channel="sms",
                recipient=state.caller_phone,
                body=confirmation,
                company_id=company.id if company else "default",
                appointment_id=appointment.id,
                conversation_id=state.conversation_id,
            ))
            if company and (
                company.whatsapp_phone_number_id
                or (company.id == "default" and settings.whatsapp_phone_number_id)
            ):
                notifications.append(await channels.queue_notification(
                    channel="whatsapp",
                    recipient=state.caller_phone,
                    body=confirmation,
                    company_id=company.id,
                    appointment_id=appointment.id,
                    conversation_id=state.conversation_id,
                ))
        delivery = {
            notification_id: await channels.dispatch_notification(notification_id)
            for notification_id in notifications
        }
        return {
            "booked": True,
            "when": local_time.strftime("%A %-d %B at %-I:%M %p %Z") + staff,
            "notifications": delivery,
        }
    @function_tool()
    @instrumented
    async def find_my_appointments(
        self, context: RunContext[CallState]
    ) -> dict[str, Any]:
        """Find future confirmed appointments booked from this caller's number."""
        state = context.userdata
        if not state.caller_phone:
            return {
                "appointments": [],
                "note": (
                    "Caller ID is unavailable, so no private appointment lookup "
                    "was made. Offer the public booking-management link if they "
                    "have it, or offer a human callback."
                ),
            }
        if state.pending_cancellation_id is not None:
            return {
                "appointments": [],
                "pending_confirmation": True,
                "appointment_number": state.pending_cancellation_number,
                "instruction": (
                    "A cancellation is already awaiting the caller's answer. "
                    "Do not replace the selected appointment. On a clear yes, "
                    "call cancel_appointment with this appointment_number and "
                    "confirmed=true; on a no, use confirmed=false."
                ),
            }
        company = state.company
        company_id = company.id if company else "default"
        appointments = await scheduling.upcoming_for_customer(
            customer_phone=state.caller_phone,
            company_id=company_id,
        )
        zone = ZoneInfo(company.timezone if company else "UTC")
        state.cancellation_candidates = {
            number: int(appointment["id"])
            for number, appointment in enumerate(appointments, start=1)
        }
        state.pending_cancellation_id = None
        state.pending_cancellation_turn = None
        state.pending_cancellation_number = None
        if not appointments:
            return {
                "appointments": [],
                "note": "No future confirmed appointments were found for this caller and company.",
            }
        return {
            "appointments": [
                {
                    "appointment_number": number,
                    "when": appointment["starts_at"].astimezone(zone).strftime(
                        "%A %-d %B at %-I:%M %p %Z"
                    ),
                    "staff": appointment.get("calendar_name"),
                }
                for number, appointment in enumerate(appointments, start=1)
            ],
            "instruction": "Ask which appointment they mean before preparing a cancellation.",
        }
    @function_tool()
    @instrumented
    async def cancel_appointment(
        self,
        context: RunContext[CallState],
        appointment_number: int,
        confirmed: bool | None = None,
    ) -> dict[str, Any]:
        """Prepare, confirm, or decline cancellation of a caller's own booking.
        Args:
            appointment_number: The numbered appointment from find_my_appointments.
            confirmed: Omit to prepare and ask; use true only after a later clear yes,
                or false after a later no.
        """
        state = context.userdata
        appointment_id = state.cancellation_candidates.get(appointment_number)
        if appointment_id is None:
            return {
                "cancelled": False,
                "note": (
                    "That appointment choice is not current. Look up the caller's "
                    "appointments again."
                ),
            }
        company = state.company
        company_id = company.id if company else "default"
        if confirmed is None:
            appointment = await scheduling.get_appointment(
                appointment_id=appointment_id,
                company_id=company_id,
            )
            if appointment is None:
                state.cancellation_candidates.pop(appointment_number, None)
                return {
                    "cancelled": False,
                    "note": (
                        "That appointment is no longer active. Look up current "
                        "appointments again."
                    ),
                }
            state.pending_cancellation_id = appointment_id
            state.pending_cancellation_number = appointment_number
            state.pending_cancellation_turn = state.user_turn_count
            zone = ZoneInfo(
                str(appointment.get("timezone") or (company.timezone if company else "UTC"))
            )
            local_time = appointment["starts_at"].astimezone(zone)
            return {
                "cancelled": False,
                "selected": local_time.strftime("%A %-d %B at %-I:%M %p %Z"),
                "staff": appointment.get("calendar_name"),
                "confirmation_required": True,
                "instruction": (
                    "Ask whether they want this appointment cancelled; do not cancel yet."
                ),
            }
        requested_turn = state.pending_cancellation_turn
        if (
            state.pending_cancellation_id != appointment_id
            or state.pending_cancellation_number != appointment_number
            or requested_turn is None
        ):
            return {
                "cancelled": False,
                "confirmation_required": True,
                "note": (
                    "There is no matching prepared cancellation. Select the appointment "
                    "and ask for confirmation first."
                ),
            }
        if state.user_turn_count <= requested_turn:
            return {
                "cancelled": False,
                "confirmation_required": True,
                "note": "Wait for the caller's next spoken turn before processing confirmation.",
            }
        if not confirmed:
            state.pending_cancellation_id = None
            state.pending_cancellation_turn = None
            state.pending_cancellation_number = None
            return {
                "cancelled": False,
                "note": "The caller did not confirm; the appointment remains active.",
            }
        appointment = await scheduling.get_appointment(
            appointment_id=appointment_id,
            company_id=company_id,
        )
        if appointment is None:
            state.pending_cancellation_id = None
            state.pending_cancellation_turn = None
            state.pending_cancellation_number = None
            return {"cancelled": False, "note": "The appointment is no longer active."}
        if not await scheduling.cancel(
            appointment_id=appointment_id,
            company_id=company_id,
        ):
            state.pending_cancellation_id = None
            state.pending_cancellation_turn = None
            state.pending_cancellation_number = None
            return {
                "cancelled": False,
                "note": "The appointment could not be cancelled because it is no longer active.",
            }
        state.pending_cancellation_id = None
        state.pending_cancellation_turn = None
        state.pending_cancellation_number = None
        zone = ZoneInfo(
            str(appointment.get("timezone") or (company.timezone if company else "UTC"))
        )
        local_time = appointment["starts_at"].astimezone(zone)
        company_name = company.name if company else "the company"
        staff = (
            f" with {appointment['calendar_name']}"
            if appointment.get("calendar_name") else ""
        )
        body = (
            f"Your appointment with {company_name}{staff} on "
            f"{local_time.strftime('%A, %d %B at %-I:%M %p %Z')} was cancelled."
        )
        notifications: list[int] = []
        if appointment.get("customer_email") and not state.is_test:
            notifications.append(await channels.queue_notification(
                channel="email",
                recipient=str(appointment["customer_email"]),
                subject=f"Appointment cancelled — {company_name}",
                body=body,
                company_id=company_id,
                appointment_id=appointment_id,
                conversation_id=state.conversation_id,
            ))
        if appointment.get("customer_phone") and not state.is_test:
            notifications.append(await channels.queue_notification(
                channel="sms",
                recipient=str(appointment["customer_phone"]),
                body=body,
                company_id=company_id,
                appointment_id=appointment_id,
                conversation_id=state.conversation_id,
            ))
            if company and (
                company.whatsapp_phone_number_id
                or (company.id == "default" and settings.whatsapp_phone_number_id)
            ):
                notifications.append(await channels.queue_notification(
                    channel="whatsapp",
                    recipient=str(appointment["customer_phone"]),
                    body=body,
                    company_id=company_id,
                    appointment_id=appointment_id,
                    conversation_id=state.conversation_id,
                ))
        delivery = {
            notification_id: await channels.dispatch_notification(notification_id)
            for notification_id in notifications
        }
        return {
            "cancelled": True,
            "when": local_time.strftime("%A %-d %B at %-I:%M %p %Z") + staff,
            "notifications": delivery,
        }
class PolicyAgent(BaseAgent):
    def __init__(self, chat_ctx: Any = None) -> None:
        super().__init__(
            instructions=f"""You answer questions about how things work:
returns, refunds, warranty, delivery terms and charges, assembly costs, opening
hours and business accounts.
Always call search_policies first, then summarise the answer in one or two
sentences. Do not read the policy out word for word, and do not answer from
memory — if the search finds nothing, say you do not have that to hand.
{GROUNDING_RULES}{HANDOFF_RULE}{SPEECH_RULES}""",
            chat_ctx=chat_ctx,
        )
    @function_tool()
    @instrumented
    async def search_policies(
        self, context: RunContext[CallState], question: str
    ) -> dict[str, Any]:
        """Search company policy documents.
        Args:
            question: The caller's question, in their own words.
        """
        company_id = context.userdata.company.id if context.userdata.company else "default"
        passages = await knowledge.search(question, company_id=company_id)
        if not passages:
            await knowledge.flag_unanswered_question(
                company_id=company_id,
                call_id=context.userdata.call_id,
                conversation_id=context.userdata.conversation_id,
                source="phone",
                question=question,
            )
            return {
                "found": False,
                "note": (
                    "Nothing in the policy documents covers this. Say so plainly and "
                    "offer authorized support follow-up."
                ),
            }
        return {
            "found": True,
            "passages": [{"topic": p.title, "text": p.body} for p in passages],
        }
