"""Country-aware selection for outbound LiveKit SIP trunks."""

from __future__ import annotations

import json
from typing import Any

import phonenumbers

from app.config import settings
from app.errors import ConfigurationError


def country_code_for_number(phone_number: str) -> str:
    """Return the ISO country/region code for an E.164 phone number."""
    try:
        parsed_number = phonenumbers.parse(phone_number, None)
    except phonenumbers.NumberParseException:
        return ""
    return phonenumbers.region_code_for_number(parsed_number) or ""


def outbound_trunk_id_for_number(
    phone_number: str,
    *,
    config: Any = settings,
) -> str:
    """Pick the configured trunk for a destination, with a legacy fallback.

    ``SIP_OUTBOUND_TRUNKS_JSON`` maps destination ISO country codes to trunk
    IDs, for example ``{"IN":"ST_india","US":"ST_us"}``. Existing
    deployments can keep using ``SIP_OUTBOUND_TRUNK_ID`` as the default.
    """
    raw_routes = config.sip_outbound_trunks_json.strip()
    routes: dict[str, str] = {}
    if raw_routes:
        try:
            parsed = json.loads(raw_routes)
        except json.JSONDecodeError as exc:
            raise ConfigurationError(
                "SIP_OUTBOUND_TRUNKS_JSON must be a JSON object of country codes to trunk IDs"
            ) from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError(
                "SIP_OUTBOUND_TRUNKS_JSON must be a JSON object of country codes to trunk IDs"
            )
        routes = {
            str(country).strip().upper(): str(trunk).strip()
            for country, trunk in parsed.items()
            if str(country).strip() and str(trunk).strip()
        }

    region = country_code_for_number(phone_number)
    return routes.get(region, "") or config.sip_outbound_trunk_id
