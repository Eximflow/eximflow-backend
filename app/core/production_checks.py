"""Production configuration policy (ADR 0260): what a staging or production process refuses.

Pure: reads `Settings` fields only and never imports an adapter. `ensure_production_config` runs at
API startup (the FastAPI lifespan) and when a Celery worker or beat starts, so a misconfigured
deploy fails before it serves a request or runs a task, listing every problem at once instead of
failing on the first use of each provider. Problems name the setting and what is wrong with it,
never a secret value.

Development and test are exempt: they run on fakes and local defaults by design.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from app.core.ai_features import AIFeature, AIMode
from app.core.config import Settings
from app.core.constants import AppEnv
from app.core.exceptions import ConfigError
from app.core.http_security import cors_origins
from app.core.logging import get_logger

# The environments customers use. Everything else (development, test) may run on fakes.
DEPLOYED_ENVS: Final = frozenset({AppEnv.STAGING, AppEnv.PRODUCTION})

AUTH_PROVIDERS: Final = ("clerk", "oidc")
# `none` sends no notification email (members get in-app notifications only); `ses` is Amazon SES.
MAILER_PROVIDERS: Final = ("none", "ses")
# Values that select an in-process fake or a single-process stand-in.
DEV_ONLY_VALUES: Final = frozenset({"fake", "memory"})
# docker-compose.yml's RustFS credentials and Postgres role passwords.
LOCAL_S3_KEY: Final = "rustfsadmin"
LOCAL_DB_PASSWORDS: Final = frozenset({"eximflow_app", "eximflow_owner"})
# A `fake` screening list code: the synthetic list (ADR 0234).
FAKE_SCREENING_LIST: Final = "fake"


@dataclass(frozen=True)
class ConfigProblem:
    """One unsafe setting: its environment variable name and what is wrong (no secret values)."""

    setting: str
    problem: str

    def __str__(self) -> str:
        return f"{self.setting}: {self.problem}"


def _dev_only(value: str) -> str:
    return f"{value!r} is development/test only"


def _blank(value: str | None) -> bool:
    return value is None or not value.strip()


def _auth(s: Settings) -> Iterable[ConfigProblem]:
    if s.auth_provider not in AUTH_PROVIDERS:
        what = (
            _dev_only(s.auth_provider)
            if s.auth_provider in DEV_ONLY_VALUES
            else f"{s.auth_provider!r} is not supported"
        )
        yield ConfigProblem("AUTH_PROVIDER", f"{what} (use clerk or oidc)")
    if _blank(s.auth_issuer):
        yield ConfigProblem("AUTH_ISSUER", "required: the identity provider's issuer URL")
    if _blank(s.auth_jwks_url):
        yield ConfigProblem("AUTH_JWKS_URL", "required: where the token signing keys are published")
    if not [p for p in s.auth_authorized_parties if p.strip()]:
        yield ConfigProblem(
            "AUTH_AUTHORIZED_PARTIES", "required: the frontend origins tokens may be issued to"
        )
    if s.auth_provider == "clerk" and s.auth_webhook_secret is None:
        yield ConfigProblem(
            "AUTH_WEBHOOK_SECRET", "required with AUTH_PROVIDER=clerk (signs user/org webhooks)"
        )


def _senders(s: Settings) -> Iterable[ConfigProblem]:
    if s.messaging_provider in DEV_ONLY_VALUES:
        yield ConfigProblem("MESSAGING_PROVIDER", _dev_only(s.messaging_provider))
    if s.mailer_provider not in MAILER_PROVIDERS:
        what = (
            _dev_only(s.mailer_provider)
            if s.mailer_provider in DEV_ONLY_VALUES
            else f"{s.mailer_provider!r} is not supported (use {' or '.join(MAILER_PROVIDERS)})"
        )
        yield ConfigProblem("MAILER_PROVIDER", what)
    if s.mailer_provider == "ses" and _blank(s.mailer_ses_region):
        yield ConfigProblem("MAILER_SES_REGION", "required with MAILER_PROVIDER=ses")


def _field_encryption(s: Settings) -> Iterable[ConfigProblem]:
    if s.field_encryption_provider in DEV_ONLY_VALUES:
        yield ConfigProblem("FIELD_ENCRYPTION_PROVIDER", _dev_only(s.field_encryption_provider))
    elif s.field_encryption_provider == "local" and (
        s.field_encryption_keys is None or not s.field_encryption_keys.get_secret_value().strip()
    ):
        yield ConfigProblem(
            "FIELD_ENCRYPTION_KEYS", "required with FIELD_ENCRYPTION_PROVIDER=local"
        )


def _adapters(s: Settings) -> Iterable[ConfigProblem]:
    """Providers whose `fake`/`memory` value is refused here (the factories refuse it too, but only
    on first use)."""
    chosen = {
        "VECTOR_PROVIDER": s.vector_provider,
        "STORAGE_PROVIDER": s.storage_provider,
        "STREAM_PROVIDER": s.stream_provider,
        "RATE_LIMITER": s.rate_limiter,
        "WEBHOOK_TRANSPORT": s.webhook_transport,
        "LLM_PROVIDER_MODE": s.llm_provider_mode,
        "EMBEDDING_PROVIDER": s.embedding_provider,
        "SPEECH_PROVIDER_MODE": s.speech_provider_mode,
        "OCR_PROVIDER": s.ocr_provider,
        # Beyond the #18 contract (ADR 0260 §2): the other fakes and single-process stand-ins.
        "AI_BUDGET_STORE": s.ai_budget_store,
        "LOCK_STORE": s.lock_store,
        "DOCUMENT_RENDERER": s.document_renderer,
        "COMPOSIO_PROVIDER": s.composio_provider,
        "TRACKING_PROVIDER": s.tracking_provider,
    }
    for setting, value in chosen.items():
        if value in DEV_ONLY_VALUES:
            yield ConfigProblem(setting, _dev_only(value))
    if s.pdf_renderer == "html":
        # The HTML-only renderer produces no PDF (ADR 0052).
        yield ConfigProblem("PDF_RENDERER", _dev_only(s.pdf_renderer))
    if FAKE_SCREENING_LIST in s.screening_list_codes:
        yield ConfigProblem("SCREENING_LISTS", f"{FAKE_SCREENING_LIST!r} is development/test only")
    # --- #169 regulatory watch: the scripted page fetcher never reaches a customer cell.
    if s.web_fetch_provider in DEV_ONLY_VALUES:
        yield ConfigProblem("WEB_FETCH_PROVIDER", _dev_only(s.web_fetch_provider))
    # --- end #169


# --- #321 shipsgo
def _tracking_keys(s: Settings) -> Iterable[ConfigProblem]:
    """`TRACKING_PROVIDER=shipsgo` needs its API token (the factory would register nothing)."""
    if s.tracking_provider == "shipsgo" and s.shipsgo_api_key is None:
        yield ConfigProblem("SHIPSGO_API_KEY", "required with TRACKING_PROVIDER=shipsgo")


# --- end #321 shipsgo
def _local_credentials(s: Settings) -> Iterable[ConfigProblem]:
    for setting, key in (("S3_ACCESS_KEY", s.s3_access_key), ("S3_SECRET_KEY", s.s3_secret_key)):
        if key is not None and key.get_secret_value() == LOCAL_S3_KEY:
            yield ConfigProblem(
                setting,
                "is the local development default (set the cell's key, or leave it empty to use "
                "the task role)",
            )
    for setting, dsn in (
        ("POSTGRES_DSN", s.postgres_dsn),
        ("POSTGRES_MIGRATE_DSN", s.postgres_migrate_dsn),
    ):
        if _db_password(dsn.get_secret_value()) in LOCAL_DB_PASSWORDS:
            yield ConfigProblem(setting, "uses the local development password")


def _db_password(dsn: str) -> str | None:
    try:
        return urlsplit(dsn).password
    except ValueError:  # not a URL: nothing to compare (the engine refuses it at connect)
        return None


def _http(s: Settings) -> Iterable[ConfigProblem]:
    # ADR 0066: every origin must be an exact `https://` origin (no wildcard, plain http, path).
    for origin in s.cors_origins:
        try:
            cors_origins([origin], strict=True)
        except ConfigError:
            yield ConfigProblem("CORS_ORIGINS", f"{origin!r} is not an exact https:// origin")
    if s.hsts is False:
        yield ConfigProblem("HSTS", "is switched off (leave it unset or set true)")


_RULES: Final[tuple[Callable[[Settings], Iterable[ConfigProblem]], ...]] = (
    _auth,
    _senders,
    _field_encryption,
    _adapters,
    _local_credentials,
    _http,
    _tracking_keys,  # #321
)


def production_problems(settings: Settings) -> list[ConfigProblem]:
    """Every unsafe setting of a staging or production process; [] for development and test."""
    if settings.app_env not in DEPLOYED_ENVS:
        return []
    return [problem for rule in _RULES for problem in rule(settings)]


def describe(problems: list[ConfigProblem]) -> str:
    lines = "\n".join(f"  - {p}" for p in problems)
    return f"Unsafe configuration: {len(problems)} problems:\n{lines}"


def _warn(settings: Settings) -> None:
    """Allowed but worth a line in the startup log: logged, never refused."""
    log = get_logger("production_config")
    if settings.virus_scanner == "none":
        # Until the E12 scanner adapter exists, uploads are stored unscanned.
        log.warning("virus_scanner_off", app_env=settings.app_env.value, setting="VIRUS_SCANNER")
    switches = settings.ai_switches
    if switches.default_mode is AIMode.ON:
        enabled = sorted(f.value for f in AIFeature if switches.allows(f))
        log.warning(
            "ai_default_mode_on",
            app_env=settings.app_env.value,
            setting="AI_DEFAULT_MODE",
            features=enabled,
        )


def ensure_production_config(settings: Settings, *, log_warnings: bool = True) -> None:
    """Refuse to start a staging or production process on an unsafe configuration (ADR 0260).

    Raises `ConfigError` listing every problem. Development and test return at once. A second
    check in the same process (the API's lifespan after `create_app`) passes
    `log_warnings=False`, so each startup warning is logged once."""
    if settings.app_env not in DEPLOYED_ENVS:
        return
    if log_warnings:
        _warn(settings)
    problems = production_problems(settings)
    if problems:
        get_logger("production_config").error(
            "unsafe_configuration", problems=[str(p) for p in problems]
        )
        raise ConfigError(
            describe(problems),
            details={"problems": [{"setting": p.setting, "problem": p.problem} for p in problems]},
        )
