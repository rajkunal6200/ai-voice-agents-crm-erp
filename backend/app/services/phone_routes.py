"""Manage company-owned inbound phone routes in LiveKit SIP."""

from __future__ import annotations

import json
import re
from typing import Any

import phonenumbers
from livekit import api
from livekit.api.twirp_client import ServerError
from sqlalchemy import text

from app.config import settings
from app.db import fetch_all, transaction
from app.errors import ConfigurationError, ValidationError

MAX_NUMBERS_PER_COMPANY = 10


class PhoneRouteConflictError(RuntimeError):
    """The number is already routed to a different company or provider rule."""


class PhoneRouteUnavailableError(RuntimeError):
    """The configured LiveKit SIP service could not complete the request."""


def normalize_phone_number(raw_number: str) -> str:
    cleaned = re.sub(r"[\s().-]", "", raw_number.strip())
    if not re.fullmatch(r"\+[1-9]\d{7,14}", cleaned):
        raise ValidationError("Enter a phone number with its country code, e.g. +919876543210")
    try:
        parsed = phonenumbers.parse(cleaned, None)
    except phonenumbers.NumberParseException as exc:
        raise ValidationError("Enter a valid international phone number") from exc
    if not phonenumbers.is_valid_number(parsed):
        raise ValidationError("Enter a valid international phone number")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _rule_company_id(rule: Any, agent_name: str) -> str | None:
    room_config = getattr(rule, "room_config", None)
    for agent in getattr(room_config, "agents", ()):
        if getattr(agent, "agent_name", None) != agent_name:
            continue
        try:
            metadata = json.loads(getattr(agent, "metadata", "") or "{}")
        except (json.JSONDecodeError, TypeError):
            return None
        company_id = metadata.get("company_id") if isinstance(metadata, dict) else None
        return str(company_id) if company_id else None
    return None


def _public_route(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "company_id": str(row["company_id"]),
        "phone_number": str(row["phone_number"]),
        "created_at": row["created_at"],
        "removable": bool(row["owns_livekit_trunk"] or row["owns_livekit_dispatch"]),
    }


async def list_company_phone_routes(*, company_id: str) -> list[dict[str, Any]]:
    rows = await fetch_all(
        """SELECT id, company_id, phone_number, created_at,
                  owns_livekit_trunk, owns_livekit_dispatch
           FROM company_inbound_phone_routes
           WHERE company_id=:company_id ORDER BY created_at, id""",
        company_id=company_id,
    )
    return [_public_route(row) for row in rows]


async def _configure_livekit(
    *, company_id: str, phone_number: str
) -> dict[str, Any]:
    if not (settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret):
        raise ConfigurationError(
            "Set LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET on the backend first."
        )

    from agent.main import AGENT_NAME

    lk = api.LiveKitAPI(
        url=settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )
    try:
        inbound = await lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
        trunk = next((item for item in inbound.items if phone_number in item.numbers), None)
        owns_trunk = False
        if trunk and set(trunk.numbers) != {phone_number}:
            raise PhoneRouteConflictError(
                "This number shares a LiveKit trunk with other numbers; an administrator "
                "must review that trunk before it can be assigned."
            )
        if trunk is None:
            trunk = await lk.sip.create_inbound_trunk(
                api.CreateSIPInboundTrunkRequest(
                    trunk=api.SIPInboundTrunkInfo(
                        name=f"inbound {phone_number}",
                        numbers=[phone_number],
                        krisp_enabled=True,
                    )
                )
            )
            owns_trunk = True

        rules = await lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
        attached_rules = [item for item in rules.items if trunk.sip_trunk_id in item.trunk_ids]
        if attached_rules:
            for rule in attached_rules:
                if _rule_company_id(rule, AGENT_NAME) != company_id:
                    raise PhoneRouteConflictError(
                        "This number already has a LiveKit route assigned to another or "
                        "unknown workspace. Ask an administrator to review it."
                    )
            selected_rule = attached_rules[0]
            return {
                "trunk_id": trunk.sip_trunk_id,
                "dispatch_id": selected_rule.sip_dispatch_rule_id,
                "owns_trunk": False,
                "owns_dispatch": False,
            }

        if not owns_trunk:
            raise PhoneRouteConflictError(
                "This number already exists in LiveKit without a company dispatch rule. "
                "Ask an administrator to review it before assigning it."
            )

        try:
            rule = await lk.sip.create_dispatch_rule(
                api.CreateSIPDispatchRuleRequest(
                    name=f"route {phone_number} to {AGENT_NAME}",
                    trunk_ids=[trunk.sip_trunk_id],
                    rule=api.SIPDispatchRule(
                        dispatch_rule_individual=api.SIPDispatchRuleIndividual(
                            room_prefix="call-"
                        )
                    ),
                    room_config=api.RoomConfiguration(
                        agents=[
                            api.RoomAgentDispatch(
                                agent_name=AGENT_NAME,
                                metadata=json.dumps({"company_id": company_id}),
                            )
                        ]
                    ),
                )
            )
        except Exception:
            try:
                await lk.sip.delete_trunk(
                    api.DeleteSIPTrunkRequest(sip_trunk_id=trunk.sip_trunk_id)
                )
            except Exception:
                pass
            raise
        return {
            "trunk_id": trunk.sip_trunk_id,
            "dispatch_id": rule.sip_dispatch_rule_id,
            "owns_trunk": owns_trunk,
            "owns_dispatch": True,
        }
    except PhoneRouteConflictError:
        raise
    except ConfigurationError:
        raise
    except Exception as exc:
        raise PhoneRouteUnavailableError(
            "LiveKit could not configure this number. Check the backend LiveKit settings."
        ) from exc
    finally:
        await lk.aclose()


async def configure_company_phone_route(
    *, company_id: str, phone_number: str
) -> dict[str, Any]:
    normalized_number = normalize_phone_number(phone_number)
    async with transaction() as session:
        # Serialize claims for a number even before its unique row exists.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:number, 0))"),
            {"number": normalized_number},
        )
        company = await session.execute(
            text("SELECT id FROM companies WHERE id=:company_id FOR UPDATE"),
            {"company_id": company_id},
        )
        if not company.first():
            raise ValidationError("Company not found")

        existing = await session.execute(
            text("""SELECT id, company_id, phone_number, created_at,
                          owns_livekit_trunk, owns_livekit_dispatch
                   FROM company_inbound_phone_routes WHERE phone_number=:number"""),
            {"number": normalized_number},
        )
        saved = existing.mappings().first()
        if saved:
            if str(saved["company_id"]) != company_id:
                raise PhoneRouteConflictError(
                    "This phone number is already assigned to another workspace."
                )
            return _public_route(dict(saved))

        count_result = await session.execute(
            text("""SELECT count(*) AS total FROM company_inbound_phone_routes
                   WHERE company_id=:company_id"""),
            {"company_id": company_id},
        )
        if int(count_result.mappings().one()["total"]) >= MAX_NUMBERS_PER_COMPANY:
            raise ValidationError("A workspace can configure at most 10 inbound numbers")

        provider_route = await _configure_livekit(
            company_id=company_id, phone_number=normalized_number
        )
        result = await session.execute(
            text("""INSERT INTO company_inbound_phone_routes
                       (company_id, phone_number, livekit_trunk_id,
                        livekit_dispatch_id, owns_livekit_trunk, owns_livekit_dispatch)
                   VALUES (:company_id, :phone_number, :trunk_id, :dispatch_id,
                           :owns_trunk, :owns_dispatch)
                   RETURNING id, company_id, phone_number, created_at,
                             owns_livekit_trunk, owns_livekit_dispatch"""),
            {
                "company_id": company_id,
                "phone_number": normalized_number,
                **provider_route,
            },
        )
        return _public_route(dict(result.mappings().one()))


async def remove_company_phone_route(*, company_id: str, route_id: int) -> bool:
    async with transaction() as session:
        result = await session.execute(
            text("""SELECT id, livekit_trunk_id, livekit_dispatch_id,
                          owns_livekit_trunk, owns_livekit_dispatch
                   FROM company_inbound_phone_routes
                   WHERE id=:route_id AND company_id=:company_id FOR UPDATE"""),
            {"route_id": route_id, "company_id": company_id},
        )
        route = result.mappings().first()
        if not route:
            return False
        if not route["owns_livekit_trunk"] and not route["owns_livekit_dispatch"]:
            raise PhoneRouteConflictError(
                "This route was configured outside the dashboard and cannot be removed here."
            )
        if not (settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret):
            raise ConfigurationError("LiveKit API settings are required to remove this route")
        lk = api.LiveKitAPI(
            url=settings.livekit_url,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
        try:
            if route["owns_livekit_dispatch"]:
                try:
                    await lk.sip.delete_dispatch_rule(
                        api.DeleteSIPDispatchRuleRequest(
                            sip_dispatch_rule_id=str(route["livekit_dispatch_id"])
                        )
                    )
                except ServerError as exc:
                    if exc.code not in {"not_found", "notfound"}:
                        raise
            if route["owns_livekit_trunk"]:
                try:
                    await lk.sip.delete_trunk(
                        api.DeleteSIPTrunkRequest(
                            sip_trunk_id=str(route["livekit_trunk_id"])
                        )
                    )
                except ServerError as exc:
                    if exc.code not in {"not_found", "notfound"}:
                        raise
        except Exception as exc:
            raise PhoneRouteUnavailableError(
                "LiveKit could not remove this number. Try again or ask an administrator."
            ) from exc
        finally:
            await lk.aclose()

        await session.execute(
            text("DELETE FROM company_inbound_phone_routes WHERE id=:route_id"),
            {"route_id": route_id},
        )
        return True
