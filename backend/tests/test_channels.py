
import pytest

from app.errors import IntegrationError
from app.services import channels, companies


def test_parse_whatsapp_text_message() -> None:
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"profile": {"name": "Asha"}}],
                            "messages": [
                                {
                                    "from": "919876543210",
                                    "id": "wamid-test",
                                    "text": {"body": "Mera appointment kal hai?"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }
    parsed = channels.parse_whatsapp_payload(payload)
    assert parsed is not None
    assert parsed["phone"] == "919876543210"
    assert parsed["contact_name"] == "Asha"
    assert "appointment" in parsed["text"]


def test_parse_whatsapp_ignores_non_text() -> None:
    payload = {"entry": [{"changes": [{"value": {"messages": [{"type": "image"}]}}]}]}
    assert channels.parse_whatsapp_payload(payload) is None


async def test_send_whatsapp_uses_meta_graph_api_and_configured_sender(monkeypatch) -> None:
    requests = []

    class FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"messages": [{"id": "wamid-test"}]}

    class FakeClient:
        def __init__(self, *, timeout):
            assert timeout == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, *, headers, json):
            requests.append((url, headers, json))
            return FakeResponse()

    monkeypatch.setattr(channels.settings, "whatsapp_access_token", "test-token")
    monkeypatch.setattr(channels.settings, "whatsapp_api_base_url", "https://graph.example/v27.0")
    monkeypatch.setattr(channels.httpx, "AsyncClient", FakeClient)

    result = await channels.send_whatsapp(
        "919876543210", "Namaste", phone_number_id="test-phone-id"
    )

    assert result["messages"][0]["id"] == "wamid-test"
    assert requests == [
        (
            "https://graph.example/v27.0/test-phone-id/messages",
            {
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
            {
                "messaging_product": "whatsapp",
                "to": "919876543210",
                "type": "text",
                "text": {"body": "Namaste"},
            },
        )
    ]


async def test_send_whatsapp_uses_default_test_sender(monkeypatch) -> None:
    requests = []

    class FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"messages": [{"id": "wamid-test"}]}

    class FakeClient:
        def __init__(self, *, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            requests.append(url)
            return FakeResponse()

    monkeypatch.setattr(channels.settings, "whatsapp_access_token", "test-token")
    monkeypatch.setattr(channels.settings, "whatsapp_phone_number_id", "default-test-id")
    monkeypatch.setattr(channels.httpx, "AsyncClient", FakeClient)

    await channels.send_whatsapp("919876543210", "Test reply")

    assert requests == [
        f"{channels.settings.whatsapp_api_base_url}/default-test-id/messages"
    ]


async def test_send_whatsapp_rejects_unconfigured_delivery(monkeypatch) -> None:
    monkeypatch.setattr(channels.settings, "whatsapp_access_token", "")
    monkeypatch.setattr(channels.settings, "whatsapp_phone_number_id", "")

    with pytest.raises(IntegrationError, match="WhatsApp is not configured"):
        await channels.send_whatsapp("919876543210", "Test reply")


async def test_shared_meta_sender_resolves_to_default_company(monkeypatch) -> None:
    queries = []
    default_row = {"id": "default"}

    async def fake_fetch_one(query, **_params):
        queries.append(query)
        return None if len(queries) == 1 else default_row

    monkeypatch.setattr(companies.settings, "whatsapp_phone_number_id", "meta-test-id")
    monkeypatch.setattr(companies, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(companies, "_company", lambda row: row)

    result = await companies.get_company_by_whatsapp_phone_number_id("meta-test-id")

    assert result == default_row
    assert len(queries) == 2
    assert "id='default'" in queries[1]
    assert "whatsapp_phone_number_id IS NULL" in queries[1]


def test_gmail_smtp_sends_status_email(monkeypatch) -> None:
    sent_messages = []
    smtp_calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            smtp_calls.append((host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def starttls(self, *, context):
            smtp_calls.append(("starttls", context))

        def login(self, username, password):
            smtp_calls.append(("login", username, password))

        def send_message(self, message):
            sent_messages.append(message)

    monkeypatch.setattr(channels.settings, "gmail_smtp_user", "alerts@example.com")
    monkeypatch.setattr(channels.settings, "gmail_app_password", "test-app-password")
    monkeypatch.setattr(channels.settings, "gmail_smtp_host", "smtp.example.com")
    monkeypatch.setattr(channels.settings, "gmail_smtp_port", 587)
    monkeypatch.setattr(channels.smtplib, "SMTP", FakeSMTP)

    assert channels.gmail_smtp_ready()
    channels._send_gmail_sync("owner@example.com", "Appointment booked", "Booking details")

    assert smtp_calls[0] == ("smtp.example.com", 587, 20)
    assert smtp_calls[2] == ("login", "alerts@example.com", "test-app-password")
    assert len(sent_messages) == 1
    message = sent_messages[0]
    assert message["From"] == "alerts@example.com"
    assert message["To"] == "owner@example.com"
    assert message["Subject"] == "Appointment booked"
    assert message.get_content().strip() == "Booking details"
