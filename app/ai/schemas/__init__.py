"""Output schemas the model router can produce, by the name `tasks.yaml` and prompts reference.

A schema name carries its version (`intake_classification.v1`). Changing a schema's shape means a new
name, so stored `ai_runs.output` rows stay interpretable.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.ai.router.selector import schema_root
from app.ai.schemas.buyer_po import BuyerPoExtraction
from app.ai.schemas.coa_reading import CoaReading
from app.ai.schemas.compose_assist import ComposeAssist
from app.ai.schemas.daily_brief import DailyBriefWording  # --- #130 daily brief
from app.ai.schemas.desk_selection import DeskSelection
from app.ai.schemas.document_extraction import DocumentReading, DocumentTypeGuess, NameEquivalence

# --- #588 AG2 schemas
from app.ai.schemas.form_draft import FormDraft
from app.ai.schemas.freight_quote import FreightQuoteExtraction
from app.ai.schemas.hs_ranking import HsRanking
from app.ai.schemas.hs_suggestions import HsSuggestions
from app.ai.schemas.import_column_mapping import ImportColumnMapping
from app.ai.schemas.intake import (
    IntakeClassification,
    MessageTranslation,
    ReplyDraft,
    RequirementExtraction,
)
from app.ai.schemas.lc_clause_review import LcClauseReview  # --- #200
from app.ai.schemas.money_at_risk import MoneyAtRiskDraft, MoneyAtRiskRanking  # --- #671
from app.ai.schemas.payment_advice import PaymentAdviceExtraction
from app.ai.schemas.recovery_wording import RecoveryWording
from app.ai.schemas.regwatch import PackChangeExtraction, RegRelevance  # --- #169
from app.ai.schemas.report_query import ReportQuery
from app.ai.schemas.report_summary import ReportSummaryOutput  # --- #107
from app.ai.schemas.swift_text import SwiftText  # --- #56 swift_text
from app.ai.schemas.template_draft import TemplateDraft  # --- #662 template from a sample
from app.ai.schemas.transcript import Transcript
from app.ai.schemas.voice_note import VoiceNoteFacts  # --- #127 voice notes

OUTPUT_SCHEMAS: dict[str, type[BaseModel]] = {
    "import_column_mapping.v1": ImportColumnMapping,
    "document_type.v1": DocumentTypeGuess,
    "document_reading.v1": DocumentReading,
    "name_equivalence.v1": NameEquivalence,
    "message_translation.v1": MessageTranslation,
    "intake_classification.v1": IntakeClassification,
    "requirement_extraction.v1": RequirementExtraction,
    "reply_draft.v1": ReplyDraft,
    "compose_assist.v1": ComposeAssist,
    "freight_quote_extraction.v1": FreightQuoteExtraction,
    "recovery_wording.v1": RecoveryWording,
    "payment_advice_extraction.v1": PaymentAdviceExtraction,
    "transcript.v1": Transcript,
    "desk_selection.v1": DeskSelection,
    "buyer_po_extraction.v1": BuyerPoExtraction,
    "coa_reading.v1": CoaReading,
    # --- #56 swift_text
    "swift_text.v1": SwiftText,
    "form_draft.v1": FormDraft,
    "hs_suggestions.v1": HsSuggestions,
    "report_query.v1": ReportQuery,
    "report_summary.v1": ReportSummaryOutput,  # --- #107
    # --- #671 money at risk
    "money_at_risk_rank.v1": MoneyAtRiskRanking,
    "money_at_risk_draft.v1": MoneyAtRiskDraft,
    "lc_clause_review.v1": LcClauseReview,  # --- #200
    # --- #662 template from a sample
    "template_draft.v1": TemplateDraft,
    # --- end #662
    "voice_note_facts.v1": VoiceNoteFacts,  # --- #127 voice notes
    "daily_brief.v1": DailyBriefWording,  # --- #130 daily brief
    # --- #169 regulatory watch
    "reg_relevance.v1": RegRelevance,
    "pack_change_proposal.v1": PackChangeExtraction,
    # --- end #169
    "hs_ranking.v1": HsRanking,  # --- ADR 0084 amendment 2
}


class UnknownOutputSchemaError(KeyError):
    pass


def resolve_output_schema(name: str) -> type[BaseModel]:
    try:
        return OUTPUT_SCHEMAS[name]
    except KeyError:
        raise UnknownOutputSchemaError(name) from None


def schema_name_of(output_type: type[BaseModel]) -> str | None:
    """The registered name of an output type, or of the schema a per-call selector type narrows
    (`app/ai/router/selector.py`)."""
    root = schema_root(output_type)
    for name, model in OUTPUT_SCHEMAS.items():
        if model is root:
            return name
    return None
