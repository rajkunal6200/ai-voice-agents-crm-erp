from app.db import _async_database_url


def test_postgres_url_uses_asyncpg_driver() -> None:
    assert (
        _async_database_url("postgres://user:pass@db.example:5432/voice_crm")
        == "postgresql+asyncpg://user:pass@db.example:5432/voice_crm"
    )


def test_postgresql_url_uses_asyncpg_driver() -> None:
    assert (
        _async_database_url("postgresql://user:pass@db.example:5432/voice_crm")
        == "postgresql+asyncpg://user:pass@db.example:5432/voice_crm"
    )


def test_asyncpg_url_is_unchanged() -> None:
    url = "postgresql+asyncpg://user:pass@db.example:5432/voice_crm"
    assert _async_database_url(url) == url
