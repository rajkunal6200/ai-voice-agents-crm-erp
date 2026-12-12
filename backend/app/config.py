"""Single source of truth for configuration.
Nothing else in the codebase calls ``os.getenv`` — import ``settings`` instead.
That keeps the full set of required environment variables discoverable in one
place and lets tests override values without touching the process environment.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
    livekit_url: str = Field(default="", alias="LIVEKIT_URL")
    livekit_api_key: str = Field(default="", alias="LIVEKIT_API_KEY")
    livekit_api_secret: str = Field(default="", alias="LIVEKIT_API_SECRET")
    agent_worker_url: str = Field(default="", alias="AGENT_WORKER_URL")
    sip_outbound_trunk_id: str = Field(default="", alias="SIP_OUTBOUND_TRUNK_ID")
    sip_outbound_trunks_json: str = Field(default="", alias="SIP_OUTBOUND_TRUNKS_JSON")
    sip_provider_address: str = Field(default="", alias="SIP_PROVIDER_ADDRESS")
    sip_provider_username: str = Field(default="", alias="SIP_PROVIDER_USERNAME")
    sip_provider_password: str = Field(default="", alias="SIP_PROVIDER_PASSWORD")
    hubspot_access_token: str = Field(default="", alias="HUBSPOT_ACCESS_TOKEN")
    hubspot_company_tokens_json: str = Field(
        default="", alias="HUBSPOT_COMPANY_TOKENS_JSON"
    )
    hubspot_base_url: str = Field(
        default="https://api.hubapi.com", alias="HUBSPOT_BASE_URL"
    )
    whatsapp_verify_token: str = Field(default="", alias="WHATSAPP_VERIFY_TOKEN")
    whatsapp_app_secret: str = Field(default="", alias="WHATSAPP_APP_SECRET")
    whatsapp_access_token: str = Field(default="", alias="WHATSAPP_ACCESS_TOKEN")
    whatsapp_phone_number_id: str = Field(default="", alias="WHATSAPP_PHONE_NUMBER_ID")
    whatsapp_api_base_url: str = Field(
        default="https://graph.facebook.com/v27.0",
        alias="WHATSAPP_API_BASE_URL",
    )
    notification_email_api_url: str = Field(
        default="", alias="NOTIFICATION_EMAIL_API_URL"
    )
    notification_email_api_token: str = Field(
        default="", alias="NOTIFICATION_EMAIL_API_TOKEN"
    )
    notification_sms_api_url: str = Field(default="", alias="NOTIFICATION_SMS_API_URL")
    resend_api_key: str = Field(default="", alias="RESEND_API_KEY")
    resend_from_email: str = Field(default="", alias="RESEND_FROM_EMAIL")
    gmail_smtp_user: str = Field(default="", alias="GMAIL_SMTP_USER")
    gmail_app_password: str = Field(default="", alias="GMAIL_APP_PASSWORD")
    gmail_smtp_host: str = Field(default="smtp.gmail.com", alias="GMAIL_SMTP_HOST")
    gmail_smtp_port: int = Field(default=587, alias="GMAIL_SMTP_PORT")
    dashboard_bootstrap_email: str = Field(default="", alias="DASHBOARD_BOOTSTRAP_EMAIL")
    dashboard_bootstrap_password: str = Field(
        default="", alias="DASHBOARD_BOOTSTRAP_PASSWORD"
    )
    dashboard_otp_secret: str = Field(default="", alias="DASHBOARD_OTP_SECRET")
    dashboard_session_hours: int = Field(default=12, alias="DASHBOARD_SESSION_HOURS")
    dashboard_allowed_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:5175,http://127.0.0.1:5175",
        alias="DASHBOARD_ALLOWED_ORIGINS",
    )
    appointment_link_secret: str = Field(default="", alias="APPOINTMENT_LINK_SECRET")
    public_api_base_url: str = Field(
        default="http://localhost:8000", alias="PUBLIC_API_BASE_URL"
    )
    google_calendar_client_id: str = Field(default="", alias="GOOGLE_CALENDAR_CLIENT_ID")
    google_calendar_client_secret: str = Field(
        default="", alias="GOOGLE_CALENDAR_CLIENT_SECRET"
    )
    google_calendar_refresh_token: str = Field(
        default="", alias="GOOGLE_CALENDAR_REFRESH_TOKEN"
    )
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5434/voice_crm",
        alias="DATABASE_URL",
    )
    llm_model: str = Field(default="google/gemma-4-31b-it", alias="LLM_MODEL")
    stt_model: str = Field(default="deepgram/nova-3", alias="STT_MODEL")
    stt_language: str = Field(default="en", alias="STT_LANGUAGE")
    tts_model: str = Field(default="inworld/inworld-tts-2-flash", alias="TTS_MODEL")
    tts_voice: str = Field(default="Ashley", alias="TTS_VOICE")
    tts_fallback_model: str = Field(
        default="cartesia/sonic-3", alias="TTS_FALLBACK_MODEL"
    )
    tts_fallback_voice: str = Field(
        default="9626c31c-bec5-4cca-baa8-f8ba9e84c8bc",
        alias="TTS_FALLBACK_VOICE",
    )
    endpointing_min_delay: float = Field(default=0.2, alias="ENDPOINTING_MIN_DELAY")
    endpointing_max_delay: float = Field(default=1.0, alias="ENDPOINTING_MAX_DELAY")
    console_caller_phone: str = Field(default="", alias="CONSOLE_CALLER_PHONE")
    agent_mode: str = Field(default="unified", alias="AGENT_MODE")
    sentry_dsn: str = Field(default="", alias="SENTRY_DSN")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_json: bool = Field(default=False, alias="LOG_JSON")
    environment: str = Field(default="development", alias="ENVIRONMENT")
@lru_cache
def get_settings() -> Settings:
    return Settings()
settings = get_settings()
