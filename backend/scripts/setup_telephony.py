"""Wire a phone number to the agent.
    uv run python -m scripts.setup_telephony --show
    uv run python -m scripts.setup_telephony --inbound +14155550123
    uv run python -m scripts.setup_telephony --inbound +14155550123 --company-id clinic-one
    uv run python -m scripts.setup_telephony --outbound +919876543210
Provider settings can be loaded from SIP_PROVIDER_ADDRESS,
SIP_PROVIDER_USERNAME, and SIP_PROVIDER_PASSWORD in .env. CLI options can
override them for one invocation.
Buying the number is the one step that cannot be scripted — do that in the
LiveKit Cloud dashboard (Telephony → Phone Numbers), or bring one from a
provider. Everything after it is here.
Inbound needs two objects: a *trunk* that owns the number, and a *dispatch
rule* that decides what happens when it rings. The rule is where calls are
routed to the agent, and its ``agent_name`` must match the name the worker
registers under — a mismatch is the classic failure where the call connects to
silence, because the room is created and nobody joins it.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from livekit import api

from agent.main import AGENT_NAME
from app.errors import ConfigurationError
from app.observability.logging import configure_logging, get_logger
from app.services.telephony import country_code_for_number

log = get_logger(__name__)
def _client() -> api.LiveKitAPI:
    from app.config import settings
    if not settings.livekit_api_key:
        raise ConfigurationError("LIVEKIT_API_KEY is required")
    return api.LiveKitAPI(
        url=settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )
async def show(lk: api.LiveKitAPI) -> None:
    inbound = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
    rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
    outbound = await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
    print(f"\n  worker registers as: {AGENT_NAME}\n")
    print(f"  inbound trunks  ({len(inbound.items)})")
    for t in inbound.items:
        print(f"    {t.sip_trunk_id}  {list(t.numbers)}  {t.name!r}")
    print(f"  dispatch rules  ({len(rules.items)})")
    for r in rules.items:
        agents = [a.agent_name for a in r.room_config.agents] if r.room_config else []
        match = "ok" if AGENT_NAME in agents else "MISMATCH — calls will hear silence"
        print(f"    {r.sip_dispatch_rule_id}  agents={agents}  {match}")
    print(f"  outbound trunks ({len(outbound.items)})")
    for t in outbound.items:
        print(f"    {t.sip_trunk_id}  {list(t.numbers)}  {t.name!r}")
    print()
    if inbound.items and not rules.items:
        print("  A trunk with no dispatch rule will ring and go nowhere.")
        print("  Run with --inbound <number> to create the rule.\n")
async def setup_inbound(
    lk: api.LiveKitAPI, number: str, company_id: str = "default"
) -> None:
    """Create the trunk and the rule that routes its calls to the agent."""
    existing = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
    trunk = next((t for t in existing.items if number in t.numbers), None)
    if trunk is None:
        trunk = await lk.sip.create_inbound_trunk(
            api.CreateSIPInboundTrunkRequest(
                trunk=api.SIPInboundTrunkInfo(
                    name=f"inbound {number}",
                    numbers=[number],
                    krisp_enabled=True,
                )
            )
        )
        log.info("inbound_trunk_created", trunk_id=trunk.sip_trunk_id, number=number)
    else:
        log.info("inbound_trunk_exists", trunk_id=trunk.sip_trunk_id)
    rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
    if any(trunk.sip_trunk_id in r.trunk_ids for r in rules.items):
        log.info("dispatch_rule_exists", note="not creating a second one")
        return
    rule = await lk.sip.create_dispatch_rule(
        api.CreateSIPDispatchRuleRequest(
            name=f"route {number} to {AGENT_NAME}",
            trunk_ids=[trunk.sip_trunk_id],
            rule=api.SIPDispatchRule(
                dispatch_rule_individual=api.SIPDispatchRuleIndividual(
                    room_prefix="call-"
                )
            ),
            room_config=api.RoomConfiguration(
                agents=[api.RoomAgentDispatch(
                    agent_name=AGENT_NAME,
                    metadata=json.dumps({"company_id": company_id}),
                )]
            ),
        )
    )
    log.info("dispatch_rule_created", rule_id=rule.sip_dispatch_rule_id)
    print(f"\n  {number} now rings {AGENT_NAME}.")
    print("  Start the worker with: uv run python -m agent.main start\n")
async def setup_outbound(
    lk: api.LiveKitAPI,
    number: str,
    address: str,
    username: str,
    password: str,
    route_country: str = "",
) -> None:
    """Create a SIP trunk and print its destination-country route setting."""
    country = route_country.strip().upper() or country_code_for_number(number)
    if len(country) != 2 or not country.isalpha():
        raise ConfigurationError(
            "Could not infer the outbound route country. Pass --route-country "
            "with an ISO country code, e.g. IN."
        )
    trunk = await lk.sip.create_outbound_trunk(
        api.CreateSIPOutboundTrunkRequest(
            trunk=api.SIPOutboundTrunkInfo(
                name=f"outbound {number}",
                address=address,
                numbers=[number],
                auth_username=username,
                auth_password=password,
            )
        )
    )
    log.info("outbound_trunk_created", trunk_id=trunk.sip_trunk_id)
    routes = json.dumps({country: trunk.sip_trunk_id}, separators=(",", ":"))
    print(
        f"\n  Add this to .env for destinations in {country}:\n\n"
        f"    SIP_OUTBOUND_TRUNKS_JSON='{routes}'\n"
    )
    print(
        "  Merge this country into an existing JSON map when adding more trunks. "
        "The legacy SIP_OUTBOUND_TRUNK_ID remains the fallback.\n"
    )
async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show", action="store_true", help="print current config")
    parser.add_argument("--inbound", metavar="E164", help="number to receive calls on")
    parser.add_argument(
        "--company-id", default="default",
        help="company id for inbound call routing (default: default)",
    )
    parser.add_argument("--outbound", metavar="E164", help="number to call from")
    parser.add_argument("--sip-address", help="provider SIP host, for --outbound")
    parser.add_argument("--sip-user", help="provider SIP username, for --outbound")
    parser.add_argument("--sip-pass", help="provider SIP password, for --outbound")
    parser.add_argument(
        "--route-country",
        help="destination country ISO code for this trunk (e.g. IN); defaults to the DID's country",
    )
    args = parser.parse_args()
    configure_logging()
    from app.config import settings
    lk = _client()
    try:
        if args.inbound:
            await setup_inbound(lk, args.inbound, args.company_id)
        if args.outbound:
            sip_address = args.sip_address or settings.sip_provider_address
            sip_user = args.sip_user or settings.sip_provider_username
            sip_password = args.sip_pass or settings.sip_provider_password
            if not (sip_address and sip_user and sip_password):
                raise ConfigurationError(
                    "--outbound needs provider credentials: set SIP_PROVIDER_ADDRESS, "
                    "SIP_PROVIDER_USERNAME, and SIP_PROVIDER_PASSWORD in .env, "
                    "or pass --sip-address, --sip-user, and --sip-pass"
                )
            await setup_outbound(
                lk,
                args.outbound,
                sip_address,
                sip_user,
                sip_password,
                args.route_country or "",
            )
        if args.show or not (args.inbound or args.outbound):
            await show(lk)
    finally:
        await lk.aclose()
if __name__ == "__main__":
    asyncio.run(main())
