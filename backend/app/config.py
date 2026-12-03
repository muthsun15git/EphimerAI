"""Application settings loaded from environment variables / .env.

Provider keys set here are only fallbacks: keys a user pastes into /settings
are stored encrypted in the vault and take precedence (see router registry).
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_DIR / ".env", BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- core ----
    app_secret: str = ""
    vault_key: str = ""
    access_code: str = ""

    # ---- networking ----
    public_url: str = "http://localhost:8000"
    cors_origins: str = "http://localhost:3000"
    # Directory of the static Next.js export to serve at "/". Empty disables it.
    frontend_dist: str = str(REPO_DIR / "frontend" / "out")

    # ---- storage ----
    database_url: str = ""
    data_dir: Path = BACKEND_DIR / "data"
    redis_url: str = ""
    connectors_dir: Path = REPO_DIR / "connectors"
    # Launch the MCP connector servers at startup (tests turn this off).
    connectors_enabled: bool = True
    # Contextual retrieval: an LLM situates each chunk in its document at index time (better recall, small cost).
    docs_contextual: bool = True

    # ---- accounts and sign-in ----
    # True: ACCESS_CODE is a setup code that only opens a guest session to register an account; people then sign in
    # with their personal key (emailed to them). False: the old single-owner mode, where ACCESS_CODE signs straight in.
    require_registration: bool = True
    # Outgoing mail for access keys. Without it, a new key is shown once on screen instead of being emailed.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""  # e.g. "EphimerAI <no-reply@example.com>"
    smtp_security: str = "starttls"  # starttls | ssl | none
    # Camera recordings (kept under the nginx upload limit).
    recording_max_mb: int = 45
    recording_quota_mb: int = 2000

    # ---- guardrails ----
    session_token_budget: int = 200_000
    session_cost_budget_usd: float = 2.0
    # How long a conversation waits for a tap before moving on...
    approval_timeout_seconds: int = 300
    # ...and how long an unanswered approval stays available in the Approvals inbox (parked) before it expires.
    approval_ttl_seconds: int = 900
    # Audit trail copies. A JSONL file under DATA_DIR/audit is always written; these add more destinations.
    audit_webhook_url: str = ""
    audit_webhook_secret: str = ""
    audit_syslog: str = ""  # "host:514" (UDP) or a socket path such as /dev/log
    mutating_actions_per_hour: int = 20
    # After the owner has registered, may anyone holding the setup code (ACCESS_CODE) still join as a member?
    # Turn off for company use so people can only join with an invite from an administrator.
    access_code_joins: bool = True

    # ---- providers (fallbacks) ----
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    nvidia_api_key: str = ""
    deepgram_api_key: str = ""
    elevenlabs_api_key: str = ""
    fal_api_key: str = ""
    kie_api_key: str = ""
    runway_api_key: str = ""
    local_llm_base_url: str = ""
    local_llm_model: str = ""
    local_vlm_model: str = ""
    local_tts_base_url: str = ""
    # Local speech-to-text (any OpenAI-compatible /v1/audio/transcriptions server, e.g. faster-whisper-server).
    local_stt_base_url: str = ""
    local_stt_model: str = ""

    # ---- universal API connector ----
    # Hosts (names, addresses or CIDR ranges, comma separated) the API connector may reach even though they are on a private
    # network. Empty means only public addresses. Only an administrator can set this.
    api_allowed_hosts: str = ""
    api_timeout_s: float = 20.0
    api_max_response_kb: int = 1024
    api_calls_per_minute: int = 60

    default_text_provider: str = "anthropic"
    default_vision_provider: str = "anthropic"
    default_stt_provider: str = "openai"
    default_tts_provider: str = "openai"
    default_image_provider: str = "openai"
    default_video_provider: str = "kie"

    # ---- OAuth apps (fallbacks) ----
    # ---- single sign-on (OpenID Connect). A provider is offered once its client id and secret are set. ----
    oidc_google_client_id: str = ""
    oidc_google_client_secret: str = ""
    oidc_microsoft_client_id: str = ""
    oidc_microsoft_client_secret: str = ""
    oidc_microsoft_tenant_id: str = ""  # your directory (tenant) id; "common" is not accepted
    # Email domains (comma separated) whose people may get an account just by signing in. Empty: sign-in only works for
    # people who already have an account.
    oidc_allowed_domains: str = ""
    # Optional: "group-id:Department,..." sets the department of a new account from the provider's `groups` claim.
    oidc_group_departments: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    x_client_id: str = ""
    x_client_secret: str = ""

    session_max_age_days: int = Field(default=30, ge=1)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'assistant.db').as_posix()}"

    @property
    def frontend_dist_path(self) -> Path | None:
        if not self.frontend_dist:
            return None
        path = Path(self.frontend_dist)
        return path if (path / "index.html").is_file() else None

    def missing_core_secrets(self) -> list[str]:
        return [
            name.upper()
            for name in ("app_secret", "vault_key", "access_code")
            if not getattr(self, name)
        ]


@lru_cache
def get_settings() -> Settings:
    return Settings()
