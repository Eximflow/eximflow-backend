"""FastAPI application factory. `uvicorn app.main:app`."""

from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import iter_route_contexts

from app.api.openapi import install_openapi, operation_id
from app.api.v1.router import api_router
from app.clients.kms.factory import get_key_encryption_keys
from app.clients.storage.factory import get_storage
from app.clients.vectors.factory import close_vector_store, get_vector_store
from app.core.config import Settings, get_settings
from app.core.exceptions import install_error_handlers
from app.core.http_security import (
    CORS_EXPOSE,
    CORS_HEADERS,
    CORS_METHODS,
    BodyLimit,
    BodySizeLimitMiddleware,
    SecurityHeadersMiddleware,
    StrictContentTypeMiddleware,
    cors_origins,
)
from app.core.logging import configure_logging, get_logger
from app.core.metrics import configure_metrics
from app.core.middleware import RequestContextMiddleware
from app.core.redis import close_redis
from app.core.tracing import configure_tracing
from app.db.session import engine
from app.db.vectors import ensure_vector_collections
from app.services.customs_links import install as install_customs_links
from app.services.desk_events import install as install_desk_events
from app.services.gov_files.service import MAX_BYTES as GOV_FILE_MAX_BYTES  # --- #339
from app.services.lc_read_service import MAX_BYTES as LC_READ_MAX_BYTES
from app.services.notification_rules import install as install_notifications
from app.services.screening.hooks import install as install_screening
from app.services.tally.hooks import install as install_tally_sync

# --- #864, #882: the larger of a tax return's limits (a JSON 5 MB, a workbook 25 MB)
from app.services.tax_returns.service import WORKBOOK_MAX_BYTES as TAX_RETURN_MAX_BYTES
from app.services.voice_service import MAX_BYTES as VOICE_NOTE_MAX_BYTES  # --- #127
from app.services.webhooks.fanout import install as install_webhooks

log = get_logger("startup")


@contextlib.asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    # --- #18 production config: refuse to serve on an unsafe configuration (ADR 0260). The
    # check already ran in `create_app`; its warnings were logged there.
    from app.core.production_checks import ensure_production_config

    ensure_production_config(get_settings(), log_warnings=False)
    # --- end #18
    settings = get_settings()
    if settings.allows_fakes:
        # Locally the bucket may not exist yet; cells provision it with infra. /readyz reports it.
        with contextlib.suppress(Exception):
            await get_storage().ensure_bucket()
    # Vector collections are schema, not data: create any that are missing (idempotent). A
    # failure here is reported by /readyz rather than refusing to boot.
    try:
        await ensure_vector_collections(
            get_vector_store(), dense_size=settings.embedding_dimensions
        )
    except Exception:  # noqa: BLE001
        log.warning("vector_collections_not_ensured")
    # --- #168 platform operators: warn when a workspace carries the staff organisation's id
    # (its tokens are refused on /api/v1 anyway). A database that isn't up yet is /readyz's job.
    from app.db.session import SessionFactory
    from app.services.platform_ops_service import staff_org_workspace

    try:
        await staff_org_workspace(SessionFactory, settings)
    except Exception:  # noqa: BLE001
        log.warning("staff_org_workspace_not_checked")
    # --- end #168
    # FastAPI resolves nested router dependencies lazily. Build each worker's route
    # cache before accepting traffic so the first stream connection does not pay that cost.
    route_count = sum(1 for _ in iter_route_contexts(application.routes))
    log.info(
        "startup", routes=route_count, cell_id=settings.cell_id, app_env=settings.app_env.value
    )
    try:
        yield
    finally:
        await close_vector_store()
        await close_redis()
        await engine.dispose()


def body_limits(settings: Settings) -> list[BodyLimit]:
    """Upload routes allow their file limit plus multipart overhead; webhooks a larger JSON body.
    Endpoints still cap the file itself (`app.api.uploads.read_capped`)."""
    p, extra = re.escape(settings.api_v1_prefix), settings.multipart_overhead_bytes
    return [
        BodyLimit.of(rf"{p}/documents", settings.document_max_bytes + extra),
        BodyLimit.of(rf"{p}/files", settings.document_max_bytes + extra),
        BodyLimit.of(
            rf"{p}/orders/sales-orders/[^/]+/buyer-po", settings.document_max_bytes + extra
        ),
        BodyLimit.of(rf"{p}/imports", settings.import_max_bytes + extra),
        BodyLimit.of(rf"{p}/payments/statements", settings.statement_max_bytes + extra),
        BodyLimit.of(rf"{p}/ebrcs/import", settings.statement_max_bytes + extra),
        # --- #266 a CSV file to try a statement column rule on
        BodyLimit.of(
            rf"{p}/bank-accounts/[^/]+/statement-rule/preview", settings.statement_max_bytes + extra
        ),
        # The customs broker's checklist (ADR 0098), a document like any other.
        BodyLimit.of(
            rf"{p}/shipments/[^/]+/customs-job/checklists", settings.document_max_bytes + extra
        ),
        BodyLimit.of(rf"{p}/webhooks/.+", settings.webhook_max_bytes),
        # A Tally bridge result may carry every ledger and stock item name of a company.
        BodyLimit.of(rf"{p}/bridge/tally/jobs/[^/]+/result", settings.tally_result_max_bytes),
        # --- #56 an LC read from a PDF or scan: 10 MB file
        BodyLimit.of(rf"{p}/ai/read-swift", LC_READ_MAX_BYTES + extra),
        # --- #339 a government portal's response file (ADR 0396): 5 MB
        BodyLimit.of(rf"{p}/gov-files/import", GOV_FILE_MAX_BYTES + extra),
        # --- #322 a file attached to a claim as evidence
        BodyLimit.of(rf"{p}/claims/[^/]+/evidence", settings.document_max_bytes + extra),
        # --- #682 old files of an onboarding import: up to N documents per upload
        BodyLimit.of(
            rf"{p}/onboarding-imports/[^/]+/files",
            settings.onboarding_max_files_per_request * (settings.document_max_bytes + extra),
        ),
        # --- #864 a tax return read back for the refund pre-check: 5 MB JSON, 25 MB workbook (#882);
        # this route only, every other keeps its limit
        BodyLimit.of(rf"{p}/tax-returns/uploads", TAX_RETURN_MAX_BYTES + extra),
        # --- #127 a voice note: 25 MB of audio
        BodyLimit.of(rf"{p}/voice-notes", VOICE_NOTE_MAX_BYTES + extra),
    ]


def upload_paths(settings: Settings) -> list[re.Pattern[str]]:
    p = re.escape(settings.api_v1_prefix)
    paths = (
        "documents",
        "files",
        "orders/sales-orders/[^/]+/buyer-po",
        "imports",
        "payments/statements",
        # --- #266 a CSV file to try a statement column rule on
        "bank-accounts/[^/]+/statement-rule/preview",
        # Realisation certificates (e-BRC) data from the issuer (ADR 0104).
        "ebrcs/import",
        # Brand images and signatures (ADR 0078).
        "workspace/logo",
        "workspace/letterhead",
        "me/signature",
        "shipments/[^/]+/customs-job/checklists",
        # --- #331 signing certificates (PKCS#12 upload, ADR 0362)
        "company/signatories/[^/]+/signing-certificate",
        # --- #56 an LC read from a PDF or scan
        "ai/read-swift",
        # --- #339 a government portal's response file (ADR 0396)
        "gov-files/import",
        # --- #322 a file attached to a claim as evidence
        "claims/[^/]+/evidence",
        # --- #682 old files of an onboarding import
        "onboarding-imports/[^/]+/files",
        # --- #864 a tax return read back for the refund pre-check
        "tax-returns/uploads",
        # --- #127 a voice note's audio
        "voice-notes",
    )
    return [re.compile(rf"{p}/{path}") for path in paths]


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging()
    configure_tracing("api")
    configure_metrics("api")
    # --- #18 production config: list every unsafe setting at once (ADR 0260), before the
    # single-setting checks below (field encryption keys, strict CORS) can fail first.
    from app.core.production_checks import ensure_production_config

    ensure_production_config(settings)
    # --- end #18
    # Fail at boot, not at the first bank detail, when field encryption isn't configured (ADR 0067).
    get_key_encryption_keys()
    # Notifications are produced from domain events in their transaction (ADR 0076).
    install_notifications()
    # Parties are screened when created, renamed or restored (ADR 0235).
    install_screening()
    # Money records follow customs declarations in the same transaction (ADR 0104 amendment 2).
    install_customs_links()
    # Desk cases open and wake on the events their desks name (ADR 0211).
    install_desk_events()
    # Tally sync work is queued from money and party events through a timer (ADR 0116).
    install_tally_sync()
    # Outbound webhook deliveries are written with the change that causes them (ADR 0147).
    install_webhooks()
    # --- #323 accounting sync: items for the connected books, in the event's transaction
    # (ADR 0395).
    from app.services.accounting.hooks import install as install_accounting_sync

    install_accounting_sync()
    # --- end #323
    # --- #69 proof-of-export evidence tasks from issued invoices, exits and documents.
    from app.services.invoice_tax.evidence import install as install_evidence_tasks

    install_evidence_tasks()
    # --- end #69
    # --- #116 export licences are drawn down when customs clears an export declaration.
    from app.services.export_controls.drawdowns import install as install_licence_drawdowns

    install_licence_drawdowns()
    # --- end #116
    # --- #332 drives: new final versions of synced shipments are proposed for upload (ADR 0418).
    from app.services.drive_sync_hooks import install as install_drive_sync

    install_drive_sync()
    # --- end #332
    # --- #350 import lc presentations: paid / reverted by the payment's own events (ADR 0397).
    from app.services.lc_presentation_hooks import install as install_lc_presentations

    install_lc_presentations()
    # --- end #350
    # --- #649 out-of-date documents: issued documents are rechecked after source data changes.
    from app.services.compose_staleness_hooks import install as install_compose_staleness

    install_compose_staleness()
    # --- end #649
    # --- #674 component demand: BOM demand at confirmation, review flags (ADR 0731).
    from app.services.component_demand.hooks import install as install_component_demand

    install_component_demand()
    # --- end #674
    # --- #260 commissions payable: accrued, taken back and settled by invoice and payment events.
    from app.services.commission_hooks import install as install_commission_hooks

    install_commission_hooks()
    # --- end #260

    app = FastAPI(
        title="EximFlow API",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url=None if settings.is_prod else "/docs",
        redoc_url=None,
        generate_unique_id_function=operation_id,
    )
    install_error_handlers(app)
    # Added innermost first: request id -> security headers -> CORS -> body size -> content type.
    app.add_middleware(
        StrictContentTypeMiddleware,
        multipart_paths=upload_paths(settings),
        exempt_paths=[
            re.compile(rf"{re.escape(settings.api_v1_prefix)}/webhooks/.+"),
            # --- #316 leads: website forms post form-encoded; the route parses JSON or forms.
            re.compile(rf"{re.escape(settings.api_v1_prefix)}/lead-intake/[^/]+"),
        ],
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        default_max_bytes=settings.request_max_bytes,
        rules=body_limits(settings),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins(settings.cors_origins, strict=not settings.allows_fakes),
        allow_credentials=True,
        allow_methods=list(CORS_METHODS),
        allow_headers=list(CORS_HEADERS),
        expose_headers=list(CORS_EXPOSE),
        max_age=600,
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.hsts_enabled)
    app.add_middleware(RequestContextMiddleware)
    # --- #338 languages: copy in the member's / Accept-Language's language (ADR 0419).
    from app.api.middleware.language import LanguageMiddleware
    from app.core.localization import install as install_copy_catalogs

    install_copy_catalogs()
    app.add_middleware(LanguageMiddleware)
    # --- end #338
    app.include_router(api_router, prefix=settings.api_v1_prefix)
    # --- #168 platform operators: `/ops/v1` at the app root, behind its router-level operator
    # guard (ADR 0269).
    from app.api.ops.v1.router import ops_router

    app.include_router(ops_router, prefix="/ops/v1")
    # --- end #168
    install_openapi(app)

    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls=OTEL_EXCLUDED_URLS)
    return app


# --- #222 public share: no trace span for the public share page, whose path carries the token.
# Comma-separated regexes searched in the request URL (OpenTelemetry `excluded_urls`).
OTEL_EXCLUDED_URLS = "healthz,readyz,api/v1/public/shares"
# --- end #222


app = create_app()
