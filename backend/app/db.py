"""Database engine and schema.
Raw SQL, no ORM models. The queries here are small and the shapes the agent
needs are query-specific enough that an ORM would add indirection without
removing much code.
``python -m app.db`` applies the schema through idempotent create, alter, and
constraint statements. The first time a column needs a data backfill, type
change, or a reversible migration, that is the signal to bring in Alembic
rather than to bolt more logic onto this list.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings
from app.observability.logging import configure_logging, get_logger

log = get_logger(__name__)


def _async_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    return url


engine: AsyncEngine = create_async_engine(
    _async_database_url(settings.database_url),
    pool_pre_ping=True,
    pool_recycle=1800,
)
session_factory = async_sessionmaker(engine, expire_on_commit=False)
SCHEMA_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS companies (
        id             TEXT PRIMARY KEY,
        name           TEXT NOT NULL,
        slug           TEXT UNIQUE NOT NULL,
        industry       TEXT NOT NULL DEFAULT 'general',
        phone_number   TEXT,
        whatsapp_number TEXT,
        whatsapp_phone_number_id TEXT,
        timezone       TEXT NOT NULL DEFAULT 'Asia/Kolkata',
        languages      JSONB NOT NULL DEFAULT '["en","hi"]'::jsonb,
        greeting       TEXT,
        instructions   TEXT NOT NULL DEFAULT '',
        escalation_phone TEXT,
        escalation_email TEXT,
        active         BOOLEAN NOT NULL DEFAULT true,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS human_agents (
        id BIGSERIAL PRIMARY KEY,
        company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        phone TEXT NOT NULL,
        email TEXT,
        availability TEXT NOT NULL DEFAULT 'offline'
            CHECK (availability IN ('available','busy','offline')),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS human_agents_available_idx "
    "ON human_agents (company_id, availability, id)",
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id              TEXT PRIMARY KEY,
        company_id      TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        channel         TEXT NOT NULL CHECK (channel IN ('phone','whatsapp','web','multichannel')),
        customer_name   TEXT,
        customer_phone  TEXT,
        customer_email  TEXT,
        language        TEXT NOT NULL DEFAULT 'en',
        status          TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open','waiting','resolved','escalated','closed')),
        summary         TEXT,
        metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
        started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_messages (
        id              BIGSERIAL PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        direction       TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
        sender          TEXT NOT NULL,
        body            TEXT NOT NULL,
        payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS whatsapp_media_jobs (
        id              BIGSERIAL PRIMARY KEY,
        company_id      TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        message_id      TEXT NOT NULL,
        media_id        TEXT NOT NULL,
        media_type      TEXT NOT NULL CHECK (media_type IN ('audio','document')),
        filename        TEXT,
        caption         TEXT,
        status          TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','processing','completed','failed')),
        attempts        INTEGER NOT NULL DEFAULT 0,
        error           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (company_id, message_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS whatsapp_media_jobs_ready_idx ON whatsapp_media_jobs (status, id)",
    """
    INSERT INTO companies (id, name, slug, industry, timezone, languages, greeting, instructions)
    VALUES (
        'default',
        'Default Company',
        'default',
        'general',
        'Asia/Kolkata',
        '["en","hi"]'::jsonb,
        'Hello! How can I help you today?',
        'Answer only from the company knowledge base and clearly escalate unknown requests.'
    )
    ON CONFLICT (id) DO NOTHING
    """,
    "CREATE EXTENSION IF NOT EXISTS vector",
    """
    CREATE TABLE IF NOT EXISTS documents (
        id        BIGSERIAL PRIMARY KEY,
        company_id TEXT NOT NULL DEFAULT 'default',
        title     TEXT NOT NULL,
        body      TEXT NOT NULL,
        embedding vector(384),
        indexed_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS documents_embedding_idx
    ON documents USING hnsw (embedding vector_cosine_ops)
    """,
    """
    CREATE TABLE IF NOT EXISTS calls (
        id              BIGSERIAL PRIMARY KEY,
        call_id         TEXT UNIQUE NOT NULL,
        direction       TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
        from_number     TEXT,
        to_number       TEXT,
        hubspot_contact_id TEXT,
        status          TEXT NOT NULL DEFAULT 'in_progress'
                        CHECK (status IN ('in_progress', 'completed', 'failed')),
        summary         TEXT,
        started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        ended_at        TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS unanswered_questions (
        id BIGSERIAL PRIMARY KEY,
        company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        call_id TEXT,
        conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
        source TEXT NOT NULL CHECK (source IN ('phone','whatsapp')),
        question TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        resolved_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS unanswered_questions_company_idx "
    "ON unanswered_questions (company_id, status, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS customer_feedback (
        id BIGSERIAL PRIMARY KEY,
        company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        call_id TEXT NOT NULL UNIQUE,
        rating SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
        comment TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS customer_feedback_company_idx "
    "ON customer_feedback (company_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS calls_started_at_idx ON calls (started_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS call_events (
        id          BIGSERIAL PRIMARY KEY,
        call_id     TEXT NOT NULL,
        kind        TEXT NOT NULL CHECK (kind IN (
                        'user_speech', 'agent_speech',
                        'tool_call', 'tool_result', 'error'
                    )),
        name        TEXT,
        payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
        latency_ms  INTEGER,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS call_events_call_id_idx ON call_events (call_id, id)",
    "CREATE INDEX IF NOT EXISTS call_events_kind_idx ON call_events (kind, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS products (
        company_id  TEXT NOT NULL DEFAULT 'default' REFERENCES companies(id) ON DELETE CASCADE,
        sku         TEXT NOT NULL,
        name        TEXT NOT NULL,
        price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
        stock_qty   INTEGER NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
        PRIMARY KEY (company_id, sku)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_ref     TEXT PRIMARY KEY,
        company_id    TEXT NOT NULL DEFAULT 'default' REFERENCES companies(id) ON DELETE CASCADE,
        contact_email TEXT,
        contact_phone TEXT,
        status        TEXT NOT NULL DEFAULT 'processing'
                      CHECK (status IN ('processing', 'shipped', 'delivered', 'cancelled')),
        total_cents   INTEGER NOT NULL DEFAULT 0,
        payment_status TEXT NOT NULL DEFAULT 'unpaid',
        invoice_url   TEXT,
        tracking_ref  TEXT,
        placed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        eta           DATE,
        hubspot_deal_id TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS orders_contact_phone_idx ON orders (contact_phone)",
    "CREATE SEQUENCE IF NOT EXISTS order_ref_seq START WITH 6000",
    """
    CREATE TABLE IF NOT EXISTS order_items (
        id        BIGSERIAL PRIMARY KEY,
        company_id TEXT NOT NULL DEFAULT 'default' REFERENCES companies(id) ON DELETE CASCADE,
        order_ref TEXT NOT NULL REFERENCES orders(order_ref) ON DELETE CASCADE,
        sku       TEXT NOT NULL,
        qty       INTEGER NOT NULL CHECK (qty > 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS appointments (
        id                 BIGSERIAL PRIMARY KEY,
        call_id            TEXT,
        hubspot_contact_id TEXT,
        starts_at          TIMESTAMPTZ NOT NULL,
        duration_minutes   INTEGER NOT NULL DEFAULT 30,
        notes              TEXT,
        created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
]
MIGRATION_STATEMENTS: list[str] = [
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS company_id TEXT NOT NULL DEFAULT 'default' "
    "REFERENCES companies(id) ON DELETE CASCADE",
    "ALTER TABLE products DROP CONSTRAINT IF EXISTS products_pkey",
    "ALTER TABLE products ADD CONSTRAINT products_pkey PRIMARY KEY (company_id, sku)",
    "CREATE INDEX IF NOT EXISTS products_company_name_idx ON products (company_id, name)",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS company_id TEXT NOT NULL DEFAULT 'default' "
    "REFERENCES companies(id) ON DELETE CASCADE",
    "CREATE INDEX IF NOT EXISTS orders_company_placed_idx ON orders (company_id, placed_at DESC)",
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS company_id TEXT NOT NULL DEFAULT 'default' "
    "REFERENCES companies(id) ON DELETE CASCADE",
    "UPDATE order_items AS item SET company_id=orders.company_id FROM orders "
    "WHERE item.order_ref=orders.order_ref AND item.company_id='default' "
    "AND orders.company_id<>'default'",
    "CREATE INDEX IF NOT EXISTS order_items_company_sku_idx ON order_items (company_id, sku)",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS hubspot_deal_id TEXT",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status TEXT NOT NULL DEFAULT 'unpaid'",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS invoice_url TEXT",
    "CREATE INDEX IF NOT EXISTS orders_deal_idx ON orders (hubspot_deal_id)",
    "ALTER TABLE calls ADD COLUMN IF NOT EXISTS caller_name TEXT",
    "ALTER TABLE calls ADD COLUMN IF NOT EXISTS company_id TEXT",
    "ALTER TABLE calls ADD COLUMN IF NOT EXISTS channel TEXT",
    "ALTER TABLE calls ADD COLUMN IF NOT EXISTS language TEXT",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS company_id TEXT NOT NULL DEFAULT 'default'",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS whatsapp_phone_number_id TEXT",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS google_calendar_id TEXT",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS google_calendars JSONB "
    "NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS appointment_location TEXT",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS meeting_url TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS companies_whatsapp_phone_number_id_idx "
    "ON companies (whatsapp_phone_number_id) WHERE whatsapp_phone_number_id IS NOT NULL",
    "ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_title_key",
    "CREATE UNIQUE INDEX IF NOT EXISTS documents_company_title_idx "
    "ON documents (company_id, title)",
    "CREATE INDEX IF NOT EXISTS documents_company_id_idx ON documents (company_id)",
    "ALTER TABLE conversations DROP CONSTRAINT IF EXISTS conversations_channel_check",
    "ALTER TABLE conversations ADD CONSTRAINT conversations_channel_check "
    "CHECK (channel IN ('phone','whatsapp','web','multichannel'))",
    "CREATE UNIQUE INDEX IF NOT EXISTS conversations_active_customer_idx "
    "ON conversations (company_id, customer_phone) "
    "WHERE status IN ('open','waiting','escalated') AND customer_phone IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS conversation_message_provider_id_idx "
    "ON conversation_messages ((payload->>'message_id')) WHERE payload ? 'message_id'",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS company_id TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS customer_name TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS customer_phone TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS customer_email TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS timezone TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS google_calendar_id TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS google_event_id TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS calendar_name TEXT",
    "UPDATE appointments a SET google_calendar_id=c.google_calendar_id, calendar_name='Team' "
    "FROM companies c WHERE (a.company_id=c.id OR (c.id='default' AND a.company_id IS NULL)) "
    "AND a.google_calendar_id IS NULL AND c.google_calendar_id IS NOT NULL",
    "UPDATE appointments SET calendar_name='Team' "
    "WHERE calendar_name IS NULL AND google_calendar_id IS NOT NULL",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'confirmed'",
    "ALTER TABLE appointments DROP CONSTRAINT IF EXISTS appointments_starts_at_key",
    "CREATE EXTENSION IF NOT EXISTS btree_gist",
    "DROP INDEX IF EXISTS appointments_tenant_slot_idx",
    "DROP INDEX IF EXISTS appointments_company_slot_idx",
    "DROP INDEX IF EXISTS appointments_legacy_slot_idx",
    "ALTER TABLE appointments DROP CONSTRAINT IF EXISTS appointments_no_overlap",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conname = 'appointments_resource_no_overlap'
              AND conrelid = 'appointments'::regclass
        ) THEN
            ALTER TABLE appointments
            ADD CONSTRAINT appointments_resource_no_overlap
            EXCLUDE USING gist (
                (COALESCE(company_id, 'default')) WITH =,
                (COALESCE(google_calendar_id, '__company__')) WITH =,
                tsrange(
                    starts_at AT TIME ZONE 'UTC',
                    (starts_at AT TIME ZONE 'UTC') + duration_minutes * interval '1 minute',
                    '[)'
                ) WITH &&
            ) WHERE (status = 'confirmed');
        END IF;
    END
    $$
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        id              BIGSERIAL PRIMARY KEY,
        company_id      TEXT,
        conversation_id TEXT,
        appointment_id  BIGINT,
        channel         TEXT NOT NULL CHECK (channel IN ('email','sms','whatsapp')),
        recipient       TEXT NOT NULL,
        subject         TEXT,
        body            TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued','sending','sent','failed')),
        provider_id     TEXT,
        idempotency_key TEXT,
        error           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        sent_at         TIMESTAMPTZ
    )
    """,
    "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ "
    "NOT NULL DEFAULT now()",
    "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS idempotency_key TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS notifications_idempotency_idx "
    "ON notifications (idempotency_key) WHERE idempotency_key IS NOT NULL",
    "ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_status_check",
    "ALTER TABLE notifications ADD CONSTRAINT notifications_status_check "
    "CHECK (status IN ('queued','sending','sent','failed'))",
    """
    CREATE TABLE IF NOT EXISTS escalations (
        id              BIGSERIAL PRIMARY KEY,
        call_id         TEXT REFERENCES calls(call_id) ON DELETE CASCADE,
        conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,
        company_id      TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        caller_name     TEXT,
        caller_phone    TEXT,
        reason          TEXT NOT NULL,
        urgent          BOOLEAN NOT NULL DEFAULT false,
        status          TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open','assigned','resolved')),
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        resolved_at     TIMESTAMPTZ,
        CHECK (call_id IS NOT NULL OR conversation_id IS NOT NULL)
    )
    """,
    "CREATE INDEX IF NOT EXISTS escalations_company_created_idx "
    "ON escalations (company_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS dashboard_users (
        id            BIGSERIAL PRIMARY KEY,
        email         TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role          TEXT NOT NULL CHECK (role IN ('owner','manager','support','auditor')),
        company_id    TEXT REFERENCES companies(id) ON DELETE CASCADE,
        active        BOOLEAN NOT NULL DEFAULT true,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK ((role = 'owner' AND company_id IS NULL) OR
               (role <> 'owner' AND company_id IS NOT NULL))
    )
    """,
    "CREATE INDEX IF NOT EXISTS dashboard_users_company_idx ON dashboard_users (company_id, role)",
    "CREATE UNIQUE INDEX IF NOT EXISTS dashboard_one_owner_idx "
    "ON dashboard_users (role) WHERE role='owner'",
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id              BIGSERIAL PRIMARY KEY,
        company_id      TEXT REFERENCES companies(id) ON DELETE SET NULL,
        actor_user_id   BIGINT REFERENCES dashboard_users(id) ON DELETE SET NULL,
        actor_email     TEXT,
        action          TEXT NOT NULL,
        http_method     TEXT NOT NULL,
        path            TEXT NOT NULL,
        status_code     INTEGER NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS audit_events_company_created_idx "
    "ON audit_events (company_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS dashboard_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id    BIGINT NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS dashboard_sessions_expiry_idx ON dashboard_sessions (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS dashboard_signup_otps (
        email         TEXT PRIMARY KEY,
        code_hash     TEXT NOT NULL,
        attempts      INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        expires_at    TIMESTAMPTZ NOT NULL,
        last_sent_at  TIMESTAMPTZ NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dashboard_signup_rate_limits (
        bucket_hash       TEXT PRIMARY KEY,
        window_started_at TIMESTAMPTZ NOT NULL,
        attempts          INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS company_inbound_phone_routes (
        id                    BIGSERIAL PRIMARY KEY,
        company_id            TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        phone_number          TEXT NOT NULL UNIQUE,
        livekit_trunk_id      TEXT NOT NULL,
        livekit_dispatch_id   TEXT NOT NULL,
        owns_livekit_trunk    BOOLEAN NOT NULL DEFAULT false,
        owns_livekit_dispatch BOOLEAN NOT NULL DEFAULT false,
        created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (company_id, phone_number)
    )
    """,
    "CREATE INDEX IF NOT EXISTS company_inbound_routes_company_idx "
    "ON company_inbound_phone_routes (company_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS agent_test_workspaces (
        company_id TEXT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
        sandbox_company_id TEXT NOT NULL UNIQUE,
        used_seconds INTEGER NOT NULL DEFAULT 0 CHECK (used_seconds >= 0),
        active_session_id UUID,
        latest_session_id UUID,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_test_sessions (
        id UUID PRIMARY KEY,
        company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        sandbox_company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        room_name TEXT NOT NULL UNIQUE,
        call_id TEXT,
        conversation_id TEXT,
        status TEXT NOT NULL DEFAULT 'starting'
            CHECK (status IN ('starting','active','completed','expired','failed')),
        allocated_seconds INTEGER NOT NULL CHECK (allocated_seconds > 0),
        consumed_seconds INTEGER NOT NULL DEFAULT 0 CHECK (consumed_seconds >= 0),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        ended_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_test_sessions_company_idx "
    "ON agent_test_sessions (company_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS appointment_reminders (
        id              BIGSERIAL PRIMARY KEY,
        appointment_id  BIGINT NOT NULL REFERENCES appointments(id) ON DELETE CASCADE,
        reminder_hours  INTEGER NOT NULL CHECK (reminder_hours IN (1, 24)),
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (appointment_id, reminder_hours)
    )
    """,
]
async def apply_schema() -> None:
    """Create the schema. Demo rows come from ``scripts.seed_erp``, not here.
    This module used to seed a few products and orders of its own, which was
    convenient until the demo dataset grew its own home in
    ``scripts/demo_data.py``. Two seeders then described the same catalogue
    differently: three products existed under two SKUs each, and ORD-5001 was
    written twice with different phone numbers, so whichever ran first won.
    Split stock across two rows for one real product and neither row is true.
    """
    async with engine.begin() as conn:
        for statement in SCHEMA_STATEMENTS:
            await conn.execute(text(statement))
        for statement in MIGRATION_STATEMENTS:
            await conn.execute(text(statement))
    log.info(
        "schema_applied",
        statements=len(SCHEMA_STATEMENTS),
        migrations=len(MIGRATION_STATEMENTS),
    )
async def fetch_all(sql: str, **params: Any) -> list[dict[str, Any]]:
    async with session_factory() as session:
        result = await session.execute(text(sql), params)
        return [dict(row) for row in result.mappings()]
async def fetch_one(sql: str, **params: Any) -> dict[str, Any] | None:
    async with session_factory() as session:
        result = await session.execute(text(sql), params)
        row = result.mappings().first()
        return dict(row) if row else None
async def execute_returning(sql: str, **params: Any) -> list[dict[str, Any]]:
    """Run a writing statement that returns rows, and commit it.
    ``fetch_all`` does not commit — it is for reads. An ``UPDATE ... RETURNING``
    run through it reports the rows it changed and then discards them when the
    session closes, which looks like success everywhere except the database.
    """
    async with session_factory() as session:
        result = await session.execute(text(sql), params)
        rows = [dict(row) for row in result.mappings()]
        await session.commit()
        return rows
@asynccontextmanager
async def transaction() -> AsyncIterator[AsyncSession]:
    """A session whose statements commit together or not at all.
    The other helpers here each open their own session, which is right for a
    single statement and wrong for several that depend on each other. Placing
    an order writes the order, its lines and a stock decrement; any one of
    those landing without the others is worse than the order failing outright
    — stock reserved against an order that does not exist, or an order for
    goods that were never taken out of inventory.
    """
    async with session_factory() as session:
        async with session.begin():
            yield session
async def execute(sql: str, **params: Any) -> None:
    async with session_factory() as session:
        await session.execute(text(sql), params)
        await session.commit()
async def _main() -> None:
    configure_logging()
    await apply_schema()
    await engine.dispose()
if __name__ == "__main__":
    asyncio.run(_main())
