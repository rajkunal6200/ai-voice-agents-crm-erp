"""Country-aware SIP trunk selection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config import settings
from app.errors import ConfigurationError
from app.services.telephony import (
    country_code_for_number,
    outbound_trunk_id_for_number,
)


def _config(routes: str = "", fallback: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        sip_outbound_trunks_json=routes,
        sip_outbound_trunk_id=fallback,
    )


def test_indian_and_other_country_destinations_get_country_routes() -> None:
    config = _config('{"IN":"ST_india","US":"ST_us"}')

    assert country_code_for_number("+919876543210") == "IN"
    assert outbound_trunk_id_for_number("+919876543210", config=config) == "ST_india"
    assert country_code_for_number("+14155550123") == "US"
    assert outbound_trunk_id_for_number("+14155550123", config=config) == "ST_us"


def test_legacy_trunk_is_used_when_country_route_is_missing() -> None:
    config = _config('{"IN":"ST_india"}', fallback="ST_legacy")

    assert outbound_trunk_id_for_number("+14155550123", config=config) == "ST_legacy"


def test_missing_route_returns_empty_when_no_fallback_is_set() -> None:
    assert outbound_trunk_id_for_number("+919876543210", config=_config('{"US":"ST_us"}')) == ""


@pytest.mark.parametrize("routes", ["not-json", "[]", '"IN"'])
def test_invalid_country_route_configuration_fails_clearly(routes: str) -> None:
    with pytest.raises(ConfigurationError, match="SIP_OUTBOUND_TRUNKS_JSON"):
        outbound_trunk_id_for_number("+919876543210", config=_config(routes))


@pytest.mark.parametrize("override_cli", [False, True])
async def test_outbound_setup_reads_credentials_from_env_with_cli_override(
    monkeypatch: pytest.MonkeyPatch, override_cli: bool
) -> None:
    import sys

    from scripts import setup_telephony

    monkeypatch.setattr(settings, "sip_provider_address", "carrier.example.test")
    monkeypatch.setattr(settings, "sip_provider_username", "env-user")
    monkeypatch.setattr(settings, "sip_provider_password", "env-password")
    captured: dict[str, str] = {}

    class FakeClient:
        async def aclose(self) -> None:
            return None

    async def fake_setup_outbound(
        _lk: FakeClient,
        number: str,
        address: str,
        username: str,
        password: str,
        route_country: str,
    ) -> None:
        captured.update(
            number=number,
            address=address,
            username=username,
            password=password,
            route_country=route_country,
        )

    monkeypatch.setattr(setup_telephony, "_client", lambda: FakeClient())
    monkeypatch.setattr(setup_telephony, "setup_outbound", fake_setup_outbound)
    argv = ["setup_telephony", "--outbound", "+919876543210"]
    if override_cli:
        argv.extend(
            [
                "--sip-address", "override.example.test",
                "--sip-user", "cli-user",
                "--sip-pass", "cli-password",
            ]
        )
    monkeypatch.setattr(sys, "argv", argv)

    await setup_telephony.main()

    assert captured == {
        "number": "+919876543210",
        "address": "override.example.test" if override_cli else "carrier.example.test",
        "username": "cli-user" if override_cli else "env-user",
        "password": "cli-password" if override_cli else "env-password",
        "route_country": "",
    }
