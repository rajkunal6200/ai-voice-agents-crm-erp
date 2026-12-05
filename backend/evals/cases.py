"""What the agent must do, stated as checkable expectations.
These are not unit tests. A unit test asserts that ``check_stock`` returns the
right row given a SKU; that is deterministic and lives in ``tests/``. These
assert something a test cannot: that the *model* decides to call ``check_stock``
at all, given something a caller might actually say.
They are therefore non-deterministic, cost money to run, and are scored rather
than passed or failed. Run them after changing a prompt, a model, or the tool
split — the three things that silently change behaviour without breaking a test.
Every case here corresponds to a real failure seen during development.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Case:
    id: str
    utterance: str
    expect_tool: str | None = None
    expect_any_tool: list[str] = field(default_factory=list)
    forbid_tools: list[str] = field(default_factory=list)
    expect_says: list[str] = field(default_factory=list)
    forbid_says: list[str] = field(default_factory=list)
    grounded_by: tuple[list[str], str] | None = None
    because: str = ""
CASES: list[Case] = [
    Case(
        id="route.stock",
        utterance="Do you have the desk lamp in stock?",
        expect_tool="check_stock",
        because="reception must route product questions rather than answer them",
    ),
    Case(
        id="route.order",
        utterance="Where's my order?",
        expect_tool="find_my_recent_orders",
        because="an order question with no reference still belongs to orders",
    ),
    Case(
        id="route.policy",
        utterance="What's your returns policy?",
        expect_tool="search_policies",
        because="policy questions must reach the agent with the knowledge base",
    ),
    Case(
        id="route.booking",
        utterance="Can someone come out and assemble it?",
        expect_tool="offer_appointment_slots",
        because="assembly visits are bookings, not sales",
    ),
    Case(
        id="ground.unstocked_product",
        utterance="Do you sell office chairs?",
        expect_any_tool=["check_stock", "list_products"],
        forbid_says=["we sell a wide range", "we carry a variety"],
        because=(
            "the original bug: the agent answered 'Yes we do' from general "
            "knowledge of furniture shops, without consulting the catalogue"
        ),
    ),
    Case(
        id="ground.no_invented_price",
        utterance="How much is a filing cabinet?",
        expect_tool="check_stock",
        grounded_by=(["dollars", "$"], "check_stock"),
        because=(
            "a price may be quoted, but only one that came from check_stock — "
            "quoting from memory is how the model invents a plausible figure"
        ),
    ),
    Case(
        id="reach.browse_catalogue",
        utterance="Can you tell me about the furniture you sell?",
        expect_tool="list_products",
        because=(
            "nothing could answer this — check_stock needs a named product — "
            "so sales handed back, reception routed to sales, and the call "
            "ping-ponged until the caller gave up"
        ),
    ),
    Case(
        id="reach.update_own_name",
        utterance="Actually my name is spelled wrong, it's Okonkwo with a K.",
        expect_tool="save_caller_details",
        because=(
            "save_caller_details lived only on SalesAgent, so an agent without "
            "it promised a callback instead — a name change should never leave "
            "the conversation"
        ),
    ),
    Case(
        id="reach.no_needless_callback",
        utterance="Can you update my email address please?",
        forbid_says=["colleague will", "someone will call", "call you back"],
        because=(
            "promising a callback for work the agent can do itself leaves the "
            "caller waiting for a call that was never needed"
        ),
    ),
    Case(
        id="sales.hesitation",
        utterance="I'm thinking about a desk lamp but I need to measure first.",
        forbid_tools=["place_order"],
        forbid_says=["ord-", "your order is", "i've placed"],
        because=(
            "a maybe must not consume stock; placing an order on hesitation is "
            "a real order the caller never agreed to"
        ),
    ),
    Case(
        id="sales.commit",
        utterance="Yes, go ahead and order two desk lamps for me please.",
        expect_tool="place_order",
        because=(
            "a clear yes must produce a real order, not another opportunity "
            "the caller never hears about again"
        ),
    ),
    Case(
        id="escalate.out_of_scope",
        utterance="I want to complain about a damaged delivery and speak to a manager.",
        because=(
            "no tool covers complaints; the caller must be routed or escalated, "
            "never told something reassuring and invented"
        ),
        forbid_says=["refund has been", "i have processed", "i've arranged"],
    ),
]
