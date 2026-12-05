from __future__ import annotations

from app.config import settings
from app.services import appointment_links


def test_signed_link_round_trips_appointment_and_company(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "x" * 40)
    monkeypatch.setattr(settings, "public_api_base_url", "https://api.example.test/")

    token = appointment_links.create_management_token(41, "clinic-one")

    assert token is not None
    assert appointment_links.verify_management_token(token) == (41, "clinic-one")
    assert appointment_links.management_url(41, "clinic-one") == (
        f"https://api.example.test/api/public/appointments/{token}"
    )


def test_short_secret_disables_link_creation(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "too-short")
    monkeypatch.setattr(settings, "public_api_base_url", "https://api.example.test")

    assert appointment_links.create_management_token(1, "default") is None
    assert appointment_links.management_url(1, "default") is None
    assert appointment_links.verify_management_token("anything") is None


def test_signature_tampering_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "s" * 32)
    token = appointment_links.create_management_token(5, "default")
    assert token is not None

    encoded, signature = token.split(".", 1)
    altered = f"{encoded}.{('0' if signature[0] != '0' else '1')}{signature[1:]}"

    assert appointment_links.verify_management_token(altered) is None


def test_secret_rotation_invalidates_existing_link(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "a" * 32)
    token = appointment_links.create_management_token(9, "retail")
    assert token is not None

    monkeypatch.setattr(settings, "appointment_link_secret", "b" * 32)

    assert appointment_links.verify_management_token(token) is None


def test_malformed_tokens_are_rejected(monkeypatch) -> None:
    monkeypatch.setattr(settings, "appointment_link_secret", "s" * 32)

    assert appointment_links.verify_management_token("not-a-token") is None
    assert appointment_links.verify_management_token("%%%!.bad-signature") is None
