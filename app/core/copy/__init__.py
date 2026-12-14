"""Every display string the API returns (product voice: see `base.py`).

New features put their strings in their own module, `app/core/copy/<feature>.py`, and import them
from there (`from app.core.copy.<feature> import X`). This file only re-exports the names that
existed when copy.py was split (#799); the list is frozen (`tests/scripts/registry_frozen.json`):
never add to it."""

# ruff: noqa: I001 - the modules run in the old file's order.

from __future__ import annotations

from app.core.localization import localize_groups as localize_groups
from typing import Final as Final

from app.core.copy.base import (
    ACCESS as ACCESS,
    ACTION_LABELS as ACTION_LABELS,
    ACTIVITY as ACTIVITY,
    ACTIVITY_FALLBACK as ACTIVITY_FALLBACK,
    ADVANCE_STATUS_LABELS as ADVANCE_STATUS_LABELS,
    AI_FEATURE_DESCRIPTIONS as AI_FEATURE_DESCRIPTIONS,
    AI_FEATURE_ERRORS as AI_FEATURE_ERRORS,
    AI_FEATURE_MANUAL as AI_FEATURE_MANUAL,
    AI_FEATURE_NAMES as AI_FEATURE_NAMES,
    AI_FEATURE_REASONS as AI_FEATURE_REASONS,
    AI_MODE_LABELS as AI_MODE_LABELS,
    AI_USAGE as AI_USAGE,
    AI_USAGE_BEHAVIOUR_LABELS as AI_USAGE_BEHAVIOUR_LABELS,
    AI_USAGE_METER_DESCRIPTIONS as AI_USAGE_METER_DESCRIPTIONS,
    AI_USAGE_METER_NAMES as AI_USAGE_METER_NAMES,
    AI_USAGE_STATUS_LABELS as AI_USAGE_STATUS_LABELS,
    AI_USAGE_UNITS as AI_USAGE_UNITS,
    ALERTS as ALERTS,
    ALERT_SEVERITY_LABELS as ALERT_SEVERITY_LABELS,
    APPROVAL_ERRORS as APPROVAL_ERRORS,
    APPROVAL_REASONING as APPROVAL_REASONING,
    APPROVAL_STATUS_LABELS as APPROVAL_STATUS_LABELS,
    ARCHIVE as ARCHIVE,
    AUTOMATION_NAMES as AUTOMATION_NAMES,
    BANK as BANK,
    BANK_ROUTE_LABELS as BANK_ROUTE_LABELS,
    BANK_STATUS_LABELS as BANK_STATUS_LABELS,
    BANK_SUBMISSIONS as BANK_SUBMISSIONS,
    BUCKET_LABELS as BUCKET_LABELS,
    BUYER_IMPACT_LABELS as BUYER_IMPACT_LABELS,
    BUYER_PO as BUYER_PO,
    BUYER_PO_DECISION_LABELS as BUYER_PO_DECISION_LABELS,
    BUYER_PO_DIFFERENCES as BUYER_PO_DIFFERENCES,
    BUYER_RULES as BUYER_RULES,
    BUYER_UPDATES as BUYER_UPDATES,
    BUYING as BUYING,
    CALENDAR_LABELS as CALENDAR_LABELS,
    CERTIFICATE_MATCH_LABELS as CERTIFICATE_MATCH_LABELS,
    CERTIFICATE_MATCH_NOTES as CERTIFICATE_MATCH_NOTES,
    CERTIFICATE_STATUS_LABELS as CERTIFICATE_STATUS_LABELS,
    CERTIFICATE_TYPE_LABELS as CERTIFICATE_TYPE_LABELS,
    CHECKS as CHECKS,
    CHECK_WORKFLOW as CHECK_WORKFLOW,
    COMMENTS as COMMENTS,
    COMPANY as COMPANY,
    COMPOSE as COMPOSE,
    CONSISTENCY as CONSISTENCY,
    CORRECTIONS as CORRECTIONS,
    COSTING as COSTING,
    COSTING_REF as COSTING_REF,
    COST_ELEMENT_LABELS as COST_ELEMENT_LABELS,
    CREDIT as CREDIT,
    CREDIT_HOLD_LABELS as CREDIT_HOLD_LABELS,
    CREDIT_SOURCE_LABELS as CREDIT_SOURCE_LABELS,
    CUSTOMS as CUSTOMS,
    CUSTOMS_ISSUES as CUSTOMS_ISSUES,
    CUTOFF_LABELS as CUTOFF_LABELS,
    DASHBOARD_PERIOD_LABELS as DASHBOARD_PERIOD_LABELS,
    DATA_RIGHTS as DATA_RIGHTS,
    DEADLINE_LABELS as DEADLINE_LABELS,
    DESK_ACTIVITY as DESK_ACTIVITY,
    DESK_CASE_STATUS_LABELS as DESK_CASE_STATUS_LABELS,
    DESK_ERRORS as DESK_ERRORS,
    DESK_NAMES as DESK_NAMES,
    DESK_OUTCOME_LABELS as DESK_OUTCOME_LABELS,
    DESK_PROVENANCE_LABELS as DESK_PROVENANCE_LABELS,
    DESK_REASONS as DESK_REASONS,
    DESK_TRIGGER_LABELS as DESK_TRIGGER_LABELS,
    DESK_TURN_STATUS_LABELS as DESK_TURN_STATUS_LABELS,
    DISCREPANCY_RESOLUTION_LABELS as DISCREPANCY_RESOLUTION_LABELS,
    DOCUMENTS as DOCUMENTS,
    DOCUMENT_RECORDS as DOCUMENT_RECORDS,
    DOCUMENT_TYPES as DOCUMENT_TYPES,
    ENTITIES as ENTITIES,
    EVENT_AUTOMATIONS as EVENT_AUTOMATIONS,
    EVENT_LINES as EVENT_LINES,
    EXCEPTION_SUMMARIES as EXCEPTION_SUMMARIES,
    EXECUTION as EXECUTION,
    EXPIRY_STATE_LABELS as EXPIRY_STATE_LABELS,
    EXPIRY_WHEN as EXPIRY_WHEN,
    EXPORTS as EXPORTS,
    EXPORT_COLUMNS as EXPORT_COLUMNS,
    EXPORT_POLICY_LABELS as EXPORT_POLICY_LABELS,
    EXPORT_RESOURCE_LABELS as EXPORT_RESOURCE_LABELS,
    EXPOSURE_STATUS_LABELS as EXPOSURE_STATUS_LABELS,
    EXTRACTION as EXTRACTION,
    FEFO_SKIP_LABELS as FEFO_SKIP_LABELS,
    FIELD_CLASS_LABELS as FIELD_CLASS_LABELS,
    FIELD_GROUPS as FIELD_GROUPS,
    FIELD_LABELS as FIELD_LABELS,
    FILES as FILES,
    FOLLOW_UPS as FOLLOW_UPS,
    FOLLOW_UP_MESSAGES as FOLLOW_UP_MESSAGES,
    FOLLOW_UP_STATUS_LABELS as FOLLOW_UP_STATUS_LABELS,
    FOLLOW_UP_STEP_LABELS as FOLLOW_UP_STEP_LABELS,
    FREIGHT as FREIGHT,
    FREIGHT_REASONS as FREIGHT_REASONS,
    FX_BASIS_LABELS as FX_BASIS_LABELS,
    HEALTH as HEALTH,
    HISTORY_FIELD_LABELS as HISTORY_FIELD_LABELS,
    IMPORTS as IMPORTS,
    IMPORT_DUPLICATE_REASONS as IMPORT_DUPLICATE_REASONS,
    IMPORT_FIELD_LABELS as IMPORT_FIELD_LABELS,
    IMPORT_FIELD_NOTES as IMPORT_FIELD_NOTES,
    IMPORT_KIND_LABELS as IMPORT_KIND_LABELS,
    IMPORT_ROW_ERRORS as IMPORT_ROW_ERRORS,
    IMPORT_TEMPLATES as IMPORT_TEMPLATES,
    IMPORT_TEMPLATE_INTROS as IMPORT_TEMPLATE_INTROS,
    INBOX as INBOX,
    INBOX_ACTIONS as INBOX_ACTIONS,
    INCENTIVE_RATE_STATUS as INCENTIVE_RATE_STATUS,
    INCENTIVE_STATUS_LABELS as INCENTIVE_STATUS_LABELS,
    INSPECTION_OUTCOME_LABELS as INSPECTION_OUTCOME_LABELS,
    INSPECTION_STATUS_LABELS as INSPECTION_STATUS_LABELS,
    INTAKE as INTAKE,
    INTAKE_TEMPLATES as INTAKE_TEMPLATES,
    INTEGRATIONS as INTEGRATIONS,
    INTENT_LABELS as INTENT_LABELS,
    INTERACTIONS as INTERACTIONS,
    INTERACTION_KIND_LABELS as INTERACTION_KIND_LABELS,
    INVOICE_NOTE_KIND_LABELS as INVOICE_NOTE_KIND_LABELS,
    INVOICE_NOTE_STATUS_LABELS as INVOICE_NOTE_STATUS_LABELS,
    INVOICE_STATUS_LABELS as INVOICE_STATUS_LABELS,
    KYC as KYC,
    KYC_KIND_LABELS as KYC_KIND_LABELS,
    KYC_STATUS_LABELS as KYC_STATUS_LABELS,
    LABELS as LABELS,
    LC_LIFECYCLE as LC_LIFECYCLE,
    LC_SCRUTINY_FLAGS as LC_SCRUTINY_FLAGS,
    LC_STATUS_LABELS as LC_STATUS_LABELS,
    LC_TERMS as LC_TERMS,
    LC_TERMS_DEVIATIONS as LC_TERMS_DEVIATIONS,
    LC_TERMS_FIELD_LABELS as LC_TERMS_FIELD_LABELS,
    LEGALISATION_LABELS as LEGALISATION_LABELS,
    LETTERS_OF_CREDIT as LETTERS_OF_CREDIT,
    LEVEL_LABELS as LEVEL_LABELS,
    LEVEL_SUGGESTIONS as LEVEL_SUGGESTIONS,
    LINK_SIGNALS as LINK_SIGNALS,
    LOCATIONS as LOCATIONS,
    LOCATION_KIND_LABELS as LOCATION_KIND_LABELS,
    LOT_STATUS_LABELS as LOT_STATUS_LABELS,
    MARGIN_APPROVAL_LABELS as MARGIN_APPROVAL_LABELS,
    MATCHED_ON_LABELS as MATCHED_ON_LABELS,
    MATCH_ISSUE_LABELS as MATCH_ISSUE_LABELS,
    MATCH_KIND_LABELS as MATCH_KIND_LABELS,
    MATCH_REASONS as MATCH_REASONS,
    MATCH_STATUS_LABELS as MATCH_STATUS_LABELS,
    MEMORY as MEMORY,
    MERGE_MOVE_LABELS as MERGE_MOVE_LABELS,
    MESSAGES as MESSAGES,
    MESSAGE_PURPOSE_LABELS as MESSAGE_PURPOSE_LABELS,
    MESSAGE_STATUS_LABELS as MESSAGE_STATUS_LABELS,
    MESSAGE_TEMPLATES as MESSAGE_TEMPLATES,
    MILESTONE_LABELS as MILESTONE_LABELS,
    MONEY as MONEY,
    MONEY_LABELS as MONEY_LABELS,
    MOVEMENT_LABELS as MOVEMENT_LABELS,
    NOTIFICATIONS as NOTIFICATIONS,
    NOTIFICATION_ACTOR_FALLBACK as NOTIFICATION_ACTOR_FALLBACK,
    NOTIFICATION_AI_ACTOR as NOTIFICATION_AI_ACTOR,
    NOTIFICATION_KIND_LABELS as NOTIFICATION_KIND_LABELS,
    NOTIFICATION_TEXT as NOTIFICATION_TEXT,
    ONBOARDING_STEPS as ONBOARDING_STEPS,
    ONBOARDING_STEP_HINTS as ONBOARDING_STEP_HINTS,
    OPENING_BALANCES as OPENING_BALANCES,
    OPENING_STATE_CONFLICTS as OPENING_STATE_CONFLICTS,
    OPERATIONS as OPERATIONS,
    ORDERS as ORDERS,
    ORDER_STATUS_LABELS as ORDER_STATUS_LABELS,
    OUTBOX_ERRORS as OUTBOX_ERRORS,
    OUTBOX_KIND_LABELS as OUTBOX_KIND_LABELS,
    OUTGOING_PAYMENT_KIND_LABELS as OUTGOING_PAYMENT_KIND_LABELS,
    OUTGOING_PAYMENT_METHOD_LABELS as OUTGOING_PAYMENT_METHOD_LABELS,
    OUTGOING_PAYMENT_STATUS_LABELS as OUTGOING_PAYMENT_STATUS_LABELS,
    PACKING_CHECKS as PACKING_CHECKS,
    PACK_CAPABILITY_LABELS as PACK_CAPABILITY_LABELS,
    PACK_DEPTH_LABELS as PACK_DEPTH_LABELS,
    PARTY_MERGE as PARTY_MERGE,
    PATTERN_LABELS as PATTERN_LABELS,
    PAYMENTS as PAYMENTS,
    PAYMENT_ADVICE as PAYMENT_ADVICE,
    PAYMENT_EVENTS as PAYMENT_EVENTS,
    PAYMENT_STATUS_LABELS as PAYMENT_STATUS_LABELS,
    PAYMENT_TERMS as PAYMENT_TERMS,
    PERMISSION_LABELS as PERMISSION_LABELS,
    PHASE_LABELS as PHASE_LABELS,
    PIPELINE_LABELS as PIPELINE_LABELS,
    PLATFORM_ACCESS as PLATFORM_ACCESS,
    PRICE_CANDIDATE_LABELS as PRICE_CANDIDATE_LABELS,
    PRICE_LISTS as PRICE_LISTS,
    PRICE_LIST_STATUS_LABELS as PRICE_LIST_STATUS_LABELS,
    PRICE_SCOPE_LABELS as PRICE_SCOPE_LABELS,
    PRICING as PRICING,
    PROCEEDS_SOURCE_LABELS as PROCEEDS_SOURCE_LABELS,
    PRODUCT_CATALOG as PRODUCT_CATALOG,
    PRODUCT_CERTIFICATE_STATUS_LABELS as PRODUCT_CERTIFICATE_STATUS_LABELS,
    PRODUCT_GROUP_LABELS as PRODUCT_GROUP_LABELS,
    PURSER as PURSER,
    PURSER_NOT_AVAILABLE as PURSER_NOT_AVAILABLE,
    PURSER_STOPPED as PURSER_STOPPED,
    PURSER_TOOL_LABELS as PURSER_TOOL_LABELS,
    QUALITY as QUALITY,
    REALISATION_STATUS_LABELS as REALISATION_STATUS_LABELS,
    REALISED_FX_KIND_LABELS as REALISED_FX_KIND_LABELS,
    REALISED_FX_STATUS_LABELS as REALISED_FX_STATUS_LABELS,
    RECEIPT_STATUS_LABELS as RECEIPT_STATUS_LABELS,
    RECIPIENT_CLASS_LABELS as RECIPIENT_CLASS_LABELS,
    RECORDS as RECORDS,
    RECORD_EVENT_LINES as RECORD_EVENT_LINES,
    RECOVERY_DETAILS as RECOVERY_DETAILS,
    RECOVERY_MESSAGES as RECOVERY_MESSAGES,
    RECOVERY_OPTIONS as RECOVERY_OPTIONS,
    RECOVERY_TASKS as RECOVERY_TASKS,
    REFERENCE as REFERENCE,
    RELIEF_STATUS_LABELS as RELIEF_STATUS_LABELS,
    REMINDERS as REMINDERS,
    REMINDER_STATE_LABELS as REMINDER_STATE_LABELS,
    REMINDER_TEMPLATES as REMINDER_TEMPLATES,
    REMINDER_TONE_LABELS as REMINDER_TONE_LABELS,
    REMITTANCE_STATUS_LABELS as REMITTANCE_STATUS_LABELS,
    REPORTS as REPORTS,
    REPORT_COLUMNS as REPORT_COLUMNS,
    REPORT_DESCRIPTIONS as REPORT_DESCRIPTIONS,
    REPORT_FILTERS as REPORT_FILTERS,
    REPORT_GROUPS as REPORT_GROUPS,
    REPORT_OPTIONS as REPORT_OPTIONS,
    REPORT_TITLES as REPORT_TITLES,
    REQUIRED_DOC_STATUS_LABELS as REQUIRED_DOC_STATUS_LABELS,
    REQUIREMENT_FIELD_QUESTIONS as REQUIREMENT_FIELD_QUESTIONS,
    RESPONSE_LABELS as RESPONSE_LABELS,
    RESULT_OUTCOME_LABELS as RESULT_OUTCOME_LABELS,
    RESULT_REASONS as RESULT_REASONS,
    RISK as RISK,
    RISK_LABELS as RISK_LABELS,
    RISK_REASONS as RISK_REASONS,
    ROLE_DESCRIPTIONS as ROLE_DESCRIPTIONS,
    ROLE_LABELS as ROLE_LABELS,
    ROLLOVER as ROLLOVER,
    ROUTE_REASON_LABELS as ROUTE_REASON_LABELS,
    RULES as RULES,
    RULE_PACKS as RULE_PACKS,
    SALES as SALES,
    SAMPLES as SAMPLES,
    SAMPLE_STATUS_LABELS as SAMPLE_STATUS_LABELS,
    SCAN_FINDING_LABELS as SCAN_FINDING_LABELS,
    SCREENING as SCREENING,
    SEARCH as SEARCH,
    SECURITY as SECURITY,
    SENSITIVE_RESOURCE_LABELS as SENSITIVE_RESOURCE_LABELS,
    SETUP as SETUP,
    SHADOW as SHADOW,
    SHADOW_JOB_DESCRIPTIONS as SHADOW_JOB_DESCRIPTIONS,
    SHADOW_JOB_NAMES as SHADOW_JOB_NAMES,
    SHADOW_VERDICT_LABELS as SHADOW_VERDICT_LABELS,
    SHIPMENT as SHIPMENT,
    SHIPMENT_DOCUMENT_EVENTS as SHIPMENT_DOCUMENT_EVENTS,
    SHIPMENT_EVENTS as SHIPMENT_EVENTS,
    SHIPMENT_STATUS_ALERTS as SHIPMENT_STATUS_ALERTS,
    SHIPMENT_STATUS_ALERT_REASON as SHIPMENT_STATUS_ALERT_REASON,
    SHIPPING_INSTRUCTIONS as SHIPPING_INSTRUCTIONS,
    SKILLS as SKILLS,
    SOURCE_LABELS as SOURCE_LABELS,
    SPEC_STATUS_LABELS as SPEC_STATUS_LABELS,
    STATEMENT_LINE_LABELS as STATEMENT_LINE_LABELS,
    SUBJECT_LABELS as SUBJECT_LABELS,
    SUPPLIER_APPROVAL_LABELS as SUPPLIER_APPROVAL_LABELS,
    TALLY as TALLY,
    TALLY_MAPPING_LABELS as TALLY_MAPPING_LABELS,
    TALLY_NARRATIONS as TALLY_NARRATIONS,
    TALLY_SYNC_ERRORS as TALLY_SYNC_ERRORS,
    TALLY_SYNC_KIND_LABELS as TALLY_SYNC_KIND_LABELS,
    TALLY_SYNC_STATUS_LABELS as TALLY_SYNC_STATUS_LABELS,
    TASKS as TASKS,
    TASK_PRIORITY_LABELS as TASK_PRIORITY_LABELS,
    TASK_STATUS_LABELS as TASK_STATUS_LABELS,
    TERM_DEVIATIONS as TERM_DEVIATIONS,
    TIMER_KIND_LABELS as TIMER_KIND_LABELS,
    TRACKING as TRACKING,
    TRACKING_ALERTS as TRACKING_ALERTS,
    TRACKING_ALERT_DETAILS as TRACKING_ALERT_DETAILS,
    TRACKING_EVENT_LABELS as TRACKING_EVENT_LABELS,
    TRACKING_REASONING as TRACKING_REASONING,
    TRACKING_STATUS_LABELS as TRACKING_STATUS_LABELS,
    TRACK_LABELS as TRACK_LABELS,
    TRACK_SOURCE_LABELS as TRACK_SOURCE_LABELS,
    TRACK_STATE_LABELS as TRACK_STATE_LABELS,
    TRANSPORT_DOCUMENT_STATUS_LABELS as TRANSPORT_DOCUMENT_STATUS_LABELS,
    VALIDATION_MESSAGES as VALIDATION_MESSAGES,
    VENDOR_BILL_STATUS_LABELS as VENDOR_BILL_STATUS_LABELS,
    WEBHOOK_DISABLED_DETAIL as WEBHOOK_DISABLED_DETAIL,
    WEBHOOK_EVENT_LABELS as WEBHOOK_EVENT_LABELS,
    WEBHOOK_INTEGRATION_NAME as WEBHOOK_INTEGRATION_NAME,
    WEBHOOK_SUMMARY as WEBHOOK_SUMMARY,
    _Blank as _Blank,
    _REQUIREMENT_LABELS as _REQUIREMENT_LABELS,
    all_strings as all_strings,
    event_line as event_line,
    guard_failed as guard_failed,
    illegal_transition as illegal_transition,
    requirement_label as requirement_label,
    track_state_label as track_state_label,
    validation_message as validation_message,
)
from app.core.copy.fx_contracts import (
    FX_CONTRACTS as FX_CONTRACTS,
    FX_CONTRACT_EVENTS as FX_CONTRACT_EVENTS,
    FX_CONTRACT_STATUS_LABELS as FX_CONTRACT_STATUS_LABELS,
)
from app.core.copy.autonomy_gates import (
    AUTONOMY_GATE_ERRORS as AUTONOMY_GATE_ERRORS,
)
from app.core.copy import skip_imported  # noqa: F401 - runs the block
from app.core.copy import invoice_tax_treatment_and_e_invoice_refe  # noqa: F401 - runs the block
from app.core.copy.e_invoicing_scopes import (
    E_INVOICING as E_INVOICING,
)
from app.core.copy.trade_flow import (
    TRADE_FLOW as TRADE_FLOW,
)
from app.core.copy.master_lists import (
    MASTER_LISTS as MASTER_LISTS,
    MASTER_LIST_KIND_LABELS as MASTER_LIST_KIND_LABELS,
)
from app.core.copy.insurance_policies import (
    INSURANCE_POLICIES as INSURANCE_POLICIES,
    INSURANCE_POLICY_EVENTS as INSURANCE_POLICY_EVENTS,
)
from app.core.copy.buyer_variants import (
    TEMPLATE_BUYER_VARIANTS as TEMPLATE_BUYER_VARIANTS,
)
from app.core.copy import getting_started  # noqa: F401 - runs the block
from app.core.copy.support_requests import (
    SUPPORT as SUPPORT,
)
from app.core.copy.destination_requirements import (
    DESTINATION_REQUIREMENTS as DESTINATION_REQUIREMENTS,
)
from app.core.copy.service_bills import (
    BUYING_SERVICE as BUYING_SERVICE,
    COST_CATEGORY_LABELS as COST_CATEGORY_LABELS,
    VENDOR_BILL_KIND_LABELS as VENDOR_BILL_KIND_LABELS,
)
from app.core.copy.relief_ledgers import (
    LICENCES as LICENCES,
    LICENCE_EVENTS as LICENCE_EVENTS,
    LICENCE_STATUS_LABELS as LICENCE_STATUS_LABELS,
)
from app.core.copy.scrips import (
    SCRIPS as SCRIPS,
    SCRIP_EVENTS as SCRIP_EVENTS,
    SCRIP_MOVEMENT_LABELS as SCRIP_MOVEMENT_LABELS,
    SCRIP_STATUS_LABELS as SCRIP_STATUS_LABELS,
)
from app.core.copy.realisation_requests import (
    REALISATION_REQUESTS as REALISATION_REQUESTS,
    REALISATION_REQUEST_EVENTS as REALISATION_REQUEST_EVENTS,
    REALISATION_REQUEST_KIND_LABELS as REALISATION_REQUEST_KIND_LABELS,
    REALISATION_REQUEST_STATUS_LABELS as REALISATION_REQUEST_STATUS_LABELS,
)
from app.core.copy.claims import (
    CLAIMS as CLAIMS,
    CLAIM_DIRECTION_LABELS as CLAIM_DIRECTION_LABELS,
    CLAIM_EVENTS as CLAIM_EVENTS,
    CLAIM_FIELD_LABELS as CLAIM_FIELD_LABELS,
    CLAIM_KIND_LABELS as CLAIM_KIND_LABELS,
    CLAIM_STATUS_LABELS as CLAIM_STATUS_LABELS,
)
from app.core.copy.playbooks import (
    PLAYBOOKS as PLAYBOOKS,
    PLAYBOOK_EVENTS as PLAYBOOK_EVENTS,
)
from app.core.copy.dashboards import (
    DASHBOARDS as DASHBOARDS,
)
from app.core.copy import interactions  # noqa: F401 - runs the block
from app.core.copy import application_level_external_invitations  # noqa: F401 - runs the block
from app.core.copy.ai_runs_api import (
    AI_RUN_DESK_LABELS as AI_RUN_DESK_LABELS,
    AI_RUN_DESK_SUMMARY as AI_RUN_DESK_SUMMARY,
    AI_RUN_ERRORS as AI_RUN_ERRORS,
    AI_RUN_FALLBACK_SUMMARY as AI_RUN_FALLBACK_SUMMARY,
    AI_RUN_TASK_SUMMARIES as AI_RUN_TASK_SUMMARIES,
)
from app.core.copy.deadlines_calendar import (
    CALENDAR as CALENDAR,
)
from app.core.copy.compliance_calendar import (
    COMPLIANCE as COMPLIANCE,
)
from app.core.copy import duplicate_shipment  # noqa: F401 - runs the block
from app.core.copy import access_requests  # noqa: F401 - runs the block
from app.core.copy import review_a_shadow_mode_sample  # noqa: F401 - runs the block
from app.core.copy.inland_trips import (
    TRIPS as TRIPS,
)
from app.core.copy import outgoing_payments_settle_supplier_bills  # noqa: F401 - runs the block
from app.core.copy.accounting_sync import (
    ACCOUNTING as ACCOUNTING,
    ACCOUNTING_ACCOUNT_LABELS as ACCOUNTING_ACCOUNT_LABELS,
    ACCOUNTING_EVENTS as ACCOUNTING_EVENTS,
    ACCOUNTING_ITEM_LABELS as ACCOUNTING_ITEM_LABELS,
    ACCOUNTING_PROVIDER_LABELS as ACCOUNTING_PROVIDER_LABELS,
    ACCOUNTING_RECORD_LABELS as ACCOUNTING_RECORD_LABELS,
    ACCOUNTING_SYNC_ERRORS as ACCOUNTING_SYNC_ERRORS,
)
from app.core.copy.commissions import (
    COMMISSIONS as COMMISSIONS,
    COMMISSION_BASIS_LABELS as COMMISSION_BASIS_LABELS,
    COMMISSION_EARNED_ON_LABELS as COMMISSION_EARNED_ON_LABELS,
    COMMISSION_EVENTS as COMMISSION_EVENTS,
    COMMISSION_STATUS_LABELS as COMMISSION_STATUS_LABELS,
)
from app.core.copy import application_level_external_invitations_410  # noqa: F401 - runs the block
from app.core.copy.import_lc import (
    LC_ROLE_LABELS as LC_ROLE_LABELS,
)
from app.core.copy.share_links import (
    SHARE_LINKS as SHARE_LINKS,
)
from app.core.copy.load_plan import (
    LOAD_PLAN as LOAD_PLAN,
)
from app.core.copy.bank_facilities import (
    BANK_FACILITIES as BANK_FACILITIES,
    BANK_FACILITY_EVENTS as BANK_FACILITY_EVENTS,
)
from app.core.copy.desk_item_states import (
    DESK_ITEM_STATE_LABELS as DESK_ITEM_STATE_LABELS,
)
from app.core.copy.supplier_rfqs import (
    SUPPLIER_RFQS as SUPPLIER_RFQS,
    SUPPLIER_RFQ_EVENTS as SUPPLIER_RFQ_EVENTS,
)
from app.core.copy.si_draft import (
    SI_DRAFT as SI_DRAFT,
    SI_FIELD_LABELS as SI_FIELD_LABELS,
)
from app.core.copy import camt_053_bank_statements  # noqa: F401 - runs the block
from app.core.copy.external_users import (
    EXTERNAL_USERS as EXTERNAL_USERS,
    EXTERNAL_USER_KIND_LABELS as EXTERNAL_USER_KIND_LABELS,
    EXTERNAL_USER_ROLE_LABELS as EXTERNAL_USER_ROLE_LABELS,
)
from app.core.copy.origin_detention_alerts import (
    TRACKING_ALERTS_ORIGIN as TRACKING_ALERTS_ORIGIN,
    TRACKING_ALERT_DETAILS_ORIGIN as TRACKING_ALERT_DETAILS_ORIGIN,
)
from app.core.copy.leads import (
    LEADS as LEADS,
)
from app.core.copy.returns import (
    RETURNS as RETURNS,
    RETURN_EVENTS as RETURN_EVENTS,
    RETURN_REASON_LABELS as RETURN_REASON_LABELS,
    RETURN_RESOLUTION_LABELS as RETURN_RESOLUTION_LABELS,
)
from app.core.copy.split_merge import (
    SPLIT_MERGE_CHILD_LABELS as SPLIT_MERGE_CHILD_LABELS,
    SPLIT_MERGE_FIELD_LABELS as SPLIT_MERGE_FIELD_LABELS,
    SPLIT_MERGE_RESERVATION_LABELS as SPLIT_MERGE_RESERVATION_LABELS,
)
from app.core.copy.dg_declaration import (
    DG_DECLARATION as DG_DECLARATION,
    DG_DECLARATION_FIELD_LABELS as DG_DECLARATION_FIELD_LABELS,
)
from app.core.copy.package_labels import (
    LABEL_SHEETS as LABEL_SHEETS,
)
from app.core.copy.document_sets import (
    DOCUMENT_SETS as DOCUMENT_SETS,
    DOCUMENT_SET_PURPOSES as DOCUMENT_SET_PURPOSES,
)
from app.core.copy.fta_origin_worksheets import (
    ORIGIN as ORIGIN,
    ORIGIN_EVENTS as ORIGIN_EVENTS,
    ORIGIN_RESULT as ORIGIN_RESULT,
    ORIGIN_RULE_LABELS as ORIGIN_RULE_LABELS,
)
from app.core.copy.cases import (
    CASES as CASES,
    CASE_EVENTS as CASE_EVENTS,
    CASE_STATUS_LABELS as CASE_STATUS_LABELS,
)
from app.core.copy import lc_report  # noqa: F401 - runs the block
from app.core.copy.origin_certificates import (
    ORIGIN_CERTIFICATES as ORIGIN_CERTIFICATES,
    ORIGIN_CERTIFICATE_STATUS_LABELS as ORIGIN_CERTIFICATE_STATUS_LABELS,
    ORIGIN_KIND_LABELS as ORIGIN_KIND_LABELS,
)
from app.core.copy.legalisation import (
    LEGALISATION as LEGALISATION,
    LEGALISATION_EVENTS as LEGALISATION_EVENTS,
    LEGALISATION_STEP_LABELS as LEGALISATION_STEP_LABELS,
)
from app.core.copy.guarantees import (
    BANK_GUARANTEES as BANK_GUARANTEES,
    BANK_GUARANTEE_EVENTS as BANK_GUARANTEE_EVENTS,
)
from app.core.copy import invoice_finalise_tax_checks  # noqa: F401 - runs the block
from app.core.copy.proof_of_export_evidence_tasks_from_the import (
    EVIDENCE_TASKS as EVIDENCE_TASKS,
)
from app.core.copy.export_control_api import (
    EXPORT_CONTROLS as EXPORT_CONTROLS,
)
from app.core.copy.export_control_checks import (
    EXPORT_CONTROL_CHECKS as EXPORT_CONTROL_CHECKS,
)
from app.core.copy.drawdowns_by_hand import (
    EXPORT_LICENCE_DRAWDOWNS as EXPORT_LICENCE_DRAWDOWNS,
)
from app.core.copy.job_work import (
    JOB_WORK as JOB_WORK,
    JOB_WORK_EVENTS as JOB_WORK_EVENTS,
    JOB_WORK_GOODS_CLASS_LABELS as JOB_WORK_GOODS_CLASS_LABELS,
    JOB_WORK_LINE_KIND_LABELS as JOB_WORK_LINE_KIND_LABELS,
    JOB_WORK_STATUS_LABELS as JOB_WORK_STATUS_LABELS,
)
from app.core.copy.sales_report import (
    PRODUCT_CATEGORY_LABELS as PRODUCT_CATEGORY_LABELS,
    SALES_REPORT as SALES_REPORT,
    SALES_REPORT_COMPARE as SALES_REPORT_COMPARE,
)
from app.core.copy.salesperson import (
    SALESPERSON as SALESPERSON,
)
from app.core.copy import e_invoice_send_share_gate  # noqa: F401 - runs the block
from app.core.copy.read_an_lc_from_a_pdf_or_scan import (
    LC_READ as LC_READ,
)
from app.core.copy.web_push_notifications import (
    NOTIFICATION_PUSH_TEXT as NOTIFICATION_PUSH_TEXT,
    NOTIFICATION_PUSH_URL as NOTIFICATION_PUSH_URL,
    PUSH_SUBSCRIPTION as PUSH_SUBSCRIPTION,
)
from app.core.copy.drives import (
    DRIVES as DRIVES,
)
from app.core.copy.languages import (
    LANGUAGE_NAMES as LANGUAGE_NAMES,
)
from app.core.copy.signing import (
    SIGNING as SIGNING,
)
from app.core.copy.create_workspace import (
    WORKSPACE_CREATION as WORKSPACE_CREATION,
)
from app.core.copy.autonomy_demotion import (
    DEMOTION_REASON_LABELS as DEMOTION_REASON_LABELS,
)
from app.core.copy.ag2_wave_base import (
    _AG2_DESK_MANUAL as _AG2_DESK_MANUAL,
)
from app.core.copy.ai_settings import (
    AI_SETTINGS_UPDATED as AI_SETTINGS_UPDATED,
)
from app.core.copy.autonomy_digest import (
    AUTONOMY_DIGEST as AUTONOMY_DIGEST,
)
from app.core.copy import ag2_task_summaries  # noqa: F401 - runs the block
from app.core.copy.draft_with_ai import (
    AI_DRAFTS as AI_DRAFTS,
    AI_DRAFT_FIELDS as AI_DRAFT_FIELDS,
    AI_DRAFT_MISSING as AI_DRAFT_MISSING,
)
from app.core.copy import draft_with_ai_part_1b  # noqa: F401 - runs the block
from app.core.copy import draft_with_ai_96  # noqa: F401 - runs the block
from app.core.copy.report_questions import (
    REPORT_QUESTIONS as REPORT_QUESTIONS,
)
from app.core.copy import ag3_wave_base  # noqa: F401 - runs the block
from app.core.copy.desks_overview_and_next_steps import (
    DESK_OVERVIEW as DESK_OVERVIEW,
)
from app.core.copy import purser_run_report  # noqa: F401 - runs the block
from app.core.copy import purser_entity_scope  # noqa: F401 - runs the block
from app.core.copy import api_key_entity_scope  # noqa: F401 - runs the block
from app.core.copy.import_lc_presentations import (
    LC_PRESENTATIONS_RECEIVED as LC_PRESENTATIONS_RECEIVED,
    LC_PRESENTATION_STATUS_LABELS as LC_PRESENTATION_STATUS_LABELS,
)
from app.core.copy import ag4_wave_base  # noqa: F401 - runs the block
from app.core.copy.government_files import (
    GOV_FILES as GOV_FILES,
    GOV_FILE_EVENTS as GOV_FILE_EVENTS,
)
from app.core.copy.platform_operators import (
    OPS as OPS,
)
from app.core.copy import enquiry_owner  # noqa: F401 - runs the block
from app.core.copy.purser_per_role import (
    AI_SETTINGS_CUSTOM_ROLE_NOT_FOUND as AI_SETTINGS_CUSTOM_ROLE_NOT_FOUND,
)
from app.core.copy.ai_credits import (
    AI_CREDITS as AI_CREDITS,
)
from app.core.copy.ops_credits import (
    OPS_CREDITS as OPS_CREDITS,
)
from app.core.copy.onboarding_import import (
    ONBOARDING_IMPORT as ONBOARDING_IMPORT,
)
from app.core.copy.alerts_feed import (
    ALERT_ACTION_LABELS as ALERT_ACTION_LABELS,
    ALERT_FEED as ALERT_FEED,
    ALERT_FEED_AUDIT as ALERT_FEED_AUDIT,
    ALERT_FEED_ERRORS as ALERT_FEED_ERRORS,
    ALERT_KIND_LABELS as ALERT_KIND_LABELS,
)
from app.core.copy import alert_feed_text  # noqa: F401 - runs the block
from app.core.copy.platform_holds import (
    WORKSPACE_HOLD as WORKSPACE_HOLD,
    WORKSPACE_HOLD_ACTOR as WORKSPACE_HOLD_ACTOR,
    WORKSPACE_HOLD_ERRORS as WORKSPACE_HOLD_ERRORS,
    WORKSPACE_HOLD_NONE as WORKSPACE_HOLD_NONE,
)
from app.core.copy.documentation_desk import (
    DESK_DOCUMENTATION as DESK_DOCUMENTATION,
    DESK_DOCUMENTATION_ITEMS as DESK_DOCUMENTATION_ITEMS,
)
from app.core.copy.logistics_desk import (
    DESK_LOGISTICS_EXCEPTION_KINDS as DESK_LOGISTICS_EXCEPTION_KINDS,
    DESK_LOGISTICS_ITEMS as DESK_LOGISTICS_ITEMS,
    DESK_LOGISTICS_LABELS as DESK_LOGISTICS_LABELS,
    DESK_LOGISTICS_MESSAGES as DESK_LOGISTICS_MESSAGES,
    DESK_LOGISTICS_MONTHS as DESK_LOGISTICS_MONTHS,
    DESK_LOGISTICS_NEWS as DESK_LOGISTICS_NEWS,
    DESK_LOGISTICS_PORT_CLOCK as DESK_LOGISTICS_PORT_CLOCK,
    DESK_LOGISTICS_REASONING as DESK_LOGISTICS_REASONING,
    DESK_LOGISTICS_TASKS as DESK_LOGISTICS_TASKS,
    DESK_LOGISTICS_WEEKDAYS as DESK_LOGISTICS_WEEKDAYS,
)
from app.core.copy.customs_invoice_and_shipper_s_letter_of import (
    SHIPMENT_DOCUMENTS as SHIPMENT_DOCUMENTS,
)
from app.core.copy import checklist_correction_note  # noqa: F401 - runs the block
from app.core.copy import shipper_declarations  # noqa: F401 - runs the block
from app.core.copy import declaration_lock  # noqa: F401 - runs the block
from app.core.copy.shipment_costs import (
    SHIPMENT_COSTS as SHIPMENT_COSTS,
    SHIPMENT_COST_LABELS as SHIPMENT_COST_LABELS,
)
from app.core.copy import out_of_date_documents  # noqa: F401 - runs the block
from app.core.copy import forward_utilisation  # noqa: F401 - runs the block
from app.core.copy.licence_obligations import (
    LICENCE_TIMERS as LICENCE_TIMERS,
)
from app.core.copy.accounting_integrations_api import (
    ACCOUNTING_API as ACCOUNTING_API,
    ACCOUNTING_NEEDS_RECONNECT_DETAIL as ACCOUNTING_NEEDS_RECONNECT_DETAIL,
)
from app.core.copy.ai_credits_for_the_workspace import (
    AI_CREDIT_ENTRY_KIND_LABELS as AI_CREDIT_ENTRY_KIND_LABELS,
    AI_CREDIT_REQUESTS as AI_CREDIT_REQUESTS,
)
from app.core.copy import platform_insights  # noqa: F401 - runs the block
from app.core.copy.pack_documents import (
    COMPOSE_PACK_FORMS as COMPOSE_PACK_FORMS,
)
from app.core.copy.courier_dispatches import (
    COURIER_DISPATCHES as COURIER_DISPATCHES,
    COURIER_NAMES as COURIER_NAMES,
)
from app.core.copy.early_access_plan import (
    EARLY_ACCESS as EARLY_ACCESS,
)
from app.core.copy import tally_bridge_holds  # noqa: F401 - runs the block
from app.core.copy.credit_policy import (
    AI_CREDIT_POLICY as AI_CREDIT_POLICY,
)
from app.core.copy.sign_up_approval import (
    SIGNUP_APPROVAL as SIGNUP_APPROVAL,
)
from app.core.copy.bill_of_materials import (
    BOM as BOM,
)
from app.core.copy.insurance_declarations import (
    INSURANCE_DECLARATIONS as INSURANCE_DECLARATIONS,
    INSURANCE_DECLARATION_EVENTS as INSURANCE_DECLARATION_EVENTS,
)
from app.core.copy.operator_emails import (
    OPERATOR_MAIL as OPERATOR_MAIL,
)
from app.core.copy.sales_desk import (
    DESK_SALES as DESK_SALES,
    DESK_SALES_FIELDS as DESK_SALES_FIELDS,
    DESK_SALES_ITEMS as DESK_SALES_ITEMS,
    DESK_SALES_PO_DIFFERENCES as DESK_SALES_PO_DIFFERENCES,
)
from app.core.copy.collections_desk import (
    DESK_COLLECTIONS as DESK_COLLECTIONS,
    DESK_COLLECTIONS_ITEMS as DESK_COLLECTIONS_ITEMS,
    DESK_COLLECTIONS_REMINDERS as DESK_COLLECTIONS_REMINDERS,
)
from app.core.copy.usage_limits import (
    USAGE_LIMITS as USAGE_LIMITS,
)
from app.core.copy.credits_pause import (
    AI_CREDIT_ALERTS as AI_CREDIT_ALERTS,
)
from app.core.copy import tally_read_back  # noqa: F401 - runs the block
from app.core.copy.holiday_overrides import (
    HOLIDAY_OVERRIDES as HOLIDAY_OVERRIDES,
)
from app.core.copy.claim_evidence import (
    CLAIM_EVIDENCE_KIND_LABELS as CLAIM_EVIDENCE_KIND_LABELS,
)
from app.core.copy.report_schedules import (
    REPORT_SCHEDULES as REPORT_SCHEDULES,
    REPORT_SCHEDULE_WEEKDAYS as REPORT_SCHEDULE_WEEKDAYS,
)
from app.core.copy.platform_ai_override import (
    AI_OVERRIDE as AI_OVERRIDE,
)
from app.core.copy.owner_dashboard_pipeline import (
    PIPELINE_STAGE_LABELS as PIPELINE_STAGE_LABELS,
)
from app.core.copy import alert_kinds  # noqa: F401 - runs the block
from app.core.copy.portal_session import (
    PORTAL as PORTAL,
)
from app.core.copy.ai_twins_base import (
    AI_SUGGESTIONS as AI_SUGGESTIONS,
    AI_SUGGESTION_STATUS_LABELS as AI_SUGGESTION_STATUS_LABELS,
)
from app.core.copy import rrq_letter  # noqa: F401 - runs the block
from app.core.copy.checklist_check import (
    CUSTOMS_CHECK_DECISIONS as CUSTOMS_CHECK_DECISIONS,
    CUSTOMS_CHECK_FIELDS as CUSTOMS_CHECK_FIELDS,
)
from app.core.copy import ai_highlights_on_a_report  # noqa: F401 - runs the block
from app.core.copy import onboarding_import_api  # noqa: F401 - runs the block
from app.core.copy.component_demand import (
    DEMAND as DEMAND,
)
from app.core.copy import onboarding_reading  # noqa: F401 - runs the block
from app.core.copy import onboarding_consolidation  # noqa: F401 - runs the block
from app.core.copy.onboarding_review import (
    ONBOARDING_PROPOSAL_FIELD_LABELS as ONBOARDING_PROPOSAL_FIELD_LABELS,
    ONBOARDING_PROPOSAL_KINDS as ONBOARDING_PROPOSAL_KINDS,
    ONBOARDING_REVIEW as ONBOARDING_REVIEW,
)
from app.core.copy.margin import (
    MARGIN_LINE_LABELS as MARGIN_LINE_LABELS,
    MARGIN_PROVISIONAL_REASONS as MARGIN_PROVISIONAL_REASONS,
)
from app.core.copy import rex_statements_on_origin  # noqa: F401 - runs the block
from app.core.copy import origin_criteria_per_line  # noqa: F401 - runs the block
from app.core.copy import purser_answer_language  # noqa: F401 - runs the block
from app.core.copy.reissue import (
    REISSUE as REISSUE,
)
from app.core.copy import purser_quotation_handler  # noqa: F401 - runs the block
from app.core.copy.cb_auth_and_ad_letter import (
    COMPOSE_PACK_LETTERS as COMPOSE_PACK_LETTERS,
)

# Discovery: every other module of the package runs too, in name order (new feature modules).
from app.core.discovery import import_submodules as _import_submodules

_import_submodules(__name__, __path__)
