"""Application settings — pydantic-settings, the single source of config truth."""

from __future__ import annotations

import re
from datetime import date  # --- #224 billing tax
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.constants import AppEnv
from app.core.integration_constants import (
    COMPOSIO_TOOLKIT_VERSION_PATTERN,
    DEFAULT_COMPOSIO_TOOLKIT_VERSIONS,
)

if TYPE_CHECKING:
    from app.core.ai_features import DeploymentSwitches

# A data-processing region: `eu`, `in`, `us`, `global`, `eu-central-1`...
REGION_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,31}$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # App
    app_env: AppEnv = AppEnv.DEVELOPMENT
    app_version: str = "0.1.0"
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])

    # Cell (ADR 0003): which regional stack this process belongs to. On every log line and trace.
    cell_id: str = "local-1"
    region: str = "local"

    # Postgres. The app role has no BYPASSRLS and owns nothing; the owner role runs migrations only
    # (ADR 0006).
    postgres_dsn: SecretStr = SecretStr(
        "postgresql+asyncpg://eximflow_app:eximflow_app@localhost:55432/eximflow"
    )
    postgres_migrate_dsn: SecretStr = SecretStr(
        "postgresql+asyncpg://eximflow_owner:eximflow_owner@localhost:55432/eximflow"
    )
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_s: float = 10.0
    db_statement_timeout_ms: int = 15_000
    # A transaction-mode pooler (PgBouncer) routes statements across server connections, which
    # breaks asyncpg's prepared-statement caches. Turn this on when one sits in front of Postgres.
    db_transaction_pooler: bool = False

    # Redis: cache, locks, rate limits, SSE fan-out. The Celery broker uses its own db.
    redis_url: SecretStr = SecretStr("redis://localhost:56379/0")
    celery_broker_url: SecretStr = SecretStr("redis://localhost:56379/1")

    # Vectors (ADR 0005): qdrant | fake
    vector_provider: str = "qdrant"
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: SecretStr | None = None

    # Object storage: s3 | fake. RustFS locally (ADR 0007), S3 in cells.
    storage_provider: str = "s3"
    s3_endpoint_url: str | None = "http://localhost:9000"
    s3_download_origin: str | None = None
    s3_region: str = "us-east-1"
    s3_bucket: str = "eximflow-local"
    # Empty in a cell: the task role's credentials are used (ADR 0069).
    s3_access_key: SecretStr | None = SecretStr("rustfsadmin")
    s3_secret_key: SecretStr | None = SecretStr("rustfsadmin")

    # Documents (ADRs 0029, 0030). Renderer: pdfium | fake. Virus scanner: none | fake.
    document_max_bytes: int = 25 * 1024 * 1024
    document_max_pages: int = 300
    document_render_dpi: int = 150
    # Longest side of a rendered page image, whatever the page size.
    document_render_max_px: int = 5000
    document_signed_url_ttl_s: int = 300
    # How long the render task waits for the upload's transaction to become visible.
    document_render_wait_s: float = 10.0
    document_renderer: str = "pdfium"
    virus_scanner: str = "none"

    # OCR for scans without a text layer (ADR 0048): tesseract | fake | none. Tesseract is a system
    # binary; when it is missing, OCR is unavailable and scans fall back to vision reading.
    ocr_provider: str = "tesseract"
    ocr_languages: str = "eng"
    ocr_timeout_s: float = 60.0
    tesseract_cmd: str | None = None
    # Document reading (ADRs 0046-0048).
    extraction_min_type_confidence: float = 0.7
    extraction_second_opinion: bool = True
    # Document drafting (ADR 0052, 0053). PDF renderer: weasyprint | html (HTML-only fake,
    # development/test). WeasyPrint needs Pango >= 1.44 installed on the host.
    pdf_renderer: str = "weasyprint"
    # Largest logo inlined into a letterhead.
    compose_logo_max_bytes: int = 512 * 1024

    # Follow-ups (ADR 0054): hours between escalation steps when no cut-off sets the pace.
    follow_up_step_interval_h: int = Field(default=24, ge=1, le=24 * 14)
    follow_up_snooze_max_days: int = Field(default=30, ge=1, le=365)

    # Auth: fake (development/test only) | clerk | oidc. Clerk is OIDC with Clerk's claim layout.
    auth_provider: str = "fake"
    auth_issuer: str | None = (
        None  # Clerk: your Frontend API URL, e.g. https://<app>.clerk.accounts.dev
    )
    auth_jwks_url: str | None = None  # Clerk: <issuer>/.well-known/jwks.json
    auth_audience: str | None = None
    # Dotted claim paths for the organization id, tried in order (Clerk v2 `o.id`, v1 `org_id`).
    auth_org_claims: list[str] = Field(default_factory=lambda: ["o.id", "org_id"])
    auth_authorized_parties: list[str] = Field(default_factory=list)
    auth_leeway_s: int = 10
    # Clerk webhooks (Svix) signing secret, for user/org provisioning.
    auth_webhook_secret: SecretStr | None = None
    # Clerk Backend API (organization invitations and memberships, ADR 0077). Without a secret key
    # invitations wait in the outbox (development/test use the fake directory).
    clerk_secret_key: SecretStr | None = None
    clerk_api_url: str = "https://api.clerk.com/v1"
    # Where the invitation link lands (the frontend's accept-invitation page, ACC-03).
    invitation_redirect_url: str | None = None
    invitation_expiry_days: int = Field(default=7, ge=1, le=30)

    # Company setup (ADR 0078/0079).
    brand_logo_max_bytes: int = 512 * 1024
    brand_letterhead_max_bytes: int = 2 * 1024 * 1024
    signature_max_bytes: int = 256 * 1024
    # A party bank account changed less than this long ago blocks payments even once verified.
    bank_change_cooling_hours: int = Field(default=72, ge=0, le=24 * 30)

    # AI feature switches (ADR 0080). AI_ENABLED turns every AI feature off for the deployment;
    # each feature has its own switch. A workspace can turn a feature off (`PUT /ai/features/{key}`)
    # but never on beyond these. With a feature off its manual path keeps working.
    ai_enabled: bool = True
    ai_smart_inbox_enabled: bool = True
    ai_document_reading_enabled: bool = True
    ai_document_check_enabled: bool = True
    # "Draft with AI" in document drafting (template variant, LC 45A wording): off by default
    # (ADR 0053), and a request must also ask for it. COMPOSE_AI_ASSIST is the older name.
    ai_document_drafting_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("ai_document_drafting_enabled", "compose_ai_assist"),
    )
    ai_follow_ups_enabled: bool = True
    ai_freight_quotes_enabled: bool = True
    ai_live_tracking_enabled: bool = True
    ai_collections_enabled: bool = True
    ai_purser_enabled: bool = True
    ai_memory_enabled: bool = True
    ai_skills_enabled: bool = True
    ai_import_mapping_enabled: bool = True
    ai_documentation_desk_enabled: bool = True
    ai_logistics_desk_enabled: bool = True
    ai_collections_desk_enabled: bool = True
    ai_sales_desk_enabled: bool = True
    ai_form_drafts_enabled: bool = True
    ai_report_questions_enabled: bool = True
    ai_voice_notes_enabled: bool = True
    ai_translation_enabled: bool = True
    # --- #138 Connected AI systems (MCP, A2A, carrier booking APIs, ADR 0268): off by default
    # until the red-team gate passes (#158); eval gates are report-only, so this is the switch.
    ai_external_agents_enabled: bool = False
    # --- #663 onboarding import (ADR 0724): off until the accuracy gate passes (#691).
    ai_onboarding_import_enabled: bool = False
    # Each batch copies this AI budget at creation; reading stops before a call could pass it.
    onboarding_batch_budget_usd: Decimal = Field(default=Decimal("5.00"), ge=0)
    onboarding_max_files_per_batch: int = Field(default=200, ge=1)
    onboarding_max_files_per_request: int = Field(default=20, ge=1)
    # --- end #663
    # --- #97 HS code suggestions in "Draft with AI" (product kind): off until #696's eval gate
    # passes; off, the draft never calls `hs_suggest` and `hs_code` is a plain gap.
    ai_hs_suggest_enabled: bool = False
    # --- end #97
    # HS classification on a product (ADR 0084 amendment 2): suggestions picked from dated tariff
    # lines, and a person's decisions. Separate from the draft's switch above; off until its
    # accuracy is measured on specialist-labelled products.
    ai_hs_classification_enabled: bool = False
    # --- #179 compliance assistance (ADR 0080 amendment): suggestions only, a person decides.
    ai_compliance_assist_enabled: bool = True
    # The most any AI feature may do here (ADR 0210 §6, ADR 0212): `on`, `shadow` (jobs run and
    # are measured, nobody sees their output; the design-partner phase runs cells in `shadow`) or
    # `off`. The effective mode is the stricter of this and the workspace's own mode.
    ai_default_mode: Literal["off", "shadow", "on"] = "on"
    # Shadow runs and their comparisons are kept this long (they hold AI outputs, ADR 0212).
    shadow_retention_days: int = Field(default=180, ge=30, le=730)

    # LLM providers (ADR 0004, 0013). A provider without a key is simply unavailable: the router
    # skips its models and degrades. `fake` (development/test only) scripts every provider.
    llm_provider_mode: str = "live"
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    google_api_key: SecretStr | None = None
    jev_api_key: SecretStr | None = None
    jev_base_url: str = "https://api.typesafe.ai/v1"
    llm_max_sdk_retries: int = 1
    # Speech to text (ADR 0013 amendment): live | fake (development/test). No vendor is wired
    # until the owner chooses one (ADR 0210 §14 decision 3), so `live` has no provider yet.
    speech_provider_mode: str = "live"
    # Data residency (ADR 0069): where this cell lets AI providers process data, JSON list such as
    # ["eu"] or ["in", "global"]. A model is a candidate only when one of its `allowed_regions`
    # (tasks.yaml) is listed here; "global" admits providers that route anywhere. Empty = no
    # restriction (local development; every production cell sets it in Terraform).
    ai_allowed_regions: list[str] = Field(default_factory=list)

    # AI budgets and rate limits, per tenant (ADR 0013). Budget store: redis | memory.
    ai_budget_store: str = "redis"
    # Single-flight locks for desk turns (ADR 0211): redis | memory (development/test only).
    lock_store: str = "redis"
    ai_daily_budget_usd: Decimal = Decimal("25")
    ai_requests_per_minute: int = 120
    ai_circuit_failure_threshold: int = 3
    ai_circuit_open_s: float = 30.0

    # Purser (ADR 0058): steps per answer and AI spend per answer, on top of the daily budget.
    purser_max_steps: int = 6
    purser_max_turn_cost_usd: Decimal = Decimal("2.00")

    # Embeddings (ADR 0014): google | fake
    embedding_provider: str = "google"
    embedding_model: str = "gemini-embedding-2"
    embedding_dimensions: int = 768

    # LLM tracing: none | langfuse. Langfuse reads keys/host from these settings, never from code.
    llm_tracing: str = "none"
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str | None = None
    # Prompt/response bodies may hold customer data; they reach the tracer only when enabled.
    langfuse_capture_content: bool = False

    # Composio (ADR 0004, 0035): email and WhatsApp connections. composio | fake.
    composio_provider: str = "composio"
    composio_api_key: SecretStr | None = None
    # Signing secret of the project's webhook subscription (`set_webhook_subscription`).
    composio_webhook_secret: SecretStr | None = None
    # Auth config id (ac_...) per provider, created in the Composio dashboard.
    composio_auth_configs: dict[str, str] = Field(default_factory=dict)
    # Where Composio sends the person after they connect (the web app's Integrations screen).
    composio_callback_url: str | None = None
    # Pinned toolkit versions (ADR 0108), JSON `{"gmail": "20261120_00", ...}`. Toolkits left out
    # keep the default pin; "latest" is refused (the SDK won't execute it without a dangerous flag).
    composio_toolkit_versions: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_COMPOSIO_TOOLKIT_VERSIONS)
    )
    # Max age of a signed webhook (Composio and Clerk/Svix), seconds.
    webhook_tolerance_s: int = 300

    # Live tracking (ADR 0055). Default provider for new subscriptions: terminal49 | dcsa | fake.
    tracking_provider: str = "terminal49"
    terminal49_api_key: SecretStr | None = None
    # The `secret` returned when the Terminal49 webhook was created.
    terminal49_webhook_secret: SecretStr | None = None
    terminal49_base_url: str = "https://api.terminal49.com/v2"
    # A carrier's DCSA Track & Trace endpoint (polling; webhooks once verified).
    dcsa_tnt_base_url: str | None = None
    dcsa_tnt_api_key: SecretStr | None = None
    dcsa_tnt_webhook_secret: SecretStr | None = None
    # --- #321 shipsgo
    # ShipsGo container tracking (ADR 0415): `X-Shipsgo-User-Token` API token, and the Secret Key
    # of the dashboard webhook (HMAC-SHA256 of the body). Without the secret webhooks are refused
    # and polling carries the subscription.
    shipsgo_api_key: SecretStr | None = None
    shipsgo_webhook_secret: SecretStr | None = None
    shipsgo_base_url: str = "https://api.shipsgo.com/v2"
    # --- end #321 shipsgo
    # Polling is the fallback: a subscription is polled when it has had no webhook for this long.
    tracking_poll_interval_s: int = 6 * 3600
    tracking_poll_scan_s: float = 300.0
    tracking_poll_batch: int = 25
    # A claimed poll is re-claimable after this lease if its worker died mid-fetch.
    tracking_poll_lease_s: int = 900
    tracking_max_tenants_per_scan: int = 500
    # Detection thresholds (ADR 0056).
    tracking_eta_slip_hours: int = 24
    tracking_transshipment_dwell_hours: int = 120

    # Excel/CSV imports (BUILD_PROMPT §13).
    import_max_bytes: int = 5 * 1024 * 1024
    import_max_rows: int = 5_000
    import_max_columns: int = 60
    # Bank statement uploads (CSV / MT940), ADR 0043.
    statement_max_bytes: int = 5 * 1024 * 1024

    # Tracing: OTLP/HTTP export only when an endpoint is set.
    otel_service_name: str = "eximflow"
    otel_exporter_otlp_endpoint: str | None = None

    # Approvals and autonomy (ADR 0026). Suggest raising a level after this many approvals in a
    # row without edits; never raised automatically.
    approvals_raise_after: int = 20
    # Domains our own links point at (document shares, deep links); allowed by the content scanner.
    app_link_domains: list[str] = Field(default_factory=lambda: ["eximflow.online"])

    # Outbox dispatch (ADR 0027). Automatic actions wait `undo_window_s` before they can be sent.
    outbox_undo_window_s: int = 30
    outbox_batch_size: int = 50
    outbox_max_tenants_per_scan: int = 500
    # A claimed item is re-claimable after this lease if its worker died mid-send.
    outbox_lease_s: int = 300
    outbox_max_attempts: int = 8
    outbox_backoff_base_s: float = 30.0
    outbox_backoff_cap_s: float = 3600.0
    # Quiet hours in the recipient's local time (hours, 0-23); automatic messages wait them out.
    outbox_quiet_hours_start: int = Field(default=20, ge=0, le=23)
    outbox_quiet_hours_end: int = Field(default=8, ge=0, le=23)
    # Per-recipient send limit across all channels.
    outbox_recipient_rate_limit: int = 10
    outbox_recipient_rate_window_s: int = 3600
    # Messaging sender: composio (connected Gmail/Outlook/WhatsApp, durable sent keys, ADR 0040)
    # or fake (development/test only).
    messaging_provider: str = "fake"
    # Rate limiter: redis | memory (memory: development/test only).
    rate_limiter: str = "redis"

    # Record framework (ADRs 0074-0076). Notification emails to members go through the outbox to
    # the system mailer: fake (development/test only), ses or none (no notification email).
    mailer_provider: str = "fake"
    mailer_from_address: str = "notifications@eximflow.online"
    # Amazon SES v2 (MAILER_PROVIDER=ses): region is required then; configuration set is optional.
    mailer_ses_region: str | None = None
    mailer_ses_configuration_set: str | None = None
    # --- #55 support requests
    # Where "Contact support" mail goes (outbox kind `support.email`), and how many requests one
    # member may send per hour.
    support_inbox_address: str = "hello@eximflow.online"
    support_requests_per_hour: int = Field(default=10, ge=1)
    # --- end #55
    # --- #712 operator emails
    # Instant "new sign-up" notice and the Monday digest to active platform operators.
    ops_digest_enabled: bool = True
    ops_signup_notice_enabled: bool = True
    # --- end #712
    export_max_rows: int = Field(default=100_000, ge=1)
    export_ttl_days: int = Field(default=7, ge=1)
    export_signed_url_ttl_s: int = Field(default=900, ge=60)

    # Live event stream (ADR 0028): redis | memory (memory: development/test, one process only).
    stream_provider: str = "redis"
    sse_heartbeat_s: float = 15.0
    # Connections end after this long; clients reconnect with Last-Event-ID (load balancer safe).
    sse_max_connection_s: float = 300.0
    sse_replay_limit: int = 500
    # Events committed slightly out of id order are replayed too; clients dedupe by event id.
    sse_replay_skew_s: float = 5.0

    # Tally sync (ADR 0115-0116): how long a bridge holds leased items, how many per lease, how
    # often an idle bridge polls, and requests per key per minute on the bridge routes.
    tally_lease_s: int = Field(default=600, ge=60, le=3600)
    tally_lease_max_items: int = Field(default=25, ge=1, le=100)
    tally_poll_s: int = Field(default=30, ge=5, le=600)
    tally_bridge_requests_per_minute: int = Field(default=120, ge=10)
    # A bridge not seen for this long shows as offline.
    tally_offline_after_s: int = Field(default=300, ge=60)
    # A result body may list a company's master names (up to 20,000 per kind).
    tally_result_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1024 * 1024)

    # Readiness: how long each dependency check may take.
    readiness_timeout_s: float = 2.0

    # HTTP hardening (ADR 0066). Body limits: JSON requests, webhooks; upload routes get their file
    # limit plus `multipart_overhead_bytes`.
    request_max_bytes: int = 1024 * 1024
    webhook_max_bytes: int = 5 * 1024 * 1024
    multipart_overhead_bytes: int = 1024 * 1024
    # Per-client-IP and per-user request limits on auth-sensitive and webhook endpoints.
    http_rate_limits: bool = True
    auth_failures_per_minute: int = 30
    webhook_requests_per_minute: int = 600
    sensitive_actions_per_hour: int = 30
    # Strict-Transport-Security on every response (production; TLS ends at the load balancer).
    hsts: bool | None = None

    # Workspace API keys (ADR 0146): requests per key per minute unless the key sets its own,
    # and how long the audit of key use is kept.
    api_key_requests_per_minute: int = 300
    api_key_log_retention_days: int = 90
    # Outbound webhooks (ADR 0147): delivery timeout; a subscription is turned off after this
    # many failed attempts in a row once it has been failing for at least the given time.
    webhook_delivery_timeout_s: float = 10.0
    webhook_disable_after_failures: int = 20
    webhook_disable_min_failing_s: int = 24 * 3600
    webhook_delivery_retention_days: int = 30
    # #1076: a revoked WhatsApp link keeps its number this long, then the hourly purge blanks it.
    user_channel_revoked_retention_days: int = 30
    # Development/test only: allow webhook targets on private networks and plain http.
    webhook_allow_private_targets: bool = False
    # `http` (httpx) or `fake` (development/test only).
    webhook_transport: str = "http"

    # Field-level encryption of bank details at rest (ADR 0067). `local` keeps the key-encryption
    # keys in FIELD_ENCRYPTION_KEYS (`kid:base64 32 bytes`, comma separated, first one encrypts);
    # `fake` is a fixed development/test key. A KMS adapter replaces `local` in cells (ADR 0069).
    field_encryption_provider: str = "fake"
    field_encryption_keys: SecretStr | None = None
    # `aws_kms` (ADR 0430): the KMS key (key ARN, alias name or alias ARN) data keys are wrapped
    # with, and its region (blank: boto3's default). Credentials come from the default chain. With
    # FIELD_ENCRYPTION_KEYS also set, values wrapped by that keyring still decrypt (migration).
    field_encryption_kms_key_id: str | None = None
    field_encryption_kms_region: str | None = None

    # Tenant data rights (ADR 0068): export archives and scheduled deletion.
    data_export_url_ttl_s: int = 900
    data_export_retention_days: int = 7
    workspace_delete_grace_days: int = Field(default=14, ge=0, le=90)

    # Sanctions and denied-party screening (ADRs 0234, 0235). The lists the refresh job fetches,
    # comma separated: us_csl, uk_sl, un_sc, eu_fsf, ca_sema, au_dfat, ch_seco (fake: development
    # and test). UN and SECO stay off until their publishers confirm commercial reuse; the EU list
    # needs SCREENING_EU_FSF_TOKEN (the token on its data.europa.eu dataset page, or a user's own).
    screening_lists: str = "us_csl,uk_sl,eu_fsf,ca_sema,au_dfat"
    screening_eu_fsf_token: SecretStr | None = None
    screening_fetch_timeout_s: float = Field(default=180.0, gt=0)
    screening_fetch_max_bytes: int = Field(default=256 * 1024 * 1024, ge=1024)
    # Parties re-screened per timer run after a list update; the rest follow in the next run.
    screening_rescreen_batch: int = Field(default=200, ge=1, le=5000)
    # Listed names considered per screened name (after the index preselects them).
    screening_candidate_limit: int = Field(default=300, ge=10, le=5000)

    @model_validator(mode="before")
    @classmethod
    def _blank_secrets_are_unset(cls, data: object) -> object:
        """`KEY=` (how `.env.example` ships every optional secret) means "not configured", not an
        empty secret: factories then pick the local fake or the default credential chain."""
        if isinstance(data, dict):
            for name, field in cls.model_fields.items():
                value = data.get(name)
                blank = isinstance(value, str) and not value.strip()
                if blank and field.annotation == SecretStr | None:
                    data[name] = None
        return data

    @field_validator("ai_allowed_regions", mode="after")
    @classmethod
    def _regions(cls, value: list[str]) -> list[str]:
        for region in value:
            if not REGION_PATTERN.match(region):
                raise ValueError(f"AI_ALLOWED_REGIONS: {region!r} is not a region like 'eu'")
        return list(dict.fromkeys(value))

    @field_validator("composio_toolkit_versions", mode="after")
    @classmethod
    def _pinned_toolkit_versions(cls, value: dict[str, str]) -> dict[str, str]:
        pins = dict(DEFAULT_COMPOSIO_TOOLKIT_VERSIONS)
        for toolkit, version in value.items():
            if not COMPOSIO_TOOLKIT_VERSION_PATTERN.match(version):
                raise ValueError(
                    f"Composio toolkit {toolkit!r}: pin a dated version like 20261120_00, "
                    f"not {version!r}"
                )
            pins[toolkit.lower()] = version
        return pins

    @property
    def is_prod(self) -> bool:
        return self.app_env is AppEnv.PRODUCTION

    @property
    def hsts_enabled(self) -> bool:
        return self.is_prod if self.hsts is None else self.hsts

    @property
    def ai_switches(self) -> DeploymentSwitches:
        """The deployment side of every AI feature switch (ADR 0080)."""
        from app.core.ai_features import AIFeature, AIMode, DeploymentSwitches

        return DeploymentSwitches(
            ai_enabled=self.ai_enabled,
            features={f: bool(getattr(self, f"ai_{f.value}_enabled")) for f in AIFeature},
            default_mode=AIMode(self.ai_default_mode),
        )

    @property
    def screening_list_codes(self) -> list[str]:
        return [c.strip().lower() for c in self.screening_lists.split(",") if c.strip()]

    @property
    def allows_fakes(self) -> bool:
        return self.app_env in (AppEnv.DEVELOPMENT, AppEnv.TEST)

    # --- #18 production config
    @model_validator(mode="before")
    @classmethod
    def _ai_default_mode_is_shadow_when_deployed(cls, data: object) -> object:
        """Outside development and test an unset `AI_DEFAULT_MODE` means `shadow` (ADR 0260): an
        AI job reaches customers only once its shadow accuracy passes its gate. A value given in
        the environment, `.env` or as an argument is kept; `on` is logged at startup
        (`app.core.production_checks`). Development and test keep `on`."""
        if isinstance(data, dict) and "ai_default_mode" not in data:
            app_env = data.get("app_env")
            if app_env is not None and str(app_env) in (AppEnv.STAGING, AppEnv.PRODUCTION):
                return {**data, "ai_default_mode": "shadow"}
        return data

    # --- end #18

    # --- #323 accounting sync (ADR 0395): the vendors' own APIs, or the in-memory fake
    # (development and test only; the factory refuses it elsewhere).
    accounting_provider_mode: Literal["live", "fake"] = "live"
    # --- end #323

    # --- #335 Zoho Books OAuth client (ADR 0395); the provider is unavailable while unset.
    zoho_client_id: str | None = None
    zoho_client_secret: SecretStr | None = None
    # --- end #335

    # --- #337 QuickBooks Online OAuth client (developer.intuit.com; unavailable while unset). The
    # environment is the default for a connection whose token blob does not name one.
    quickbooks_client_id: str | None = None
    quickbooks_client_secret: SecretStr | None = None
    quickbooks_environment: Literal["sandbox", "production"] = "production"
    # --- end #337

    # --- #336 Xero OAuth client (developer.xero.com; provider unavailable while unset)
    xero_client_id: str | None = None
    xero_client_secret: SecretStr | None = None
    # --- end #336

    # --- #214 share links
    # Where the web app is served: share links are `{web_app_url}/s/{token}` (ADR 0391).
    web_app_url: str = "http://localhost:3000"
    # --- end #214

    # --- #89 ClamAV scanner (ADR 0431): with VIRUS_SCANNER=clamav every upload is streamed to the
    # ClamAV daemon (clamd) over TCP before it is stored; no answer means the upload is refused.
    clamav_host: str = "localhost"
    clamav_port: int = Field(default=3310, ge=1, le=65535)
    clamav_timeout_s: float = Field(default=30.0, gt=0)
    # Largest file sent to clamd. At least every upload limit above (the factory refuses to build
    # otherwise) and at most clamd's own StreamMaxLength.
    clamav_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1)
    # --- end #89

    # --- #98 web push (ADR 0432): VAPID keys. Without both keys the channel is off, no error.
    web_push_vapid_public_key: str | None = None
    web_push_vapid_private_key: SecretStr | None = None
    # A `mailto:` address (or https URL) the push services can reach us on (RFC 8292 `sub`).
    web_push_subject: str | None = None
    web_push_timeout_s: float = Field(default=10.0, gt=0)

    @property
    def web_push_enabled(self) -> bool:
        """Push is on only with both VAPID keys and a subject."""
        return bool(
            self.web_push_vapid_public_key
            and self.web_push_subject
            and self.web_push_vapid_private_key is not None
            and self.web_push_vapid_private_key.get_secret_value()
        )

    # --- end #98
    # --- #320 tracking: DCSA Track & Trace endpoints per carrier (JSON in DCSA_TNT_CARRIERS, keyed
    # by the carrier's SCAC). The single DCSA_TNT_BASE_URL above stays the fallback.
    dcsa_tnt_carriers: dict[str, DcsaCarrierSettings] = Field(default_factory=dict)
    # --- end #320

    # --- #331 signing (ADR 0362): PDFs are signed in process with the signatory's uploaded
    # certificate (`local`, pyHanko) or marked by the fake (development/test only).
    signing_provider: Literal["local", "fake"] = "local"
    # Largest PKCS#12 archive accepted at upload (a key, a certificate and its chain).
    signing_certificate_max_bytes: int = Field(default=256 * 1024, ge=1024)
    # --- end #331

    # --- #168 platform operators (ADR 0269): the Clerk organisation id of the EximFlow staff
    # organisation; unset or blank closes `/ops/v1` (every caller gets 403 `operator_only`).
    ops_staff_org_id: str | None = None
    # A second factor verified at most this many minutes ago counts as a recent step-up (Clerk's
    # `strict_mfa` reverification preset). TODO(verify): the preset's window is 10 minutes.
    ops_step_up_max_age_minutes: int = Field(default=10, ge=1, le=60)
    # --- end #168

    # --- #124 owner channel on WhatsApp (ADR 0210 §7): `none` (off) | `fake` (development/test
    # only). The vendor adapter waits for the owner's decision (ADR 0210 §14 item 2).
    owner_whatsapp_provider: str = "none"
    # The provider's webhook signing secret (Meta: the app secret).
    owner_whatsapp_webhook_secret: SecretStr | None = None
    # HMAC key for stored link codes; required outside development and test.
    owner_whatsapp_code_key: SecretStr | None = None
    # Language of the owner templates. TODO(verify): per-member language once templates exist.
    owner_whatsapp_template_language: str = "en"
    # --- end #124
    # --- #187 billing lifecycle (ADR 0435): the plan a new workspace starts on (`early_access`:
    # the free plan, no trial; a paid plan code starts that plan's trial), and the days a
    # past-due subscription keeps running before it is cancelled.
    billing_default_plan: str = "early_access"
    billing_past_due_grace_days: int = Field(default=14, ge=0)
    # --- end #187
    # --- #169 regulatory watch (ADR 0269): the AI side runs in the platform workspace; with it off,
    # fetching and change detection still run and raise "source changed" items for a person. Off
    # until its eval gate (`regulatory_extraction`) passes.
    ai_regulatory_watch_enabled: bool = False
    # How regulator pages are fetched: `http` (the guarded client) | `fake` (development/test).
    web_fetch_provider: str = "http"
    web_fetch_user_agent: str = "EximFlowRegWatch/1.0 (+https://eximflow.online/regwatch)"
    # Minutes between polls of a submitted regulatory-watch batch.
    regwatch_collect_delay_minutes: int = Field(default=15, ge=1, le=1440)
    # --- end #169
    # --- #125 phone approvals (ADR 0210 §7): HMAC key for stored one-time approval button tokens
    # (required outside development and test), and how recent a re-verified second factor must
    # be to decide through a step-up link (Clerk reverification, 5 minutes in ADR 0210 §7).
    approval_token_key: SecretStr | None = None
    phone_step_up_max_age_minutes: int = Field(default=5, ge=1, le=60)
    # --- end #125
    # --- #224 billing tax (ADR 0437): EximFlow's selling entity, printed on its own tax invoices.
    # The legal name defaults to a neutral placeholder; production refuses to issue a tax invoice
    # while it is the placeholder or the GSTIN or LUT reference is empty
    # (`app.services.billing.tax.assert_seller_complete`).
    billing_seller_country: str = "IN"
    billing_seller_legal_name: str = "[Company legal name] Private Limited"
    billing_seller_gstin: str = ""
    billing_seller_lut_reference: str = ""
    # The first day the LUT applies; it covers only the financial year it was furnished for, and
    # without a current one an export is invoiced with IGST (`app/packs/in_/own_services.py`).
    billing_seller_lut_valid_from: date | None = None
    billing_seller_address: str = ""  # multi-line
    # --- end #224


class DcsaCarrierSettings(BaseModel):
    """One carrier's DCSA Track & Trace endpoint and how it authenticates us (#320).

    The standard defines no authentication (its OpenAPI has no security scheme), so each carrier
    states its own: an API key in a named header, or OAuth2 client credentials. Credentials come
    from the environment or secrets store, never the database.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Includes the major version path, e.g. https://carrier.example/dcsa/tnt/v2 (the spec's paths
    # are /v2/events and /v2/event-subscriptions).
    base_url: str
    auth: Literal["none", "api_key", "oauth2_client_credentials"] = "api_key"
    api_key_header: str = "API-Key"
    api_key: SecretStr | None = None
    token_url: str | None = None
    client_id: str | None = None
    client_secret: SecretStr | None = None
    scope: str | None = None
    # "basic": client id and secret in an Authorization header (RFC 6749 2.3.1); "body": in the form.
    token_client_auth: Literal["basic", "body"] = "basic"  # noqa: S105 - a mode name
    # Push: our public webhook URL and the secret shared with the carrier. Without a callback URL
    # the carrier is polled only.
    callback_url: str | None = None
    webhook_secret: SecretStr | None = None

    @model_validator(mode="after")
    def _credentials_match_auth(self) -> DcsaCarrierSettings:
        if self.auth == "api_key" and self.api_key is None:
            raise ValueError("auth=api_key needs api_key")
        if self.auth == "oauth2_client_credentials" and not (
            self.token_url and self.client_id and self.client_secret
        ):
            raise ValueError("oauth2_client_credentials needs token_url, client_id, client_secret")
        return self


Settings.model_rebuild()


@lru_cache
def get_settings() -> Settings:
    return Settings()
