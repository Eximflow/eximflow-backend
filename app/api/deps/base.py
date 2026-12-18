"""Shared FastAPI dependencies — assemble services (service ← repositories ← db session).

Endpoints depend on services from here; they never construct repositories or touch the DB directly.

The request's tenant transaction (`get_db`) is used with `scope="function"`: it commits when the
endpoint returns and BEFORE the response is sent, so a failed commit becomes an error response,
never a 2xx for a write that didn't happen.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.purser.planner import PlannerSettings
from app.ai.readers.buyer_po import BuyerPoReader
from app.ai.readers.coa import CoaReader
from app.ai.readers.compose_assist import ComposeAssistReader
from app.ai.readers.documents import NameEquivalenceReader
from app.ai.readers.freight_quote import FreightQuoteReader
from app.ai.readers.import_column_mapping import ImportColumnMappingReader
from app.ai.readers.intake import ReplyDraftReader, RequirementExtractReader
from app.ai.readers.payment_advice import PaymentAdviceReader
from app.ai.readers.recovery_wording import RecoveryWordingReader
from app.ai.router.factory import build_model_router
from app.ai.router.router import ModelRouter
from app.api.ratelimits import client_ip, enforce, get_request_rate_limiter, record_auth_failure
from app.clients.auth.base import AuthProvider
from app.clients.auth.factory import get_auth_provider
from app.clients.composio.base import ComposioClient
from app.clients.composio.factory import get_composio
from app.clients.embeddings.factory import get_embeddings
from app.clients.pdf.base import PdfRenderer
from app.clients.pdf.factory import get_pdf_renderer
from app.clients.queue.base import TaskQueue
from app.clients.queue.factory import get_task_queue
from app.clients.ratelimit.base import RateLimiter
from app.clients.scanning.base import VirusScanner
from app.clients.scanning.factory import get_virus_scanner, virus_scanner_checks
from app.clients.storage.base import ObjectStorage
from app.clients.storage.factory import get_storage
from app.clients.stream.factory import get_stream_bus
from app.clients.tracking.factory import TrackingProviders, get_tracking_providers
from app.clients.vectors.factory import get_vector_store
from app.clients.webhooks.factory import allow_private_targets
from app.core import copy, tenancy
from app.core.access_policy import (
    FieldClass,
    SensitiveResource,
    cost_documents_visible,
    field_visible,
    payables_visible,
)
from app.core.ai_features import AIFeature
from app.core.approval_constants import ActionType
from app.core.config import Settings, get_settings
from app.core.constants import ActorType, DependencyName
from app.core.exceptions import (
    BadRequestError,
    ConfigError,
    NotFoundError,
    PermissionDeniedError,
    UnauthorizedError,
)
from app.core.permissions import Permission
from app.core.redis import get_redis
from app.core.tenancy import TenantContext
from app.db.session import SessionFactory, SessionMaker, engine, system_session, tenant_session
from app.db.vectors import VectorRepository
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.ai_feature import AIFeatureSettingRepository
from app.repositories.ai_run import AIRunRepositories, ai_run_repositories
from app.repositories.ai_usage import AIUsageRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.archive import DependentsRepository
from app.repositories.bank_submission import (
    BankDiscrepancyRepository,
    BankLookupRepository,
    BankSubmissionDocumentRepository,
    BankSubmissionRepository,
    BankSubmissionShipmentRepository,
)
from app.repositories.buyer_po import (
    BuyerPoDifferenceRepository,
    BuyerPoLineRepository,
    BuyerPoLookupRepository,
    BuyerPoRepository,
)
from app.repositories.buying import BuyingRepositories
from app.repositories.check import CheckRuleRepository, CheckRunRepository, DiscrepancyRepository
from app.repositories.company import (
    ApprovalLimitSettingsRepository,
    CompanyBankAccountRepository,
    CompanyRegistrationRepository,
    PaymentTermRepository,
)
from app.repositories.compose import ComposeRepositories
from app.repositories.cost_documents import CostDocumentRepository
from app.repositories.country_packs import WorkspaceCountryPackRepository
from app.repositories.credit import (
    CreditHoldRepository,
    ExposureRepository,
    PartyCreditLimitRepository,
)
from app.repositories.customs import (
    CustomsChecklistRepository,
    CustomsDeclarationEventRepository,
    CustomsDeclarationLineRepository,
    CustomsDeclarationRepository,
    CustomsJobChargeRepository,
    CustomsJobRepository,
    CustomsLookupRepository,
)
from app.repositories.dashboard import DashboardRepository
from app.repositories.data_rights import DataRightsRepositories
from app.repositories.desk import DeskRepositories
from app.repositories.document import DocumentRepositories
from app.repositories.document_records import (
    DocumentDataOverrideRepository,
    DocumentRecordRepository,
)
from app.repositories.entity import (
    IntercompanyRepository,
    LegalEntityRepository,
    LocationRepository,
    MembershipEntityRepository,
)
from app.repositories.export import ExportRepository
from app.repositories.extraction import ExtractionRepositories, workflow_scope
from app.repositories.follow_up import FollowUpRepositories
from app.repositories.identity import AuthIdentityRepository, TenantRepository, UserRepository
from app.repositories.imports import (
    ImportedRecordRepository,
    ImportRepository,
    ImportRowRepository,
    MasterDataLookupRepository,
    OpeningLookupRepository,
)
from app.repositories.intake import IntakeLookupRepository
from app.repositories.integration import IntegrationConnectionRepository
from app.repositories.invitation import InvitationRepository
from app.repositories.lc_terms_sheet import LcTermsLookupRepository, LcTermsSheetRepository
from app.repositories.letter_of_credit import (
    LCAmendmentRepository,
    LCConditionRepository,
    LCLinkRepository,
    LCRequiredDocumentRepository,
    LCScrutinyRepository,
    LCTradeRepository,
    LetterOfCreditRepository,
)
from app.repositories.membership import MembershipRepository
from app.repositories.memory import MemoryItemRepository
from app.repositories.message import (
    MessageAttachmentRepository,
    MessageRepository,
    MessageThreadRepository,
)
from app.repositories.messaging import (
    MergeRepository,
    MessageTemplateRepository,
    OutboundMessageRepository,
)
from app.repositories.money import OutgoingPaymentRepository, StatementRepository
from app.repositories.notification import NotificationPreferenceRepository, NotificationRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.onboarding import OnboardingRepository
from app.repositories.operations import OperationsRepository
from app.repositories.orders import (
    OrderLookupRepository,
    PurchaseOrderLineRepository,
    PurchaseOrderRepository,
    QuotationLineRepository,
    QuotationRepository,
    RequirementLineRepository,
    RequirementRepository,
    SalesOrderLineRepository,
    SalesOrderRepository,
)
from app.repositories.party import ContactRepository, PartyAddressRepository, PartyRepository
from app.repositories.party_bank import PartyBankAccountRepository
from app.repositories.party_document_requirement import PartyDocumentRequirementRepository
from app.repositories.party_kyc import PartyKycRepository
from app.repositories.party_merge import PartyMergeRepository
from app.repositories.party_summary import PartySummaryRepository
from app.repositories.payments import (
    FxRateRepository,
    IncentiveRepository,
    InvoiceRepository,
    PaymentLookups,
    PaymentRepositories,
    ShippingBillLookupRepository,
)
from app.repositories.platform_access import (
    ApiKeyRepository,
    ApiKeyRequestRepository,
    CustomRoleRepository,
    WebhookDeliveryRepository,
    WebhookSubscriptionRepository,
)
from app.repositories.price_history import PriceHistoryRepository
from app.repositories.price_list import PriceListRepository
from app.repositories.product import ProductDGRepository, ProductRepository
from app.repositories.product_catalog import (
    CatalogReferenceRepository,
    ProductClassificationRepository,
    ProductPackingRepository,
    ProductUnitRepository,
)
from app.repositories.purser import PurserStoreRepositories, purser_store_repositories
from app.repositories.quality import QualityRepositories
from app.repositories.records import (
    CommentRepository,
    FileLinkRepository,
    InteractionRepository,
    MemberDirectory,
    TaskRecordRepository,
)
from app.repositories.reference import (
    ContainerTypeRepository,
    CountryRepository,
    CurrencyRepository,
    HsRepository,
    ImdgClassRepository,
    IncotermRepository,
    PackageTypeRepository,
    PortRepository,
    TariffRepository,
    UnitRepository,
)
from app.repositories.reliability import IdempotencyRepository, OutboxRepository, TimerRepository
from app.repositories.reports import ReportRepository
from app.repositories.rule_pack import (
    DocRequirementRuleRepository,
    DocumentDependencyRepository,
    RulePackRepository,
    RulePackVersionRepository,
    RuleSuggestionRepository,
)
from app.repositories.sales import SalesQueryRepository, SalesRepositories
from app.repositories.samples import (
    SampleLineRepository,
    SampleLookupRepository,
    SampleRepository,
)
from app.repositories.shadow import ShadowRepositories
from app.repositories.shipment import ShipmentRepositories
from app.repositories.shipment_summary import ShipmentSummaryRepository
from app.repositories.subjects import SubjectRepository
from app.repositories.tally import TallyRepositories
from app.repositories.tariff_codes import TariffCodeRepository
from app.repositories.tracking_unit import TrackingUnit
from app.repositories.usage_limits import UsageLimitRepository
from app.repositories.view import SavedViewRepository, ViewPreferenceRepository
from app.schemas.auth import CurrentUser
from app.services.access_service import AccessService
from app.services.activity_service import ActivityService
from app.services.advance_service import AdvanceService
from app.services.ageing_report_service import AgeingReportService
from app.services.ai_feature_service import AIFeatureGate, AIFeatureService
from app.services.ai_run_service import AIRunService
from app.services.ai_usage_service import AIUsageService
from app.services.alerts.feed import AlertFeedService
from app.services.api_key_auth import ApiKeyAuthenticator, KeyRequest, RateSettings, is_api_key
from app.services.api_key_service import ApiKeyService
from app.services.approval_service import ApprovalApplier, ApprovalService, ApprovalSettings
from app.services.auth_service import AuthService
from app.services.automation_service import AutomationService
from app.services.bank_account_service import (
    ApprovalSettler,
    BankAccountService,
    BankSettings,
    RefundRecheck,  # --- #880 refund account
)
from app.services.bank_submission_service import BankSubmissionService
from app.services.buyer_po_service import (
    BuyerPoGate,
    BuyerPoRepositories,
    BuyerPoService,
    RulePackDocuments,
)
from app.services.certificate_service import CertificateService
from app.services.check_service import CheckService
from app.services.check_workflow_service import CheckWorkflowService
from app.services.collections_service import CollectionsService
from app.services.comment_service import CommentService
from app.services.company_service import BrandSettings, CompanyService
from app.services.compose_service import ComposeService, ComposeSettings
from app.services.consistency_service import ConsistencyService
from app.services.cost_sheet_service import CostSheetService
from app.services.country_pack_service import CountryPackService
from app.services.credit_service import CreditService
from app.services.custom_role_service import CustomRoleService
from app.services.customs_declaration_service import CustomsDeclarationService
from app.services.customs_job_service import CustomsJobService
from app.services.customs_shipping_bills import CustomsShippingBills
from app.services.data_rights_service import DataRightsService, data_rights_settings
from app.services.desk_case_service import DeskCaseService
from app.services.dev_workspace_service import DevWorkspaceService, dev_workspaces_enabled
from app.services.document_editor_service import DocumentEditorService
from app.services.document_field_service import DocumentFieldService
from app.services.document_record_service import DocumentRecordService
from app.services.document_service import DocumentService, DocumentSettings
from app.services.document_template_service import DocumentTemplateService
from app.services.entity_service import EntityService
from app.services.exception_planner_service import ExceptionPlannerService
from app.services.export_service import ExportService, export_settings
from app.services.extraction_service import ExtractionService
from app.services.file_service import FileService
from app.services.follow_up_service import FollowUpService, FollowUpServiceSettings
from app.services.followups.memory import ConfirmedMemoryFacts, MemoryFactsSource
from app.services.freight_quote_service import FreightQuoteService, MessageTextSource
from app.services.goods_receipt_service import GoodsReceiptService
from app.services.health_service import HealthService
from app.services.idempotency_service import IdempotencyService
from app.services.import_service import (
    ColumnMapper,
    ImportService,
    NoColumnMapper,
    ReaderColumnMapper,
)
from app.services.imports.opening.kit import OpeningKit, workspace_facts
from app.services.imports.opening.refs import WorkspaceFacts
from app.services.inbox_actions_service import InboxActionsService
from app.services.inbox_ai_service import InboxAIService
from app.services.inbox_service import InboxService
from app.services.incentive_service import IncentiveService, RefundPrecheckSource  # --- #881
from app.services.inspection_service import InspectionService
from app.services.integration_service import IntegrationService
from app.services.interaction_service import InteractionService
from app.services.invoice_lifecycle_service import InvoiceLifecycleService
from app.services.lc_terms_check import TermsSheetChecker
from app.services.lc_terms_sheet_service import LcTermsRepositories, LcTermsSheetService
from app.services.letter_of_credit_service import CoordinatorShipmentLC, LetterOfCreditService
from app.services.location_service import LocationService
from app.services.memory_index import MemoryIndex
from app.services.memory_service import MemoryService
from app.services.message_service import MessageService
from app.services.message_template_service import MessageTemplateService
from app.services.notification_service import NotificationService
from app.services.numbering_service import NumberingService
from app.services.onboarding_service import OnboardingService
from app.services.operations_service import OperationsService
from app.services.order_support import Actor, OrderRepositories
from app.services.outgoing_payment_service import OutgoingPaymentService
from app.services.owner_dashboard_service import OwnerDashboardService
from app.services.packing_list_service import PackingListService
from app.services.party_document_requirement_service import PartyDocumentRequirementService
from app.services.party_kyc_service import PartyKycService
from app.services.party_merge_service import PartyMergeService
from app.services.party_service import PartyService
from app.services.party_summary_service import PartySummaryService
from app.services.payee_checks import BankVerificationApplier
from app.services.payment_advice_service import PaymentAdviceService
from app.services.payment_service import PaymentService
from app.services.payment_term_service import PaymentTermService
from app.services.payments.shipping_bills import ShippingBillDirectory
from app.services.payments_support import ShipmentSignals
from app.services.pipeline_service import PipelineService
from app.services.price_history_service import PriceHistoryService
from app.services.price_list_service import PriceListService
from app.services.product_catalog_service import CatalogRepositories, ProductCatalogService
from app.services.product_certificate_service import ProductCertificateService
from app.services.product_index_service import ProductIndexService
from app.services.product_records import ProductRecords
from app.services.product_service import ProductService
from app.services.product_spec_service import ProductSpecService
from app.services.product_supplier_service import ProductSupplierService
from app.services.profile_service import ProfileService, ProfileSettings
from app.services.purchase_order_service import PurchaseOrderService
from app.services.purser.sources import ModuleSources
from app.services.purser_service import PurserService, PurserSettings
from app.services.quotation_service import QuotationService
from app.services.realisation_service import RealisationService
from app.services.realised_fx_service import RealisedFxService
from app.services.receivables_service import ReceivablesService
from app.services.record_changes import RecordChangeApplier, ShipmentRecordChanges
from app.services.recovery_wording import (
    ReaderRecoveryWriter,
    RecoveryWriter,
    TemplateRecoveryWriter,
)
from app.services.reference_service import ReferenceRepositories, ReferenceService
from app.services.refund_account_service import RefundAccountService  # --- #880 refund account
from app.services.remittance_service import RemittanceService
from app.services.report_service import ReportService
from app.services.requirement_analysis_service import RequirementAnalysisService
from app.services.requirement_service import RequirementService
from app.services.rule_pack_service import RulePackService
from app.services.rule_suggestion_applier import RuleSuggestionApplier
from app.services.sales_order_service import SalesOrderService
from app.services.sample_service import SampleRepositories, SampleService
from app.services.screening.confirm_guard import SanctionsConfirmGuard
from app.services.screening.service import PartyScreeningRepositories, PartyScreeningService
from app.services.screening_service import ScreeningService
from app.services.search_service import SearchService
from app.services.shadow.accuracy import AccuracyService
from app.services.shipment_check_service import ShipmentCheckService
from app.services.shipment_order_service import ShipmentFromOrderService
from app.services.shipment_service import ShipmentService
from app.services.shipment_summary_service import ShipmentSummaryService
from app.services.shipments.coordinator import ShipmentCoordinator
from app.services.shipments.signals import TrackSignals
from app.services.shipping_instructions_service import ShippingInstructionsService
from app.services.skill_service import SkillService
from app.services.statement_service import StatementService
from app.services.stock_service import PurchasingSettingsService, StockService
from app.services.stream_service import StreamService, StreamSettings
from app.services.subject_access import SubjectAccess
from app.services.supplier_coa_service import SupplierCoaService
from app.services.tally.bridge import (
    BridgeAuthenticator,
    BridgeIdentity,
    BridgeSettings,
    TallyBridgeService,
)
from app.services.tally.service import TallyService
from app.services.task_service import TaskService
from app.services.tenant_service import TenantService
from app.services.tracking_service import TrackingService
from app.services.tracking_sync_service import TrackingSyncService
from app.services.tracking_wiring import build_tracking_service, tracking_settings
from app.services.transport_document_service import TransportDocumentService
from app.services.vendor_bill_service import VendorBillService
from app.services.vgm_service import VgmService
from app.services.view_service import ViewService
from app.services.webhook_service import WebhookService
from app.services.webhooks.service import WebhookService as OutboundWebhookService

_bearer = HTTPBearer(auto_error=False)
# The Tally bridge's own key (ADR 0115): a separate scheme, accepted only on `/bridge/tally/*`.
_bridge_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="TallyBridgeKey",
    description="A Tally bridge key (`eftb_…`), created in Integrations → Tally.",
)
# The legal entity the caller works in (the entity switcher, ADR 0130 §3).
ENTITY_HEADER = "X-Entity-Id"

# ---------------------------------------------------------------- infrastructure


def get_session_factory() -> SessionMaker:
    """Overridden in integration tests to point at the test database."""
    return SessionFactory


def get_auth() -> AuthProvider:
    return get_auth_provider()


def get_object_storage() -> ObjectStorage:
    """Overridden in tests (fake storage, or RustFS from the test stack)."""
    return get_storage()


def get_upload_scanner() -> VirusScanner:
    return get_virus_scanner()


def get_queue() -> TaskQueue:
    """Overridden in tests with the fake queue."""
    return get_task_queue()

    return get_storage()


def get_composio_client() -> ComposioClient:
    return get_composio()


def get_tracking_provider_registry() -> TrackingProviders:
    """Overridden in tests with a registry holding a scripted fake."""
    return get_tracking_providers()


# ---------------------------------------------------------------- identity


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    sessions: SessionMaker = Depends(get_session_factory),
    auth: AuthProvider = Depends(get_auth),
    limiter: RateLimiter = Depends(get_request_rate_limiter),
) -> CurrentUser:
    """Verify the bearer token and resolve it to our tenant, user and role. Refused tokens count
    towards a per-IP limit (ADR 0066). A workspace API key (`efk_…`, ADR 0146) resolves to the
    member it acts for, narrowed to its scopes, on public operations only."""
    if credentials is None:
        raise UnauthorizedError("Sign in to continue.")
    if is_api_key(credentials.credentials):
        return await _api_key_principal(request, credentials.credentials, sessions, limiter)
    try:
        principal = await auth.verify(credentials.credentials)
        current = await AuthService(sessions).resolve(principal, entity_id=_entity_header(request))
    except UnauthorizedError:
        await record_auth_failure(request, limiter)
        raise
    request.state.current_user = current
    # --- #714 platform holds (ADR 0704): a held workspace's members reach only the routes that
    # explain the hold; checked before any permission check.
    if current.workspace_hold is not None:
        from app.core.platform_ops_constants import HOLD_ALLOWED_ROUTES
        from app.services.workspace_hold_service import hold_refusal

        template = getattr(request.scope.get("route"), "path_format", None)
        path = (
            template.removeprefix(get_settings().api_v1_prefix)
            if isinstance(template, str)
            else None
        )
        if (request.method, path) not in HOLD_ALLOWED_ROUTES:
            raise hold_refusal(current.workspace_hold)
    return current


def _entity_header(request: Request) -> uuid.UUID | None:
    """`X-Entity-Id`: the legal entity the caller works in (the entity switcher, ADR 0130 §3)."""
    raw = request.headers.get(ENTITY_HEADER)
    if raw is None or not raw.strip():
        return None
    try:
        return uuid.UUID(raw.strip())
    except ValueError as exc:
        raise BadRequestError(copy.ENTITIES["header_invalid"]) from exc


async def _api_key_principal(
    request: Request, token: str, sessions: SessionMaker, limiter: RateLimiter
) -> CurrentUser:
    settings = get_settings()
    route = request.scope.get("route")
    rid = getattr(request.state, "request_id", None)
    authenticator = ApiKeyAuthenticator(
        sessions,
        limiter,
        RateSettings(
            enabled=settings.http_rate_limits,
            default_per_minute=settings.api_key_requests_per_minute,
        ),
    )
    try:
        current = await authenticator.authenticate(
            token,
            KeyRequest(
                method=request.method,
                path=request.url.path,
                operation=getattr(route, "name", None),
                ip=client_ip(request),
                request_id=rid if isinstance(rid, str) else None,
            ),
            entity_id=_entity_header(request),
        )
    except UnauthorizedError:
        await record_auth_failure(request, limiter)
        raise
    structlog.contextvars.bind_contextvars(api_key_id=str(current.api_key_id))
    request.state.current_user = current
    return current


def get_tenant_context(
    request: Request, current: CurrentUser = Depends(get_current_user)
) -> TenantContext:
    rid = getattr(request.state, "request_id", None)
    return TenantContext(
        tenant_id=current.tenant_id,
        actor_type=ActorType.HUMAN,
        actor_id=current.user_id,
        request_id=rid if isinstance(rid, str) else None,
        entity_id=current.entity_id,
        entity_scope=current.entity_ids,
    )


def require(permission: Permission) -> Callable[..., Awaitable[CurrentUser]]:
    """Endpoint/router dependency: the caller's role must grant `permission`."""

    async def _check(current: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if permission not in current.permissions:
            raise PermissionDeniedError(
                "You don't have permission to do that.",
                context={"permission": permission.value, "role": current.role.value},
            )
        return current

    return _check


def require_any(*permissions: Permission) -> Callable[..., Awaitable[CurrentUser]]:
    """Endpoint/router dependency: the caller's role must grant at least one of `permissions`."""

    async def _check(current: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not any(p in current.permissions for p in permissions):
            raise PermissionDeniedError(
                "You don't have permission to do that.",
                context={
                    "permissions": [p.value for p in permissions],
                    "role": current.role.value,
                },
            )
        return current

    return _check


async def get_db(
    ctx: TenantContext = Depends(get_tenant_context),
    sessions: SessionMaker = Depends(get_session_factory),
) -> AsyncIterator[AsyncSession]:
    """The request's tenant transaction (RLS-scoped). Commits on success, rolls back on error."""
    with tenancy.use(ctx):
        async with tenant_session(ctx, sessions) as session:
            yield session


# Annotated (#799): mypy cannot infer it across the import cycle with the later modules.
DB: Any = Depends(get_db, scope="function")

# ---------------------------------------------------------------- AI feature switches (ADR 0080)


def get_ai_feature_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> AIFeatureService:
    return AIFeatureService(
        ctx, AIFeatureSettingRepository(db), AuditRepository(db), EventRepository(db)
    )


def get_ai_usage_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> AIUsageService:
    return AIUsageService(
        ctx,
        AIUsageRepository(db),
        AuditRepository(db),
        EventRepository(db),
        UsageLimitRepository(db),
    )


def require_ai(feature: AIFeature) -> Callable[..., Awaitable[None]]:
    """Endpoint dependency for a route that only makes sense with AI: 409 `ai_feature_disabled`
    when the feature is off for the deployment or the workspace."""

    async def _check(features: AIFeatureService = Depends(get_ai_feature_service)) -> None:
        await features.require(feature)

    return _check


def get_desk_case_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    features: AIFeatureService = Depends(get_ai_feature_service),
) -> DeskCaseService:
    """Desk cases (ADR 0211): reads, pause/resume and wake, on the request's transaction."""
    return DeskCaseService(ctx, DeskRepositories.on(db), features)


def get_ai_feature_gate(sessions: SessionMaker = Depends(get_session_factory)) -> AIFeatureGate:
    """The switches in short transactions of their own (services that hold none across calls)."""
    return AIFeatureGate.on(sessions)


def get_accuracy_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    features: AIFeatureService = Depends(get_ai_feature_service),
    current: CurrentUser = Depends(get_current_user),
) -> AccuracyService:
    """The accuracy dashboard (ADR 0212): shadow runs, matches and daily metrics. Reads history
    only, so it works with AI switched off. Samples from supplier-cost documents follow the
    reader's field policy (ADR 0145)."""
    return AccuracyService(
        ctx,
        ShadowRepositories.for_session(db),
        features,
        cost_documents=(
            None if cost_documents_visible(current.policy) else CostDocumentRepository(db)
        ),
    )


# ---------------------------------------------------------------- services


def get_party_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PartyService:
    return PartyService(
        ctx,
        PartyRepository(db),
        PartyAddressRepository(db),
        ContactRepository(db),
        AuditRepository(db),
        EventRepository(db),
        payment_terms=PaymentTermRepository(db),
        dependents=DependentsRepository(db),
        permissions=current.permissions,
    )


def get_party_screening_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    sessions: SessionMaker = Depends(get_session_factory),
) -> PartyScreeningService:
    """Sanctions and denied-party screening, holds and decisions (ADRs 0234, 0235). A hold
    records an on-the-spot screening in a transaction of its own (`sessions`)."""
    return PartyScreeningService(
        ctx, PartyScreeningRepositories.on(db), permissions=current.permissions, sessions=sessions
    )


def get_product_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ProductService:
    return ProductService(
        ctx,
        ProductRepository(db),
        ProductDGRepository(db),
        AuditRepository(db),
        EventRepository(db),
        TimerRepository(db),
        dependents=DependentsRepository(db),
        permissions=current.permissions,
        catalog=_catalog_repositories(db),
    )


# ---------------------------------------------------------------- products and pricing (C1)


def _catalog_repositories(db: AsyncSession) -> CatalogRepositories:
    return CatalogRepositories(
        classifications=ProductClassificationRepository(db),
        units=ProductUnitRepository(db),
        packings=ProductPackingRepository(db),
        reference=CatalogReferenceRepository(db),
    )


def get_product_catalog_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ProductCatalogService:
    return ProductCatalogService(
        ctx,
        ProductRepository(db),
        _catalog_repositories(db),
        AuditRepository(db),
        EventRepository(db),
        permissions=current.permissions,
    )


def get_price_history_service(
    db: AsyncSession = DB,
    current: CurrentUser = Depends(get_current_user),
) -> PriceHistoryService:
    return PriceHistoryService(
        ProductRepository(db), PriceHistoryRepository(db, current.user_id, current.tenant_id)
    )


# ---------------------------------------------------------------- record framework (ADR 0075)


def get_subject_access(
    db: AsyncSession = DB, current: CurrentUser = Depends(get_current_user)
) -> SubjectAccess:
    return SubjectAccess(current.permissions, SubjectRepository(db), policy=current.policy)


def get_task_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
) -> TaskService:
    return TaskService(
        ctx,
        access,
        TaskRecordRepository(db),
        MemberDirectory(db),
        ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db)),
        AuditRepository(db),
        EventRepository(db),
        TimerRepository(db),
    )


def get_comment_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
) -> CommentService:
    return CommentService(
        ctx,
        access,
        CommentRepository(db),
        MemberDirectory(db),
        AuditRepository(db),
        EventRepository(db),
    )


def get_interaction_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
    # --- #319 interactions: the follow-up task is made and moved by the task service
    tasks: TaskService = Depends(get_task_service),
) -> InteractionService:
    return InteractionService(
        ctx,
        access,
        InteractionRepository(db),
        ContactRepository(db),
        AuditRepository(db),
        EventRepository(db),
        tasks,
        MemberDirectory(db),
    )


def get_notification_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> NotificationService:
    return NotificationService(
        ctx,
        current.user_id,
        NotificationRepository(db),
        NotificationPreferenceRepository(db),
        MemberDirectory(db),
        TenantRepository(db),
        TimerRepository(db),
        OutboxRepository(db),
        AuditRepository(db),
    )


def get_search_service(
    db: AsyncSession = DB, access: SubjectAccess = Depends(get_subject_access)
) -> SearchService:
    return SearchService(access, SubjectRepository(db))


def get_document_repositories(db: AsyncSession = DB) -> DocumentRepositories:
    return DocumentRepositories.for_session(db)


def get_document_service(
    db: AsyncSession = DB,
    repos: DocumentRepositories = Depends(get_document_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    storage: ObjectStorage = Depends(get_object_storage),
    scanner: VirusScanner = Depends(get_upload_scanner),
    queue: TaskQueue = Depends(get_queue),
    current: CurrentUser = Depends(get_current_user),
) -> DocumentService:
    settings = get_settings()
    return DocumentService(
        ctx,
        repos,
        storage,
        scanner,
        queue,
        DocumentSettings(
            max_bytes=settings.document_max_bytes,
            signed_url_ttl=timedelta(seconds=settings.document_signed_url_ttl_s),
            api_prefix=settings.api_v1_prefix,
        ),
        shipment_facts=TrackSignals(
            ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
        ),
        costs_visible=cost_documents_visible(current.policy),
        finance_visible=Permission.FINANCE_READ in current.permissions,  # --- #258
    )


def get_file_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
    documents: DocumentService = Depends(get_document_service),
) -> FileService:
    return FileService(
        ctx, access, FileLinkRepository(db), documents, AuditRepository(db), EventRepository(db)
    )


def get_report_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ReportService:
    return ReportService(
        ctx,
        current.permissions,
        ReportRepository(db),
        TenantRepository(db),
        policy=current.policy,
    )


def get_export_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    queue: TaskQueue = Depends(get_queue),
    storage: ObjectStorage = Depends(get_object_storage),
    reports: ReportService = Depends(get_report_service),
) -> ExportService:
    return ExportService(
        ctx,
        current.permissions,
        ExportRepository(db),
        AuditRepository(db),
        EventRepository(db),
        queue,
        storage,
        export_settings(get_settings()),
        reports,
        policy=current.policy,
    )


def get_document_field_service(
    repos: DocumentRepositories = Depends(get_document_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> DocumentFieldService:
    # Bank details on documents are shown in full only to people with finance access, unless
    # their role hides them (ADR 0145).
    return DocumentFieldService(
        ctx,
        repos,
        reveal_sensitive=field_visible(current.policy, FieldClass.BANK, SensitiveResource.DOCUMENT),
        costs_visible=cost_documents_visible(current.policy),
    )


def get_extraction_service(
    db: AsyncSession = DB,
    repos: DocumentRepositories = Depends(get_document_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    queue: TaskQueue = Depends(get_queue),
    current: CurrentUser = Depends(get_current_user),
) -> ExtractionService:
    return ExtractionService(
        ctx,
        repos,
        ExtractionRepositories.for_session(db),
        queue,
        reveal_sensitive=field_visible(current.policy, FieldClass.BANK, SensitiveResource.DOCUMENT),
        costs_visible=cost_documents_visible(current.policy),
    )


def get_check_workflow_service(
    sessions: SessionMaker = Depends(get_session_factory),
) -> CheckWorkflowService:
    """No request transaction: the workflow opens short ones and holds none across model calls."""

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, sessions)

    router = build_model_router(AIRunService(scope))
    return CheckWorkflowService(
        workflow_scope(sessions), NameEquivalenceReader(router), approvals=approval_settings()
    )


def get_data_rights_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    queue: TaskQueue = Depends(get_queue),
    storage: ObjectStorage = Depends(get_object_storage),
) -> DataRightsService:
    return DataRightsService(
        ctx,
        DataRightsRepositories.on(db),
        queue,
        storage,
        data_rights_settings(get_settings()),
    )


def get_custom_role_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> CustomRoleService:
    return CustomRoleService(
        ctx, CustomRoleRepository(db), AuditRepository(db), EventRepository(db)
    )


def get_api_key_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> ApiKeyService:
    return ApiKeyService(
        ctx,
        ApiKeyRepository(db),
        ApiKeyRequestRepository(db),
        CustomRoleRepository(db),
        AuditRepository(db),
        EventRepository(db),
        default_rate_per_minute=get_settings().api_key_requests_per_minute,
    )


def get_outbound_webhook_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> OutboundWebhookService:
    return OutboundWebhookService(
        ctx,
        WebhookSubscriptionRepository(db),
        WebhookDeliveryRepository(db),
        CustomRoleRepository(db),
        OutboxRepository(db),
        AuditRepository(db),
        EventRepository(db),
        allow_private_targets=allow_private_targets(get_settings()),
    )


def get_tenant_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    sessions: SessionMaker = Depends(get_session_factory),
    roles: CustomRoleService = Depends(get_custom_role_service),
) -> TenantService:
    return TenantService(
        ctx,
        TenantRepository(db),
        UserRepository(db),
        MembershipRepository(db),
        AuditRepository(db),
        EventRepository(db),
        screening=ScreeningService(sessions),
        entities=LegalEntityRepository(db),
        roles=roles,
        role_repo=CustomRoleRepository(db),
        invitations=InvitationRepository(db),
        usage_limits=UsageLimitRepository(db),
    )


def get_app_settings() -> Settings:
    """The deployment's settings, as a dependency (tests override it)."""
    return get_settings()


def get_dev_workspace_service(
    settings: Settings = Depends(get_app_settings),
    sessions: SessionMaker = Depends(get_session_factory),
) -> DevWorkspaceService:
    """404 (not 403) outside development and test: the route must look absent (ADR 0120 §5)."""
    if not dev_workspaces_enabled(settings):
        raise NotFoundError("Not found.")
    return DevWorkspaceService(sessions, settings)


def get_onboarding_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> OnboardingService:
    return OnboardingService(
        ctx,
        OnboardingRepository(db),
        TenantRepository(db),
        AuditRepository(db),
        EventRepository(db),
    )


# ---------------------------------------------------------------- access and company (ADR 0077-0079)


def get_profile_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    storage: ObjectStorage = Depends(get_object_storage),
    scanner: VirusScanner = Depends(get_upload_scanner),
) -> ProfileService:
    return ProfileService(
        ctx,
        current,
        users=UserRepository(db),
        tenants=TenantRepository(db),
        memberships=MembershipRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        storage=storage,
        scanner=scanner,
        settings=ProfileSettings(signature_max_bytes=get_settings().signature_max_bytes),
    )


def get_access_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> AccessService:
    settings = get_settings()
    return AccessService(
        ctx,
        invitations=InvitationRepository(db),
        memberships=MembershipRepository(db),
        tenants=TenantRepository(db),
        identities=AuthIdentityRepository(db),
        outbox=OutboxRepository(db),
        limits=ApprovalLimitSettingsRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        auth_provider=settings.auth_provider,
        invitation_ttl=timedelta(days=settings.invitation_expiry_days),
        redirect_url=settings.invitation_redirect_url,
        api_keys=ApiKeyRepository(db),
        usage_limits=UsageLimitRepository(db),
    )


def get_company_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    storage: ObjectStorage = Depends(get_object_storage),
    scanner: VirusScanner = Depends(get_upload_scanner),
) -> CompanyService:
    settings = get_settings()
    return CompanyService(
        ctx,
        entities=LegalEntityRepository(db),
        locations=LocationRepository(db),
        tenants=TenantRepository(db),
        registrations=CompanyRegistrationRepository(db),
        timers=TimerRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        storage=storage,
        scanner=scanner,
        settings=BrandSettings(
            logo_max_bytes=settings.brand_logo_max_bytes,
            letterhead_max_bytes=settings.brand_letterhead_max_bytes,
        ),
        permissions=current.permissions,
    )


def bank_account_service(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    reveal: bool,
    settler: ApprovalSettler | None = None,
    permissions: frozenset[Permission] = frozenset(),
    refund_recheck: RefundRecheck | None = None,  # --- #880 refund account
) -> BankAccountService:
    return BankAccountService(
        ctx,
        entities=LegalEntityRepository(db),
        company=CompanyBankAccountRepository(db),
        party_accounts=PartyBankAccountRepository(db),
        parties=PartyRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        reveal=reveal,
        settler=settler,
        settings=BankSettings(cooling=timedelta(hours=get_settings().bank_change_cooling_hours)),
        permissions=permissions,
        refund_recheck=refund_recheck,  # --- #880 refund account
    )


def get_payment_term_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PaymentTermService:
    return PaymentTermService(
        ctx,
        PaymentTermRepository(db),
        AuditRepository(db),
        EventRepository(db),
        permissions=current.permissions,
    )


def get_party_summary_service(
    db: AsyncSession = DB, current: CurrentUser = Depends(get_current_user)
) -> PartySummaryService:
    return PartySummaryService(
        PartyRepository(db),
        PartySummaryRepository(db),
        PartyBankAccountRepository(db),
        money_visible=Permission.FINANCE_READ in current.permissions,
    )


async def get_numbering_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> NumberingService:
    tenant = await TenantRepository(db).get(ctx.tenant_id)
    fy_start = tenant.fiscal_year_start_month if tenant is not None else 1
    return NumberingService(
        ctx, NumberingRepository(db), AuditRepository(db), fiscal_year_start_month=fy_start
    )


def get_price_list_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    numbering: NumberingService = Depends(get_numbering_service),
) -> PriceListService:
    return PriceListService(
        ctx,
        PriceListRepository(db),
        ProductUnitRepository(db),
        CatalogReferenceRepository(db),
        AuditRepository(db),
        EventRepository(db),
        numbering,
        permissions=current.permissions,
    )


def get_activity_service(
    db: AsyncSession = DB, access: SubjectAccess = Depends(get_subject_access)
) -> ActivityService:
    return ActivityService(AuditRepository(db), EventRepository(db), access)


def get_idempotency_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> IdempotencyService:
    return IdempotencyService(ctx, IdempotencyRepository(db))


def get_shipment_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    numbering: NumberingService = Depends(get_numbering_service),
) -> ShipmentService:
    repos = ShipmentRepositories.from_session(db)
    unit = TrackingUnit.on(db)
    return ShipmentService(
        ctx,
        repos,
        ShipmentCoordinator(ctx, repos, numbering),
        TenantRepository(db),
        map_overlay=TrackingService(ctx, unit.tracking, unit.shipments),
    )


def get_shipment_summary_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ShipmentSummaryService:
    repos = ShipmentRepositories.from_session(db)
    return ShipmentSummaryService(
        repos,
        ShipmentCoordinator(ctx, repos),
        ShipmentSummaryRepository(db),
        money_visible=Permission.FINANCE_READ in current.permissions,
    )


def get_transport_document_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> TransportDocumentService:
    repos = ShipmentRepositories.from_session(db)
    return TransportDocumentService(repos, ShipmentCoordinator(ctx, repos))


def get_party_document_requirement_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PartyDocumentRequirementService:
    return PartyDocumentRequirementService(
        ctx,
        PartyDocumentRequirementRepository(db),
        PartyRepository(db),
        AuditRepository(db),
        EventRepository(db),
        ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db)),
        permissions=current.permissions,
    )


def get_view_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    reports: ReportService = Depends(get_report_service),
) -> ViewService:
    return ViewService(
        ctx,
        ViewPreferenceRepository(db),
        SavedViewRepository(db),
        AuditRepository(db),
        can_manage_team=Permission.SETTINGS_MANAGE in current.permissions,
        reports=reports,
    )


# ---------------------------------------------------------------- orders (requirements -> POs)


def _order_repositories(db: AsyncSession) -> OrderRepositories:
    return OrderRepositories(
        requirements=RequirementRepository(db),
        requirement_lines=RequirementLineRepository(db),
        quotations=QuotationRepository(db),
        quotation_lines=QuotationLineRepository(db),
        sales_orders=SalesOrderRepository(db),
        sales_order_lines=SalesOrderLineRepository(db),
        purchase_orders=PurchaseOrderRepository(db),
        purchase_order_lines=PurchaseOrderLineRepository(db),
        lookups=OrderLookupRepository(db),
        tenants=TenantRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        timers=TimerRepository(db),
        payment_terms=PaymentTermRepository(db),
        sales=SalesRepositories.on(db),
        entities=LegalEntityRepository(db),
        locations=LocationRepository(db),
    )


def _actor(current: CurrentUser) -> Actor:
    return Actor(
        role=current.role, membership_id=current.membership_id, permissions=current.permissions
    )


async def get_requirement_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> RequirementService:
    return RequirementService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.QUOTATION),
        policy=current.policy,
    )


async def get_cost_sheet_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> CostSheetService:
    return CostSheetService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.COST_SHEET),
        # Export incentive rates from country-pack data (ADR 0138).
        tariff_codes=TariffCodeRepository(db),
        policy=current.policy,
    )


async def get_pipeline_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PipelineService:
    return PipelineService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.QUOTATION),
        policy=current.policy,
    )


# ---------------------------------------------------------------- rule packs, checks, LCs


def get_rule_pack_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> RulePackService:
    return RulePackService(
        ctx,
        RulePackRepository(db),
        RulePackVersionRepository(db),
        DocRequirementRuleRepository(db),
        DocumentDependencyRepository(db),
        RuleSuggestionRepository(db),
        AuditRepository(db),
        EventRepository(db),
    )


async def get_purchase_order_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    rule_packs: RulePackService = Depends(get_rule_pack_service),
) -> PurchaseOrderService:
    """Import purchase orders list what the destination's rule packs require (ADR 0139)."""
    return PurchaseOrderService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(
            current.policy, FieldClass.COST, SensitiveResource.PURCHASE_ORDER
        ),
        rule_packs=rule_packs,
        policy=current.policy,
    )


# ---------------------------------------------------------------- entities and locations (ADR 0130)


def get_location_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> LocationService:
    return LocationService(
        ctx,
        locations=LocationRepository(db),
        entities=LegalEntityRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        permissions=current.permissions,
    )


async def get_entity_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    rule_packs: RulePackService = Depends(get_rule_pack_service),
) -> EntityService:
    numbering = await get_numbering_service(db, ctx)
    return EntityService(
        ctx,
        entities=LegalEntityRepository(db),
        members=MembershipEntityRepository(db),
        intercompany=IntercompanyRepository(db),
        parties=PartyRepository(db),
        tenants=TenantRepository(db),
        sales_orders=SalesOrderRepository(db),
        sales_order_lines=SalesOrderLineRepository(db),
        fx_rates=FxRateRepository(db),
        numbering=numbering,
        audit=AuditRepository(db),
        events=EventRepository(db),
        # The inter-company purchase order is an import PO like any other (ADR 0139).
        purchase_orders=PurchaseOrderService(
            ctx,
            _order_repositories(db),
            numbering,
            costs_visible=field_visible(
                current.policy, FieldClass.COST, SensitiveResource.PURCHASE_ORDER
            ),
            rule_packs=rule_packs,
            policy=current.policy,
        ),
        permissions=current.permissions,
    )


# ---------------------------------------------------------------- buying and stock (ADRs 0139-0141)


async def get_vendor_bill_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> VendorBillService:
    """Supplier bills are costs and a supplier: roles that may not see both get 403
    `costs_hidden` (ADR 0145)."""
    return VendorBillService(
        ctx,
        BuyingRepositories.on(db),
        await get_numbering_service(db, ctx),
        costs_visible=payables_visible(current.policy, SensitiveResource.VENDOR_BILL),
    )


async def get_goods_receipt_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> GoodsReceiptService:
    """Receipts match their purchase order's draft bills again; that matching is internal and
    shows nothing to the caller, so it runs with costs visible. Who supplied a receipt follows
    the caller's field policy (ADR 0145)."""
    repos = BuyingRepositories.on(db)
    numbering = await get_numbering_service(db, ctx)
    bills = VendorBillService(ctx, repos, numbering, costs_visible=True)
    return GoodsReceiptService(
        ctx,
        repos,
        numbering,
        bills=bills,
        suppliers_visible=field_visible(
            current.policy, FieldClass.SUPPLIER, SensitiveResource.STOCK
        ),
    )


async def get_stock_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> StockService:
    return StockService(
        ctx,
        BuyingRepositories.on(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.STOCK),
        suppliers_visible=field_visible(
            current.policy, FieldClass.SUPPLIER, SensitiveResource.STOCK
        ),
    )


async def get_purchasing_settings_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> PurchasingSettingsService:
    return PurchasingSettingsService(
        ctx, BuyingRepositories.on(db), await get_numbering_service(db, ctx), costs_visible=True
    )


def get_letter_of_credit_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> LetterOfCreditService:
    return LetterOfCreditService(
        ctx,
        LetterOfCreditRepository(db),
        LCRequiredDocumentRepository(db),
        LCConditionRepository(db),
        LCAmendmentRepository(db),
        AuditRepository(db),
        EventRepository(db),
        # ADR 0099: links, scrutiny, drawings, and the shipment's lc_id via the coordinator.
        links=LCLinkRepository(db),
        scrutiny=LCScrutinyRepository(db),
        trade=LCTradeRepository(db),
        shipments=CoordinatorShipmentLC(
            ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
        ),
        # Deviations from the LC terms sheet the buyer was sent (ADR 0137).
        terms_sheets=TermsSheetChecker(LcTermsSheetRepository(db), LcTermsLookupRepository(db)),
    )


def get_check_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    lcs: LetterOfCreditService = Depends(get_letter_of_credit_service),
) -> CheckService:
    return CheckService(
        ctx,
        CheckRuleRepository(db),
        CheckRunRepository(db),
        DiscrepancyRepository(db),
        lcs,
        AuditRepository(db),
        EventRepository(db),
    )


def approval_settings() -> ApprovalSettings:
    return ApprovalSettings.from_config()


def get_memory_index() -> MemoryIndex | None:
    """Vector side of memory retrieval; None when no embedding provider is configured (memory
    then works from Postgres only)."""
    try:
        embeddings = get_embeddings()
    except ConfigError:
        return None
    return MemoryIndex(VectorRepository(get_vector_store()), embeddings)


def _memory_service(
    db: AsyncSession, ctx: TenantContext, index: MemoryIndex | None
) -> MemoryService:
    return MemoryService(
        ctx,
        MemoryItemRepository(db),
        PartyRepository(db),
        ProductRepository(db),
        AuditRepository(db),
        EventRepository(db),
        index=index,
        features=AIFeatureSettingRepository(db),
    )


def get_approval_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    index: MemoryIndex | None = Depends(get_memory_index),
    current: CurrentUser = Depends(get_current_user),
) -> ApprovalService:
    # Internal actions (ADR 0058) are applied in the approval's own transaction.
    appliers: dict[ActionType, ApprovalApplier] = {
        ActionType.CONFIRM_MEMORY: _memory_service(db, ctx, index),
        ActionType.ADOPT_RULE: RuleSuggestionApplier(get_rule_pack_service(db, ctx)),
        # Approving "change bank details" is the second person's verification (ADR 0079).
        ActionType.CHANGE_BANK_DETAILS: BankVerificationApplier(
            bank_account_service(db, ctx, reveal=False), PartyBankAccountRepository(db)
        ),
        # A record change AI proposed, applied by the approving person (ADR 0211).
        ActionType.APPLY_RECORD_CHANGE: RecordChangeApplier(
            {
                "shipment": ShipmentRecordChanges(
                    ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
                )
            }
        ),
        # --- #349 import lc: an approved LC application moves the LC to `applied` (ADR 0397).
        ActionType.SUBMIT_LC_APPLICATION: _lc_application_applier(db, ctx),
        # --- #350 import lc presentations: an approved waiver accepts the documents.
        ActionType.ACCEPT_LC_DISCREPANCIES: _lc_discrepancy_applier(db, ctx),
        # --- #264 report schedules: approving outside recipients activates the schedule.
        ActionType.APPROVE_REPORT_SCHEDULE: _report_schedule_applier(db, ctx),
    }
    return ApprovalService(
        ctx,
        ApprovalRepositories.on(db),
        settings=approval_settings(),
        appliers=appliers,
        reviewer=current,
        policy=current.policy,
    )


def get_bank_account_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    approvals: ApprovalService = Depends(get_approval_service),
) -> BankAccountService:
    # Full numbers only for owners and finance; everyone else gets them masked.
    return bank_account_service(
        db,
        ctx,
        reveal=field_visible(current.policy, FieldClass.BANK, SensitiveResource.BANK_ACCOUNT),
        settler=approvals,
        permissions=current.permissions,
        refund_recheck=_refund_recheck(db, ctx, current, approvals),  # --- #880 refund account
    )


# --- #880 refund account
def _refund_recheck(
    db: AsyncSession, ctx: TenantContext, current: CurrentUser, approvals: ApprovalService
) -> RefundRecheck:
    """After a bank PATCH resets a refund status, or an archive: re-evaluate the entity's open
    claims in the request's transaction. Built only when called, so other bank routes pay nothing
    (and add no dependency to the route)."""

    async def recheck(account_id: uuid.UUID, archived: bool) -> object:
        repos, lookups, signals = _payment_parts(db, ctx)
        features = get_ai_feature_service(db, ctx)
        incentives = IncentiveService(
            ctx,
            repos,
            lookups,
            approvals,
            amounts_visible=_amounts_visible(current),
            signals=signals,
            draft_amendments=await features.enabled(AIFeature.COLLECTIONS),
            shipping_bills=get_shipping_bills(db, ctx),
            relief_ledger=get_relief_ledger(db, ctx),
            precheck=_refund_precheck(db, ctx),  # --- #881
        )
        refunds = RefundAccountService(
            ctx,
            accounts=CompanyBankAccountRepository(db),
            entities=LegalEntityRepository(db),
            tenants=TenantRepository(db),
            claims=IncentiveRepository(db),
            incentives=incentives,
            bank=bank_account_service(db, ctx, reveal=False),
            audit=AuditRepository(db),
            events=EventRepository(db),
        )
        return await refunds.account_changed(account_id, archived=archived)

    return recheck


# --- end #880


def get_memory_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    index: MemoryIndex | None = Depends(get_memory_index),
) -> MemoryService:
    # Deciding a memory on its own screen settles the approval that asked about it.
    return MemoryService(
        ctx,
        MemoryItemRepository(db),
        PartyRepository(db),
        ProductRepository(db),
        AuditRepository(db),
        EventRepository(db),
        index=index,
        settler=ApprovalService(ctx, ApprovalRepositories.on(db), settings=approval_settings()),
        features=AIFeatureSettingRepository(db),
    )


# ---------------------------------------------------------------- Purser, skills


def get_ai_router(sessions: SessionMaker = Depends(get_session_factory)) -> ModelRouter:
    """The model router recording `ai_runs` in their own short transactions (overridden in tests
    with a router over scripted fake providers)."""

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, sessions)

    return build_model_router(AIRunService(scope))


def get_purser_service(
    sessions: SessionMaker = Depends(get_session_factory),
    router: ModelRouter = Depends(get_ai_router),
    index: MemoryIndex | None = Depends(get_memory_index),
) -> PurserService:
    """No request transaction: a turn opens short ones around (never across) model calls."""
    settings = get_settings()
    return PurserService.on_sessions(
        sessions,
        router,
        get_stream_bus().publish,
        settings=PurserSettings(
            planner=PlannerSettings(
                max_steps=settings.purser_max_steps,
                max_turn_cost_usd=settings.purser_max_turn_cost_usd,
            )
        ),
        approval_settings=approval_settings(),
        memory_index=index,
        sources=ModuleSources(sessions),
        features=AIFeatureGate.on(sessions),
    )


def get_skill_service(
    sessions: SessionMaker = Depends(get_session_factory),
    ctx: TenantContext = Depends(get_tenant_context),
    router: ModelRouter = Depends(get_ai_router),
) -> SkillService:
    def scope(c: TenantContext) -> AbstractAsyncContextManager[PurserStoreRepositories]:
        return purser_store_repositories(c, sessions)

    return SkillService(ctx, scope, router)


# ---------------------------------------------------------------- document drafting, follow-ups


def get_pdf() -> PdfRenderer:
    """Overridden in tests (HTML-only renderer)."""
    return get_pdf_renderer()


def get_compose_repositories(db: AsyncSession = DB) -> ComposeRepositories:
    return ComposeRepositories.on(db)


async def get_compose_assist(
    sessions: SessionMaker = Depends(get_session_factory),
    features: AIFeatureService = Depends(get_ai_feature_service),
) -> ComposeAssistReader | None:
    """The optional AI assist; None while Document drafting's AI is off for the deployment
    (AI_DOCUMENT_DRAFTING_ENABLED, off by default) or the workspace (ADR 0053, 0080)."""
    if not await features.enabled(AIFeature.DOCUMENT_DRAFTING):
        return None

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, sessions)

    return ComposeAssistReader(build_model_router(AIRunService(scope)))


async def get_compose_service(
    repos: ComposeRepositories = Depends(get_compose_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    documents: DocumentService = Depends(get_document_service),
    checks: CheckService = Depends(get_check_service),
    approvals: ApprovalService = Depends(get_approval_service),
    numbering: NumberingService = Depends(get_numbering_service),
    pdf: PdfRenderer = Depends(get_pdf),
    storage: ObjectStorage = Depends(get_object_storage),
    assist: ComposeAssistReader | None = Depends(get_compose_assist),
    current: CurrentUser = Depends(get_current_user),
) -> ComposeService:
    settings = get_settings()
    return ComposeService(
        ctx,
        repos,
        documents=documents,
        checks=checks,
        approvals=approvals,
        numbering=numbering,
        pdf=pdf,
        storage=storage,
        assist=assist,
        settings=ComposeSettings(
            ai_assist_enabled=assist is not None,
            logo_max_bytes=settings.compose_logo_max_bytes,
            costs_visible=cost_documents_visible(current.policy),
        ),
    )


def get_consistency_service(
    db: AsyncSession = DB,
    repos: ComposeRepositories = Depends(get_compose_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ConsistencyService:
    return ConsistencyService(
        ctx,
        repos,
        CustomsDeclarationRepository(db),
        CustomsDeclarationLineRepository(db),
        CostDocumentRepository(db),
        costs_visible=cost_documents_visible(current.policy),
    )


def get_packing_list_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    compose: ComposeService = Depends(get_compose_service),
    catalog: ProductCatalogService = Depends(get_product_catalog_service),
) -> PackingListService:
    repos = ShipmentRepositories.from_session(db)
    return PackingListService(repos, ShipmentCoordinator(ctx, repos), compose, catalog)


def get_packing_list_reader(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    catalog: ProductCatalogService = Depends(get_product_catalog_service),
) -> PackingListService:
    """Reads and saves of the packing list don't need the document engine."""
    repos = ShipmentRepositories.from_session(db)
    return PackingListService(repos, ShipmentCoordinator(ctx, repos), catalog=catalog)


def get_vgm_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    compose: ComposeService = Depends(get_compose_service),
) -> VgmService:
    repos = ShipmentRepositories.from_session(db)
    return VgmService(repos, ShipmentCoordinator(ctx, repos), compose)


async def get_quotation_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    compose: ComposeService = Depends(get_compose_service),
) -> QuotationService:
    """Accepting with `issue_pi` drafts the PI document like issue-proforma (ADR 0089)."""
    return QuotationService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.QUOTATION),
        actor=_actor(current),
        drafter=compose,
        policy=current.policy,
    )


async def get_sales_order_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    compose: ComposeService = Depends(get_compose_service),
    rule_packs: RulePackService = Depends(get_rule_pack_service),
    screening: PartyScreeningService = Depends(get_party_screening_service),
) -> SalesOrderService:
    """Issuing a PI drafts its document through compose, in the same transaction (ADR 0089);
    confirming runs the hard checks (buyer PO differences, ADR 0136; sanctions, ADR 0235), then
    the customer's credit (ADR 0132)."""
    return SalesOrderService(
        ctx,
        _order_repositories(db),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.SALES_ORDER),
        drafter=compose,
        rule_packs=rule_packs,
        # Hard checks before confirming, in order: the buyer PO's differences are decided
        # (ADR 0136), no party has an unresolved sanctions match (ADR 0235). The credit check
        # (ADR 0132) runs after them.
        confirm_guards=(
            BuyerPoGate(BuyerPoRepository(db), BuyerPoDifferenceRepository(db)),
            SanctionsConfirmGuard(screening),
            # --- #116 every line's export controls are settled (ADR 0284)
            _export_control_confirm_guard(db, ctx),
        ),
        credit=credit_service(db, ctx, current),
        policy=current.policy,
    )


def credit_service(db: AsyncSession, ctx: TenantContext, current: CurrentUser) -> CreditService:
    return CreditService(
        ctx,
        limits=PartyCreditLimitRepository(db),
        holds=CreditHoldRepository(db),
        exposure=ExposureRepository(db),
        parties=PartyRepository(db),
        entities=LegalEntityRepository(db),
        tenants=TenantRepository(db),
        fx_rates=FxRateRepository(db),
        memberships=MembershipRepository(db),
        approval_limits=ApprovalLimitSettingsRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        actor=_actor(current),
    )


def get_party_kyc_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PartyKycService:
    return PartyKycService(
        ctx,
        documents=PartyKycRepository(db),
        parties=PartyRepository(db),
        tenants=TenantRepository(db),
        timers=TimerRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        permissions=current.permissions,
    )


def get_party_merge_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> PartyMergeService:
    return PartyMergeService(
        ctx,
        merges=PartyMergeRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
        permissions=current.permissions,
    )


def get_credit_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> CreditService:
    return credit_service(db, ctx, current)


def get_document_template_service(
    repos: ComposeRepositories = Depends(get_compose_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
) -> DocumentTemplateService:
    return DocumentTemplateService(ctx, repos, logo_max_bytes=get_settings().compose_logo_max_bytes)


def get_memory_facts(db: AsyncSession = DB) -> MemoryFactsSource:
    """Confirmed party memory (ADR 0060, 0063): proposed items never reach a follow-up."""
    return ConfirmedMemoryFacts(MemoryItemRepository(db))


def get_follow_up_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    approvals: ApprovalService = Depends(get_approval_service),
    memory: MemoryFactsSource = Depends(get_memory_facts),
) -> FollowUpService:
    return FollowUpService(
        ctx,
        FollowUpRepositories.on(db),
        approvals,
        memory=memory,
        settings=FollowUpServiceSettings.from_config(),
    )


def get_automation_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> AutomationService:
    return AutomationService(
        ctx, ApprovalRepositories.on(db), raise_after=get_settings().approvals_raise_after
    )


def get_stream_service(sessions: SessionMaker = Depends(get_session_factory)) -> StreamService:
    """No request transaction: the stream opens its own short one to replay, then holds none."""
    settings = get_settings()
    return StreamService(
        sessions,
        get_stream_bus(),
        settings=StreamSettings(
            heartbeat_s=settings.sse_heartbeat_s,
            max_connection_s=settings.sse_max_connection_s,
            replay_limit=settings.sse_replay_limit,
            replay_skew_s=settings.sse_replay_skew_s,
        ),
    )


# ---------------------------------------------------------------- live tracking, freight, exceptions


def get_tracking_unit(db: AsyncSession = DB) -> TrackingUnit:
    return TrackingUnit.on(db)


def get_tracking_service(
    unit: TrackingUnit = Depends(get_tracking_unit),
    ctx: TenantContext = Depends(get_tenant_context),
    providers: TrackingProviders = Depends(get_tracking_provider_registry),
) -> TrackingService:
    return build_tracking_service(ctx, unit, providers=providers, settings=get_settings())


def get_tracking_sync_service(
    sessions: SessionMaker = Depends(get_session_factory),
    providers: TrackingProviders = Depends(get_tracking_provider_registry),
) -> TrackingSyncService:
    """Webhooks have no bearer token: the service opens tenant transactions per subscription."""
    settings = get_settings()
    return TrackingSyncService(
        sessions,
        providers,
        settings=tracking_settings(settings),
        build=lambda ctx, unit: build_tracking_service(
            ctx, unit, providers=providers, settings=settings
        ),
    )


def get_model_router(sessions: SessionMaker = Depends(get_session_factory)) -> ModelRouter:
    """The model router, recording `ai_runs` in their own transactions."""

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, sessions)

    return build_model_router(AIRunService(scope))


async def get_recovery_writer(
    router: ModelRouter = Depends(get_model_router),
    features: AIFeatureService = Depends(get_ai_feature_service),
) -> RecoveryWriter:
    """AI wording for recovery plans; the fixed template wording while Live tracking's AI is off."""
    if not await features.enabled(AIFeature.LIVE_TRACKING):
        return TemplateRecoveryWriter()
    return ReaderRecoveryWriter(RecoveryWordingReader(router))


def get_freight_quote_reader(router: ModelRouter = Depends(get_model_router)) -> FreightQuoteReader:
    return FreightQuoteReader(router)


def get_exception_planner_service(
    unit: TrackingUnit = Depends(get_tracking_unit),
    ctx: TenantContext = Depends(get_tenant_context),
    writer: RecoveryWriter = Depends(get_recovery_writer),
) -> ExceptionPlannerService:
    return ExceptionPlannerService(
        ctx,
        unit,
        approvals=ApprovalService(ctx, unit.approvals, settings=approval_settings()),
        writer=writer,
    )


def require_field(
    field_class: FieldClass, resource: SensitiveResource
) -> Callable[..., Awaitable[CurrentUser]]:
    """Endpoint dependency: the caller's field policy must show `field_class` on `resource`
    (ADR 0145); 403 `costs_hidden` otherwise."""

    async def _check(current: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not field_visible(current.policy, field_class, resource):
            raise PermissionDeniedError(
                copy.COMPOSE["costs_hidden"],
                details={"code": "costs_hidden"},
                context={"field_class": field_class.value, "resource": resource.value},
            )
        return current

    return _check


async def require_cost_access(current: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    """Freight quotes, landed cost and exception plans are what we pay: visible to people who
    may see costs on freight (ADR 0025, 0145)."""
    if not field_visible(current.policy, FieldClass.COST, SensitiveResource.FREIGHT):
        raise PermissionDeniedError(
            "You don't have permission to do that.",
            context={"permission": "costs", "role": current.role.value},
        )
    return current


class _InboxText:
    def __init__(self, inbox: InboxService) -> None:
        self._inbox = inbox

    async def message_text(self, message_id: uuid.UUID) -> str:
        return (await self._inbox.message_body(message_id)).text


def get_payment_advice_reader(
    router: ModelRouter = Depends(get_model_router),
) -> PaymentAdviceReader:
    return PaymentAdviceReader(router)


def get_payment_advice_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    reader: PaymentAdviceReader = Depends(get_payment_advice_reader),
    storage: ObjectStorage = Depends(get_object_storage),
) -> PaymentAdviceService:
    """Bank advice emails -> a suggested payment, never applied (ADR 0063)."""
    inbox = InboxService(
        ctx,
        MessageThreadRepository(db),
        MessageRepository(db),
        MessageAttachmentRepository(db),
        AuditRepository(db),
        EventRepository(db),
        storage,
    )
    return PaymentAdviceService(
        ctx,
        inbox,
        MessageThreadRepository(db),
        MessageRepository(db),
        PartyRepository(db),
        InvoiceRepository(db),
        reader,
    )


def get_freight_quote_service(
    db: AsyncSession = DB,
    unit: TrackingUnit = Depends(get_tracking_unit),
    ctx: TenantContext = Depends(get_tenant_context),
    reader: FreightQuoteReader = Depends(get_freight_quote_reader),
    storage: ObjectStorage = Depends(get_object_storage),
) -> FreightQuoteService:
    inbox = InboxService(
        ctx,
        MessageThreadRepository(db),
        MessageRepository(db),
        MessageAttachmentRepository(db),
        AuditRepository(db),
        EventRepository(db),
        storage,
    )
    messages: MessageTextSource = _InboxText(inbox)
    return FreightQuoteService(
        ctx,
        unit,
        approvals=ApprovalService(ctx, unit.approvals, settings=approval_settings()),
        reader=reader,
        messages=messages,
    )


# ---------------------------------------------------------------- integrations, inbox, imports


def get_webhook_service(
    sessions: SessionMaker = Depends(get_session_factory),
    storage: ObjectStorage = Depends(get_object_storage),
    queue: TaskQueue = Depends(get_queue),
) -> WebhookService:
    return WebhookService(sessions, settings=get_settings(), storage=storage, queue=queue)


def get_inbox_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    storage: ObjectStorage = Depends(get_object_storage),
    current: CurrentUser = Depends(get_current_user),
) -> InboxService:
    return InboxService(
        ctx,
        MessageThreadRepository(db),
        MessageRepository(db),
        MessageAttachmentRepository(db),
        AuditRepository(db),
        EventRepository(db),
        storage,
        cost_documents=(
            None if cost_documents_visible(current.policy) else CostDocumentRepository(db)
        ),
    )


def get_integration_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    composio: ComposioClient = Depends(get_composio_client),
) -> IntegrationService:
    return IntegrationService(
        ctx,
        IntegrationConnectionRepository(db),
        OutboxRepository(db),
        AuditRepository(db),
        EventRepository(db),
        composio=composio,
        settings=get_settings(),
    )


# ---------------------------------------------------------------- Tally sync (ADR 0115-0118)


def get_tally_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> TallyService:
    return TallyService(
        ctx,
        TallyRepositories.on(db),
        AuditRepository(db),
        EventRepository(db),
        offline_after_s=get_settings().tally_offline_after_s,
    )


async def get_bridge_identity(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bridge_bearer),
    sessions: SessionMaker = Depends(get_session_factory),
    limiter: RateLimiter = Depends(get_request_rate_limiter),
) -> BridgeIdentity:
    """The bridge key on `/bridge/tally/*` (never a user's token). A refused key counts towards
    the per-IP sign-in failure limit; a good one is limited per key (ADR 0066)."""
    if credentials is None:
        await record_auth_failure(request, limiter)
        raise UnauthorizedError(copy.TALLY["key_unauthorized"])
    try:
        identity = await BridgeAuthenticator(sessions).authenticate(
            credentials.credentials, ip=client_ip(request)
        )
    except UnauthorizedError:
        await record_auth_failure(request, limiter)
        raise
    await enforce(
        limiter,
        f"tally-bridge:{identity.key_id}",
        limit=get_settings().tally_bridge_requests_per_minute,
        window_s=60,
        fail_open=True,
    )
    return identity


def get_bridge_context(
    request: Request, identity: BridgeIdentity = Depends(get_bridge_identity)
) -> TenantContext:
    rid = getattr(request.state, "request_id", None)
    return identity.context(rid if isinstance(rid, str) else None)


async def get_bridge_db(
    ctx: TenantContext = Depends(get_bridge_context),
    sessions: SessionMaker = Depends(get_session_factory),
) -> AsyncIterator[AsyncSession]:
    """The bridge request's tenant transaction (RLS-scoped to the key's workspace)."""
    with tenancy.use(ctx):
        async with tenant_session(ctx, sessions) as session:
            yield session


BRIDGE_DB = Depends(get_bridge_db, scope="function")


def get_tally_bridge_service(
    request: Request,
    db: AsyncSession = BRIDGE_DB,
    ctx: TenantContext = Depends(get_bridge_context),
    identity: BridgeIdentity = Depends(get_bridge_identity),
) -> TallyBridgeService:
    settings = get_settings()
    return TallyBridgeService(
        ctx,
        identity,
        TallyRepositories.on(db),
        AuditRepository(db),
        EventRepository(db),
        settings=BridgeSettings(
            lease_s=settings.tally_lease_s,
            max_items=settings.tally_lease_max_items,
            poll_s=settings.tally_poll_s,
        ),
        ip=client_ip(request),
    )


async def get_column_mapper(
    sessions: SessionMaker = Depends(get_session_factory),
    features: AIFeatureService = Depends(get_ai_feature_service),
) -> ColumnMapper:
    """The AI column mapper: a quarantined reader on the model router, recording `ai_runs`.
    While Import column mapping is off, no suggestions: a person maps every column."""
    if not await features.enabled(AIFeature.IMPORT_MAPPING):
        return NoColumnMapper()

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, sessions)

    router = build_model_router(AIRunService(scope))
    return ReaderColumnMapper(ImportColumnMappingReader(router))


def _opening_kit(
    db: AsyncSession, ctx: TenantContext, current: CurrentUser, numbering: NumberingService
) -> OpeningKit:
    """The modules open-balance imports create records through (ADR 0112 §7), on the request's
    session: each record is created as by hand, in the import's transaction."""
    audit, events = AuditRepository(db), EventRepository(db)
    repos, lookups, signals = _payment_parts(db, ctx)
    shipping_bills = get_shipping_bills(db, ctx)
    realisation = RealisationService(
        ctx, repos, lookups, amounts_visible=True, signals=signals, shipping_bills=shipping_bills
    )
    tenants = TenantRepository(db)

    async def workspace() -> WorkspaceFacts:
        return workspace_facts(await tenants.get(ctx.tenant_id))

    return OpeningKit(
        lookup=OpeningLookupRepository(db),
        parties=MasterDataLookupRepository(db),
        records=ImportedRecordRepository(db),
        audit=audit,
        workspace=workspace,
        price_lists=PriceListService(
            ctx,
            PriceListRepository(db),
            ProductUnitRepository(db),
            CatalogReferenceRepository(db),
            audit,
            events,
            numbering,
            permissions=current.permissions,
        ),
        sales_orders=SalesOrderService(
            ctx,
            _order_repositories(db),
            numbering,
            costs_visible=field_visible(
                current.policy, FieldClass.COST, SensitiveResource.SALES_ORDER
            ),
            policy=current.policy,
        ),
        shipments=ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db), numbering),
        invoices=ReceivablesService(
            ctx, repos, lookups, numbering, amounts_visible=True, signals=signals
        ),
        fx_rates=PaymentService(ctx, repos, lookups, realisation, signals),
        realisations=realisation,
        lcs=get_letter_of_credit_service(db, ctx),
        leads=lambda: lead_enquiries(db, ctx),  # --- #316 leads
    )


async def get_import_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    storage: ObjectStorage = Depends(get_object_storage),
    mapper: ColumnMapper = Depends(get_column_mapper),
) -> ImportService:
    settings = get_settings()
    audit, events = AuditRepository(db), EventRepository(db)
    numbering = await get_numbering_service(db, ctx)
    return ImportService(
        ctx,
        ImportRepository(db),
        ImportRowRepository(db),
        MasterDataLookupRepository(db),
        PartyService(
            ctx,
            PartyRepository(db),
            PartyAddressRepository(db),
            ContactRepository(db),
            audit,
            events,
        ),
        ProductService(
            ctx,
            ProductRepository(db),
            ProductDGRepository(db),
            audit,
            events,
            TimerRepository(db),
        ),
        audit,
        events,
        storage=storage,
        mapper=mapper,
        max_bytes=settings.import_max_bytes,
        max_rows=settings.import_max_rows,
        max_columns=settings.import_max_columns,
        permissions=current.permissions,
        opening=_opening_kit(db, ctx, current, numbering),
    )


# ---------------------------------------------------------------- payments (ADR 0043-0045)


def _amounts_visible(current: CurrentUser) -> bool:
    """Receivable amounts need finance access; others see statuses and ageing (ADR 0044)."""
    return Permission.FINANCE_READ in current.permissions


def _payment_parts(
    db: AsyncSession, ctx: TenantContext
) -> tuple[PaymentRepositories, PaymentLookups, ShipmentSignals]:
    repos = PaymentRepositories.on(db)
    coordinator = ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
    return repos, PaymentLookups.on(db), ShipmentSignals(coordinator, repos.invoices)


async def get_receivables_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ReceivablesService:
    repos, lookups, signals = _payment_parts(db, ctx)
    return ReceivablesService(
        ctx,
        repos,
        lookups,
        await get_numbering_service(db, ctx),
        amounts_visible=_amounts_visible(current),
        signals=signals,
    )


def get_realisation_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> RealisationService:
    repos, lookups, signals = _payment_parts(db, ctx)
    return RealisationService(
        ctx,
        repos,
        lookups,
        amounts_visible=_amounts_visible(current),
        signals=signals,
        shipping_bills=get_shipping_bills(db, ctx),
    )


def get_payment_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> PaymentService:
    repos, lookups, signals = _payment_parts(db, ctx)
    # Only finance users reach payment endpoints, so realisation amounts are visible here.
    realisation = RealisationService(
        ctx,
        repos,
        lookups,
        amounts_visible=True,
        signals=signals,
        shipping_bills=get_shipping_bills(db, ctx),
    )
    # --- #258 bank statements: an import also keeps the statement (built on first use)
    from app.api.deps.bank_statements import bank_statement_factory

    return PaymentService(
        ctx, repos, lookups, realisation, signals, statements=bank_statement_factory(db, ctx)
    )
    # --- end #258


def get_collections_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    approvals: ApprovalService = Depends(get_approval_service),
    current: CurrentUser = Depends(get_current_user),
) -> CollectionsService:
    repos, lookups, signals = _payment_parts(db, ctx)
    return CollectionsService(
        ctx, repos, lookups, approvals, signals, amounts_visible=_amounts_visible(current)
    )


async def get_invoice_lifecycle_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> InvoiceLifecycleService:
    """Drafts, finalising, cancelling, credit and debit notes (ADR 0102)."""
    repos, lookups, signals = _payment_parts(db, ctx)
    numbering = await get_numbering_service(db, ctx)
    receivables = ReceivablesService(
        ctx,
        repos,
        lookups,
        numbering,
        amounts_visible=_amounts_visible(current),
        signals=signals,
    )
    return InvoiceLifecycleService(ctx, repos, lookups, numbering, receivables, signals)


def get_ageing_report_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> AgeingReportService:
    repos, lookups, _ = _payment_parts(db, ctx)
    return AgeingReportService(ctx, repos, lookups, amounts_visible=_amounts_visible(current))


def get_shipping_bills(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> ShippingBillDirectory:
    """Customs declarations as the money module reads them (ADR 0104 §3): read-only, so the
    declarations service gets no track hook."""
    declarations = CustomsDeclarationService(
        ctx,
        CustomsDeclarationRepository(db),
        CustomsDeclarationLineRepository(db),
        CustomsDeclarationEventRepository(db),
        CustomsLookupRepository(db),
        AuditRepository(db),
        EventRepository(db),
    )
    return CustomsShippingBills(declarations, ShippingBillLookupRepository(db))


def get_remittance_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    shipping_bills: ShippingBillDirectory = Depends(get_shipping_bills),
) -> RemittanceService:
    repos, lookups, signals = _payment_parts(db, ctx)
    realisation = RealisationService(
        ctx, repos, lookups, amounts_visible=True, signals=signals, shipping_bills=shipping_bills
    )
    return RemittanceService(ctx, repos, lookups, realisation, shipping_bills)


def get_certificate_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> CertificateService:
    repos, lookups, signals = _payment_parts(db, ctx)
    realisation = RealisationService(
        ctx,
        repos,
        lookups,
        amounts_visible=True,
        signals=signals,
        shipping_bills=get_shipping_bills(db, ctx),
    )
    return CertificateService(ctx, repos, lookups, realisation)


def get_country_pack_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> CountryPackService:
    return CountryPackService(
        ctx,
        WorkspaceCountryPackRepository(db),
        TenantRepository(db),
        AuditRepository(db),
        EventRepository(db),
    )


async def get_incentive_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    approvals: ApprovalService = Depends(get_approval_service),
    features: AIFeatureService = Depends(get_ai_feature_service),
) -> IncentiveService:
    repos, lookups, signals = _payment_parts(db, ctx)
    return IncentiveService(
        ctx,
        repos,
        lookups,
        approvals,
        amounts_visible=_amounts_visible(current),
        signals=signals,
        draft_amendments=await features.enabled(AIFeature.COLLECTIONS),
        shipping_bills=get_shipping_bills(db, ctx),
        relief_ledger=get_relief_ledger(db, ctx),  # #297 relief ledgers (ADR 0376)
        precheck=_refund_precheck(db, ctx),  # --- #881
    )


# --- #881 pre-check blockers
def _refund_precheck(db: AsyncSession, ctx: TenantContext) -> RefundPrecheckSource:
    """The uploaded tax returns' check of a claim. Every IncentiveService that re-evaluates
    claims carries it, or the evaluation would drop a `tax_return_*` blocker. Its inner
    TaxReturnService has no `claims`, so there is no loop."""
    from app.repositories.tax_return import TaxReturnLineRepository, TaxReturnRepository
    from app.services.tax_returns.precheck import RefundPrecheck
    from app.services.tax_returns.service import TaxReturnService

    return RefundPrecheck(
        TaxReturnService(
            ctx,
            TaxReturnRepository(db),
            TaxReturnLineRepository(db),
            LegalEntityRepository(db),
            get_shipping_bills(db, ctx),
            AuditRepository(db),
            EventRepository(db),
        )
    )


# --- end #881


# ---------------------------------------------------------------- Smart inbox + Orders AI analysis


def get_product_index() -> ProductIndexService:
    return ProductIndexService(VectorRepository(get_vector_store()), get_embeddings())


def get_inbox_ai_service(
    ctx: TenantContext = Depends(get_tenant_context),
    sessions: SessionMaker = Depends(get_session_factory),
    storage: ObjectStorage = Depends(get_object_storage),
    router: ModelRouter = Depends(get_ai_router),
) -> InboxAIService:
    """Opens its own short transactions: no request transaction is held across a model call."""
    return InboxAIService(
        ctx,
        sessions,
        storage=storage,
        reader=ReplyDraftReader(router),
        approvals=approval_settings(),
    )


def get_requirement_analysis_service(
    sessions: SessionMaker = Depends(get_session_factory),
    storage: ObjectStorage = Depends(get_object_storage),
    router: ModelRouter = Depends(get_ai_router),
    products: ProductIndexService = Depends(get_product_index),
) -> RequirementAnalysisService:
    return RequirementAnalysisService(
        sessions,
        storage=storage,
        reader=RequirementExtractReader(router),
        products=products,
        approvals=approval_settings(),
    )


# ---------------------------------------------------------------- reference data (global, public)


async def get_reference_db(
    sessions: SessionMaker = Depends(get_session_factory),
) -> AsyncIterator[AsyncSession]:
    """A session with no tenant, for global reference data only (tenant tables return nothing)."""
    async with system_session(sessions) as session:
        yield session


def get_reference_service(db: AsyncSession = Depends(get_reference_db)) -> ReferenceService:
    return ReferenceService(
        ReferenceRepositories(
            countries=CountryRepository(db),
            currencies=CurrencyRepository(db),
            ports=PortRepository(db),
            incoterms=IncotermRepository(db),
            units=UnitRepository(db),
            package_types=PackageTypeRepository(db),
            container_types=ContainerTypeRepository(db),
            imdg_classes=ImdgClassRepository(db),
            hs=HsRepository(db),
            tariff=TariffRepository(db),
        )
    )


# ---------------------------------------------------------------- health


async def _ping_postgres() -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _ping_redis() -> None:
    await get_redis().ping()


def get_health_service() -> HealthService:
    settings = get_settings()
    return HealthService(
        {
            DependencyName.POSTGRES: _ping_postgres,
            DependencyName.REDIS: _ping_redis,
            DependencyName.VECTORS: get_vector_store().ping,
            DependencyName.STORAGE: get_storage().ping,
            # --- #89 ClamAV scanner (ADR 0431): clamd answers PING when VIRUS_SCANNER=clamav
            **virus_scanner_checks(),
        },
        cell_id=settings.cell_id,
        timeout_s=settings.readiness_timeout_s,
    )


# ---------------------------------------------------------------- glue between modules (ADR 0040-0042)


def get_shipment_from_order_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    numbering: NumberingService = Depends(get_numbering_service),
) -> ShipmentFromOrderService:
    repos = ShipmentRepositories.from_session(db)
    return ShipmentFromOrderService(
        ctx, _order_repositories(db), repos, ShipmentCoordinator(ctx, repos, numbering)
    )


async def get_operations_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    receivables: ReceivablesService = Depends(get_receivables_service),
) -> OperationsService:
    return OperationsService(
        ctx, OperationsRepository(db), TenantRepository(db), receivables=receivables
    )


def get_shipment_check_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    checks: CheckService = Depends(get_check_service),
    consistency: ConsistencyService = Depends(get_consistency_service),
) -> ShipmentCheckService:
    repos = ShipmentRepositories.from_session(db)
    return ShipmentCheckService(
        ctx,
        repos,
        ShipmentCoordinator(ctx, repos),
        DocumentRepositories.for_session(db),
        DiscrepancyRepository(db),
        checks,
        ApprovalService(ctx, ApprovalRepositories.on(db), settings=approval_settings()),
        consistency,
    )


# ---------------------------------------------------------------- customs (C4, ADR 0098)


def get_customs_job_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    documents: DocumentService = Depends(get_document_service),
    current: CurrentUser = Depends(get_current_user),
) -> CustomsJobService:
    return CustomsJobService(
        ctx,
        CustomsJobRepository(db),
        CustomsJobChargeRepository(db),
        CustomsChecklistRepository(db),
        CustomsDeclarationRepository(db),
        CustomsLookupRepository(db),
        documents,
        AuditRepository(db),
        EventRepository(db),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.CUSTOMS_JOB),
    )


def get_customs_declaration_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> CustomsDeclarationService:
    return CustomsDeclarationService(
        ctx,
        CustomsDeclarationRepository(db),
        CustomsDeclarationLineRepository(db),
        CustomsDeclarationEventRepository(db),
        CustomsLookupRepository(db),
        AuditRepository(db),
        EventRepository(db),
        shipment_facts=TrackSignals(
            ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
        ),
        export_control=_export_control_checks(db, ctx),  # --- #116 checks at filing
    )


# ---------------------------------------------------------------- bank submissions (C4, ADR 0100)


def get_bank_submission_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    numbering: NumberingService = Depends(get_numbering_service),
) -> BankSubmissionService:
    return BankSubmissionService(
        ctx,
        BankSubmissionRepository(db),
        BankSubmissionShipmentRepository(db),
        BankSubmissionDocumentRepository(db),
        BankDiscrepancyRepository(db),
        BankLookupRepository(db),
        LetterOfCreditRepository(db),
        LCTradeRepository(db),
        TimerRepository(db),
        AuditRepository(db),
        EventRepository(db),
        numbering=numbering,
        shipment_facts=TrackSignals(
            ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
        ),
    )


# ---------------------------------------------------------------- documents and messages (C3)


def get_document_record_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
    documents: DocumentService = Depends(get_document_service),
    files: FileService = Depends(get_file_service),
) -> DocumentRecordService:
    """Documents as records: attach to any subject, edit metadata, archive (ADR 0094)."""
    return DocumentRecordService(
        ctx,
        access,
        documents,
        files,
        DocumentRepositories.for_session(db),
        DocumentRecordRepository(db),
        ApprovalService(ctx, ApprovalRepositories.on(db), settings=approval_settings()),
        AuditRepository(db),
        EventRepository(db),
        shipment_facts=TrackSignals(
            ShipmentCoordinator(ctx, ShipmentRepositories.from_session(db))
        ),
    )


async def get_document_editor_service(
    db: AsyncSession = DB,
    repos: ComposeRepositories = Depends(get_compose_repositories),
    ctx: TenantContext = Depends(get_tenant_context),
    documents: DocumentService = Depends(get_document_service),
    checks: CheckService = Depends(get_check_service),
    approvals: ApprovalService = Depends(get_approval_service),
    numbering: NumberingService = Depends(get_numbering_service),
    pdf: PdfRenderer = Depends(get_pdf),
    storage: ObjectStorage = Depends(get_object_storage),
    current: CurrentUser = Depends(get_current_user),
) -> DocumentEditorService:
    """The document editor, finalise, revise, versions and diffs (ADR 0095); no AI assist."""
    settings = get_settings()
    return DocumentEditorService(
        ctx,
        repos,
        documents=documents,
        checks=checks,
        approvals=approvals,
        numbering=numbering,
        pdf=pdf,
        storage=storage,
        assist=None,
        settings=ComposeSettings(
            ai_assist_enabled=False,
            logo_max_bytes=settings.compose_logo_max_bytes,
            costs_visible=cost_documents_visible(current.policy),
        ),
    ).with_records(DocumentRecordRepository(db), DocumentDataOverrideRepository(db))


def get_message_template_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
) -> MessageTemplateService:
    return MessageTemplateService(
        ctx,
        access,
        MessageTemplateRepository(db),
        MergeRepository(db),
        TenantRepository(db),
        MemberDirectory(db),
        AuditRepository(db),
        EventRepository(db),
    )


def get_message_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    access: SubjectAccess = Depends(get_subject_access),
    templates: MessageTemplateService = Depends(get_message_template_service),
) -> MessageService:
    """Messages from any record and the communication log (ADR 0096)."""
    return MessageService(
        ctx,
        current,
        access,
        ApprovalService(ctx, ApprovalRepositories.on(db), settings=approval_settings()),
        templates,
        OutboundMessageRepository(db),
        PartyRepository(db),
        ContactRepository(db),
        DocumentRepositories.for_session(db).documents,
        AuditRepository(db),
        EventRepository(db),
    )


def get_shipping_instructions_service(
    db: AsyncSession = DB,
    messages: MessageService = Depends(get_message_service),
) -> ShippingInstructionsService:
    return ShippingInstructionsService(
        ShipmentRepositories.from_session(db),
        DocumentRepositories.for_session(db).documents,
        ContactRepository(db),
        messages,
    )


def get_inbox_actions_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    access: SubjectAccess = Depends(get_subject_access),
    storage: ObjectStorage = Depends(get_object_storage),
    sender: MessageService = Depends(get_message_service),
    documents: DocumentRecordService = Depends(get_document_record_service),
) -> InboxActionsService:
    """The inbox by hand: assign/archive/read, replies, saving attachments (ADR 0097)."""
    return InboxActionsService(
        ctx,
        access,
        MessageThreadRepository(db),
        MessageRepository(db),
        MessageAttachmentRepository(db),
        OutboundMessageRepository(db),
        IntakeLookupRepository(db),
        MemberDirectory(db),
        storage,
        AuditRepository(db),
        EventRepository(db),
        sender=sender,
        documents=documents,
    )


# ---------------------------------------------------------------- money gaps (ADR 0121-0123)


def get_advance_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    payments: PaymentService = Depends(get_payment_service),
) -> AdvanceService:
    """Advances against orders (ADR 0121): writes need finance, reads hide amounts otherwise."""
    repos, lookups, _ = _payment_parts(db, ctx)
    return AdvanceService(ctx, repos, lookups, payments, amounts_visible=_amounts_visible(current))


def get_statement_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> StatementService:
    return StatementService(ctx, StatementRepository(db), PaymentLookups.on(db))


def get_realised_fx_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> RealisedFxService:
    repos, lookups, _ = _payment_parts(db, ctx)
    return RealisedFxService(ctx, repos, lookups, repos.realised_fx)


async def get_outgoing_payment_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> OutgoingPaymentService:
    """Payments out (ADR 0122): what we pay suppliers is a cost (ADR 0025)."""
    return OutgoingPaymentService(
        ctx,
        OutgoingPaymentRepository(db),
        PurchaseOrderRepository(db),
        PaymentLookups.on(db),
        await get_numbering_service(db, ctx),
        costs_visible=payables_visible(current.policy, SensitiveResource.OUTGOING_PAYMENT),
    )


def get_owner_dashboard_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> OwnerDashboardService:
    repos, lookups, _ = _payment_parts(db, ctx)
    return OwnerDashboardService(
        ctx,
        DashboardRepository(db),
        repos,
        lookups,
        amounts_visible=_amounts_visible(current),
        alerts=AlertFeedService(ctx, db, current),
        # --- #661 money at risk
        money_at_risk=_money_at_risk_service(db, ctx, current, repos),
        # --- #866 owed by the government
        government=_government_owed_service(db, ctx),
    )


# --- #661 money at risk
if TYPE_CHECKING:
    from app.services.money_at_risk import MoneyAtRiskService


def _money_at_risk_service(
    db: AsyncSession, ctx: TenantContext, current: CurrentUser, repos: PaymentRepositories
) -> MoneyAtRiskService:
    from app.services.money_at_risk import MoneyAtRiskService

    return MoneyAtRiskService(
        ctx,
        db,
        repos,
        permissions=current.permissions,
        policy=current.policy,
        user_id=current.user_id,
    )


# --- end #661


# --- #866 owed by the government
def _government_owed_service(db: AsyncSession, ctx: TenantContext) -> GovernmentOwedService:
    from app.repositories.government_owed import GovernmentOwedRepository
    from app.services.money_at_risk.government import GovernmentOwedService

    return GovernmentOwedService(ctx, GovernmentOwedRepository(db), TenantRepository(db))


if TYPE_CHECKING:
    from app.services.money_at_risk.government import GovernmentOwedService
# --- end #866


# ---------------------------------------------------------------- sell extras (ADRs 0136-0138)


async def get_sample_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
    quotations: QuotationService = Depends(get_quotation_service),
) -> SampleService:
    """Converting an approved sample drafts a quotation through the quotation service."""
    return SampleService(
        ctx,
        SampleRepositories(
            samples=SampleRepository(db),
            lines=SampleLineRepository(db),
            lookups=SampleLookupRepository(db),
            orders=OrderLookupRepository(db),
            timers=TimerRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
        ),
        await get_numbering_service(db, ctx),
        costs_visible=field_visible(current.policy, FieldClass.COST, SensitiveResource.SAMPLE),
        permissions=current.permissions,
        quotations=quotations,
    )


def get_buyer_po_reader(router: ModelRouter = Depends(get_model_router)) -> BuyerPoReader:
    return BuyerPoReader(router)


async def get_buyer_po_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    orders: SalesOrderService = Depends(get_sales_order_service),
    reader: BuyerPoReader = Depends(get_buyer_po_reader),
) -> BuyerPoService:
    """Planned documents come from the rule-pack engine through the sales-order service."""
    return BuyerPoService(
        ctx,
        BuyerPoRepositories(
            pos=BuyerPoRepository(db),
            lines=BuyerPoLineRepository(db),
            differences=BuyerPoDifferenceRepository(db),
            lookups=BuyerPoLookupRepository(db),
            sales_orders=SalesOrderRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
        ),
        planned=RulePackDocuments(orders),
        reader=reader,
    )


async def get_lc_terms_sheet_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    compose: ComposeService = Depends(get_compose_service),
    orders: SalesOrderService = Depends(get_sales_order_service),
) -> LcTermsSheetService:
    """The terms sheet is generated through compose; its documents come from the rule packs."""
    return LcTermsSheetService(
        ctx,
        LcTermsRepositories(
            sheets=LcTermsSheetRepository(db),
            lookups=LcTermsLookupRepository(db),
            sales_orders=SalesOrderRepository(db),
            sales_order_lines=SalesOrderLineRepository(db),
            queries=SalesQueryRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
        ),
        await get_numbering_service(db, ctx),
        drafter=compose,
        planned=RulePackDocuments(orders),
    )


# ---------------------------------------------------------------- product quality (ADRs 0133-0135)


def _product_records(db: AsyncSession, ctx: TenantContext) -> ProductRecords:
    return ProductRecords(ctx, ProductRepository(db), AuditRepository(db), EventRepository(db))


def get_product_spec_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ProductSpecService:
    return ProductSpecService(
        _product_records(db, ctx), QualityRepositories.on(db), permissions=current.permissions
    )


def get_product_certificate_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ProductCertificateService:
    return ProductCertificateService(
        _product_records(db, ctx),
        QualityRepositories.on(db),
        TimerRepository(db),
        TenantRepository(db),
        permissions=current.permissions,
    )


def get_product_supplier_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> ProductSupplierService:
    return ProductSupplierService(
        _product_records(db, ctx),
        QualityRepositories.on(db),
        ProductUnitRepository(db),
        CatalogReferenceRepository(db),
        costs_visible=field_visible(
            current.policy, FieldClass.COST, SensitiveResource.PRODUCT_SUPPLIER
        ),
        permissions=current.permissions,
        suppliers_visible=field_visible(
            current.policy, FieldClass.SUPPLIER, SensitiveResource.PRODUCT_SUPPLIER
        ),
    )


async def get_inspection_service(
    db: AsyncSession = DB, ctx: TenantContext = Depends(get_tenant_context)
) -> InspectionService:
    return InspectionService(
        ctx,
        QualityRepositories.on(db),
        await get_numbering_service(db, ctx),
        AuditRepository(db),
        EventRepository(db),
    )


def get_coa_reader(router: ModelRouter = Depends(get_model_router)) -> CoaReader:
    return CoaReader(router)


def get_supplier_coa_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    inspections: InspectionService = Depends(get_inspection_service),
    reader: CoaReader = Depends(get_coa_reader),
) -> SupplierCoaService:
    return SupplierCoaService(
        ctx,
        inspections,
        QualityRepositories.on(db),
        DocumentRepositories.for_session(db),
        reader,
    )


# Defined by later modules; called at run time only (#799).
from app.api.deps.export_control_checks import (  # noqa: E402
    _export_control_checks,
    _export_control_confirm_guard,
)
from app.api.deps.import_lc import _lc_application_applier  # noqa: E402
from app.api.deps.import_lc_presentations import _lc_discrepancy_applier  # noqa: E402
from app.api.deps.leads import lead_enquiries  # noqa: E402
from app.api.deps.relief_ledgers import get_relief_ledger  # noqa: E402
from app.api.deps.report_schedules import _report_schedule_applier  # noqa: E402
