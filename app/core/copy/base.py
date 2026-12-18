"""Every display string the API returns lives here, so wording is reviewable in one place.

Product voice (see the prototype's wording rules): never "agent"; say "AI",
"Suggested by AI", or the automation's job name. Verb-first actions.
Keys are stable; values are English and will move to i18n catalogues.
"""

from __future__ import annotations

from typing import Final

AUTOMATION_NAMES: Final[dict[str, str]] = {
    "smart_inbox": "Smart inbox",
    "document_reading": "Document reading",
    "document_check": "Document check",
    "document_drafting": "Document drafting",
    "follow_ups": "Follow-ups",
    "freight_quotes": "Freight quotes",
    "live_tracking": "Live tracking",
    "collections": "Collections",
    "purser": "Purser",
}

# AI feature switches (ADR 0080): name, what it does, and what a person does by hand when it is off.
AI_FEATURE_NAMES: Final[dict[str, str]] = {
    "all": "AI",
    **AUTOMATION_NAMES,
    "memory": "Memory and learning",
    "skills": "Skills",
    "import_mapping": "Import column mapping",
}

AI_FEATURE_DESCRIPTIONS: Final[dict[str, str]] = {
    "all": "Every AI feature in this workspace.",
    "smart_inbox": "Sorts incoming email and WhatsApp, links it to records and reads enquiries.",
    "document_reading": "Reads uploaded documents and fills in their key fields.",
    "document_check": "Explains name and address differences and drafts correction requests.",
    "document_drafting": "Suggests a template and LC wording when you ask for help drafting.",
    "follow_ups": "Chases missing documents and promises on a schedule.",
    "freight_quotes": "Reads a forwarder's reply into a freight quote.",
    "live_tracking": "Updates shipments from carrier tracking and drafts buyer updates.",
    "collections": "Drafts payment reminders and reads payment advice.",
    "purser": "Answers questions and prepares actions in chat.",
    "memory": "Learns from your corrections and uses what it learned.",
    "skills": "Step-by-step procedures Purser follows.",
    "import_mapping": "Matches spreadsheet columns to fields when you import data.",
}

AI_FEATURE_MANUAL: Final[dict[str, str]] = {
    "all": "Everything AI does can be done by hand from the same screens.",
    "smart_inbox": "Messages still arrive in the inbox. Link them to records and reply by hand.",
    "document_reading": "Documents are still stored and shown. Enter or confirm their fields by hand.",
    "document_check": "Run the Document check and request corrections from each mismatch by hand.",
    "document_drafting": "Generate documents from templates and edit them by hand.",
    "follow_ups": "Send reminders yourself from the record or the inbox.",
    "freight_quotes": "Enter the quote's charges by hand and compare quotes as usual.",
    "live_tracking": "Tracking events are still shown. Record milestones and dates by hand.",
    "collections": "Draft a reminder from the invoice and record payments by hand.",
    "purser": "Use the screens directly.",
    "memory": "Nothing new is learned and learned facts are not used by AI.",
    "skills": "Purser works without skills; skills can't be tested.",
    "import_mapping": "Match each column to a field by hand before importing.",
}

AI_FEATURE_REASONS: Final[dict[str, str]] = {
    "on": "On",
    "ai_off_for_deployment": "AI is turned off for this installation.",
    "feature_off_for_deployment": "This feature is turned off for this installation.",
    "ai_off_for_workspace": "AI is turned off for this workspace.",
    "feature_off_for_workspace": "Turned off for this workspace.",
    "shadow_for_deployment": (
        "Measuring in the background for this installation: AI runs, nobody sees its results yet."
    ),
    "shadow_for_workspace": (
        "Measuring in the background for this workspace: AI runs, nobody sees its results yet."
    ),
    "shadow_unsupported": (
        "Off while AI is measured in the background: this feature can't run unseen."
    ),
    "allowance_exhausted": "Paused: this month's AI allowance is used up.",
}

# Shadow mode and the accuracy dashboard (ADR 0212, screen AI-12).
SHADOW_JOB_NAMES: Final[dict[str, str]] = {
    "document_reading": "Document reading",
    "intake_linking": "Smart inbox: linking conversations",
    "intake_intent": "Smart inbox: what a message is about",
    "follow_ups": "Follow-ups",
    "payment_matching": "Payment suggestions from bank advices",
    "freight_quote_reading": "Freight quote reading",
    "buyer_updates": "Buyer updates from tracking",
}

SHADOW_JOB_DESCRIPTIONS: Final[dict[str, str]] = {
    "document_reading": "Each field AI read from a document, compared with what your team typed.",
    "intake_linking": "The shipment or order AI would have linked a conversation to, compared "
    "with the one your team chose.",
    "intake_intent": "What AI thought a message was about, compared with what your team did next.",
    "follow_ups": "Reminders AI would have sent, compared with the chasers your team sent "
    "themselves.",
    "payment_matching": "The payment AI would have suggested from a bank advice, compared with the "
    "payment your team recorded.",
    "freight_quote_reading": "The charges AI would have read from a forwarder's reply, compared "
    "with the quote your team entered.",
    "buyer_updates": "Updates AI would have sent a buyer, compared with the updates your team "
    "sent.",
}

SHADOW_VERDICT_LABELS: Final[dict[str, str]] = {
    "match": "Same as your team",
    "partial": "Partly the same",
    "miss": "Different from your team",
    "false_positive": "Your team didn't think it was needed",
    "no_human_action": "Nothing to compare with",
}

SHADOW: Final[dict[str, str]] = {
    "method": (
        "While a feature measures in the background, AI runs on your real messages, documents "
        "and shipments but nothing it produces is shown, saved to a record or sent. Each result "
        "is later compared with what your team did by hand. Rates count only results that could "
        "be compared, and each comes with its number of samples and a 95% range (Wilson "
        "interval): with few samples the range is wide. Figures are refreshed every night."
    ),
    "bad_period": "The start date must be on or before the end date.",
    "period_too_long": "Choose a period of at most {days} days.",
    "unknown_job": "There is no AI job called {job}.",
}

AI_MODE_LABELS: Final[dict[str, str]] = {
    "off": "Off",
    "shadow": "Measuring in the background",
    "on": "On",
}

AI_FEATURE_ERRORS: Final[dict[str, str]] = {
    "disabled": "{name} is turned off. {manual}",
    "allowance_exhausted": "{name} is paused until next month: this month's AI allowance is "
    "used up. {manual}",
    "unavailable": "{name} can't be turned on here: {reason}",
    "unknown": "There is no AI feature called {key}.",
    "turned_on": "{name} turned on",
    "turned_off": "{name} turned off",
    "disabled_shadow": (
        "{name} is measuring its accuracy in the background, so its results aren't shown yet. "
        "{manual}"
    ),
    "turned_shadow": "{name} set to measure in the background",
    "shadow_unsupported": "{name} can't measure in the background; turn it on or off instead.",
    "mode_conflict": "Send either `enabled` or `mode`, and make them agree (`enabled: false` is "
    "`mode: off`).",
    "mode_missing": "Send `enabled` or `mode`.",
}

# AI usage and allowances (ADR 0214, screen AI-14). Meters, not prices: no amounts of money here.
AI_USAGE_METER_NAMES: Final[dict[str, str]] = {
    "document_pages_read": "Document pages read",
    "messages_analysed": "Messages analysed",
    "ai_drafts": "Drafts written with AI",
    "autonomous_actions": "Actions done automatically",
    "assistant_questions": "Questions answered by Purser",
    "voice_minutes": "Voice minutes transcribed",
    "ai_managed_records": "Records followed by AI",
    "external_agent_calls": "Requests from connected AI apps",
    "tracked_containers": "Containers tracked live",
}

AI_USAGE_METER_DESCRIPTIONS: Final[dict[str, str]] = {
    "document_pages_read": "Each page of a document the AI read into fields.",
    "messages_analysed": "Each email or WhatsApp message the Smart inbox analysed.",
    "ai_drafts": "Each form filled or message written by AI for a person to check.",
    "autonomous_actions": "Each action sent automatically under a policy you set.",
    "assistant_questions": "Each answer Purser gave.",
    "voice_minutes": "Minutes of voice notes and calls turned into text.",
    "ai_managed_records": "Each record AI followed for at least a day in the month.",
    "external_agent_calls": "Each request your connected AI apps or a partner's system made.",
    "tracked_containers": "Each container live tracking followed in the month.",
}

AI_USAGE_UNITS: Final[dict[str, tuple[str, str]]] = {
    "page": ("page", "pages"),
    "message": ("message", "messages"),
    "draft": ("draft", "drafts"),
    "action": ("action", "actions"),
    "question": ("question", "questions"),
    "minute": ("minute", "minutes"),
    "record_month": ("record", "records"),
    "call": ("request", "requests"),
    "container_month": ("container", "containers"),
}

AI_USAGE_STATUS_LABELS: Final[dict[str, str]] = {
    "no_allowance": "No monthly allowance",
    "within": "Within this month's allowance",
    "warning": "Over 80% of this month's allowance",
    "exhausted": "This month's allowance is used up",
}

AI_USAGE_BEHAVIOUR_LABELS: Final[dict[str, str]] = {
    "pause": "Pause the AI and carry on by hand until next month",
    "continue": "Carry on and count the extra as overage",
}

AI_USAGE: Final[dict[str, str]] = {
    "unknown_meter": "There is no AI meter called {meter}.",
    "bad_period": "Choose a month like 2027-01.",
    "behaviour_changed": "{meter}: at 100% of the allowance, {behaviour}",
    "export_too_large": (
        "This month has {rows} usage rows; the limit for one file is {limit}. Export one meter "
        "at a time."
    ),
    "warning": "80% of this month's allowance used",
    "exhausted": "this month's allowance is used up",
    "next_pause": "The AI pauses at 100%; people carry on by hand.",
    "next_paused": "Paused until next month; people carry on by hand.",
    "next_continue": "Further use counts as overage.",
}

LABELS: Final[dict[str, str]] = {
    "suggested_by_ai": "Suggested by AI",
    "read_by_ai": "Read by AI",
    "ai_analysis": "AI analysis",
    "not_stated": "Not stated",
    "sent_for_you": "Sent for you",
}

HEALTH: Final[dict[str, str]] = {
    "ok": "All systems working",
    "degraded": "Some systems are not responding",
}

REFERENCE: Final[dict[str, str]] = {
    "port_not_found": "We couldn't find a port with that UN/LOCODE.",
    "bad_cursor": "This page link is no longer valid. Reload the list.",
}

# Quotation / order arithmetic (app/services/pricing.py). `{name}` placeholders are filled in.
PRICING: Final[dict[str, str]] = {
    "unknown_currency": "{currency} isn't a currency we can price in. Use an ISO 4217 code like USD.",
    "currency_mismatch": "Every line must be in {expected}; one is in {currency}. Convert it first.",
    "no_lines": "Add at least one line.",
    "quantity_not_positive": "Quantities must be more than zero.",
    "negative_amount": "Prices, costs and charges can't be negative.",
    "not_finite": "Enter a real number.",
    "percent_out_of_range": "Percentages must be between 0 and 100.",
    "too_precise": "{currency} amounts can't have that many decimal places.",
    "discount_both": "Give the discount as a percentage or an amount, not both.",
    "discount_exceeds_subtotal": "The discount is larger than the lines it applies to.",
    "freight_not_allowed": "{incoterm} prices don't include freight. Remove it or change the Incoterm.",
    "insurance_not_allowed": "{incoterm} prices don't include insurance. Remove it or change the Incoterm.",
    "freight_required": "{incoterm} prices must include freight. Enter the freight amount.",
    "insurance_both": "Give the insurance as an amount or as a rate, not both.",
    "insurance_rate_too_high": "That insurance rate is too high to price.",
    "cover_out_of_range": "Insurance cover must be between 100% and 200% of the CIF value.",
    "amount_too_large": "That amount is too large.",
    "incomplete": "Still missing: {missing}.",
}

# Products and pricing (ADRs 0082-0084): product catalogue, price lists, the price lookup.
PRODUCT_CATALOG: Final[dict[str, str]] = {
    "product_not_found": "Product not found.",
    "packing_not_found": "Packing not found.",
    "classification_not_found": "No tariff codes for this product in {country} yet.",
    "classification_exists": "These codes were set meanwhile. Reload and try again.",
    "classification_missing": "There are no codes to update. Reload and try again.",
    "tariff_code_invalid": "{direction} code: {message}",
    "hs6_differs": "{direction} code {code} doesn't start with the product's HS code {hs6}.",
    "policy_unconfirmed": "Not listed as regulated in our data for {country}. Confirm the export policy of {code} in the official schedule.",
    "no_pack_data": "We have no export policy or incentive data for {country} yet.",
    "unit_unknown": "{unit} isn't a UN/ECE unit we know.",
    "unit_is_base": "{unit} is the product's own unit; it needs no conversion.",
    "unit_duplicate": "{unit} is listed twice.",
    "factor_required": "Enter how many {base} one {unit} is.",
    "factor_positive": "A conversion factor must be more than zero.",
    "factor_fixed": "1 {unit} is always {expected} {base}.",
    "factor_disagrees": "1 {unit} = {expected} {base} follows from your {other} conversion; the two disagree.",
    "units_invalid": "Some unit conversions need fixing.",
    "package_type_unknown": "{code} isn't a UN/ECE package type code.",
    "container_type_unknown": "{code} isn't a container type we know.",
    "container_type_duplicate": "Container type {code} is listed twice.",
    "quantity_unit_not_convertible": "{unit} doesn't convert to the product's unit {base}. Add the conversion under Units first.",
    "weight_unit_invalid": "{unit} isn't a unit of weight.",
    "dimension_unit_invalid": "{unit} isn't a unit of length.",
    "weights_disagree": "Gross weight must equal net plus tare ({expected}).",
    "gross_below_net": "Gross weight can't be less than the net weight.",
    "gross_below_tare": "Gross weight must be more than the tare.",
    "volume_too_small": "These dimensions give a volume too small to record.",
    "quantity_positive": "Enter a quantity above zero.",
    "packing_in_use": "Price lists still use this packing. Remove it from them first.",
    "unit_in_use": "Packings {packings} are counted in {unit}; keep that conversion or change them first.",
    "sku_taken": "A product with SKU {sku} already exists.",
}

PRICE_LISTS: Final[dict[str, str]] = {
    "not_found": "Price list not found.",
    "currency_has_lines": "This list has prices in {currency}. Clone it into the new currency instead.",
    "activate_empty": "Add at least one line before activating this price list.",
    "rate_required": "Give the exchange rate from {source} to {target} to convert the prices.",
    "rate_not_needed": "The currency doesn't change; leave out the exchange rate.",
    "buyer_unknown": "Some buyers aren't parties in this workspace.",
    "buyer_archived": "Some buyers are archived. Restore them or remove them from the list.",
    "product_unknown": "Some products aren't in this workspace.",
    "product_archived": "Some products are archived. Restore them or remove their lines.",
    "packing_unknown": "Some packings don't belong to their line's product.",
    "line_duplicate": "Two lines have the same product, packing and unit.",
    "unit_not_convertible": "{unit} doesn't convert to {sku}'s unit {base}.",
    "price_negative": "The change would make {count} price(s) negative.",
    "nothing_matched": "No lines match this filter.",
    "product_archived_lookup": "This product is archived. Restore it to price it.",
    "explain_match": "{ref} {name} ({scope_label}, {currency}{incoterm}, valid {validity}): {price} per {unit}{break_text}.",
    "explain_break": " from {quantity} {unit}",
    "explain_none": "No active price list prices this product for this buyer, date and quantity.",
    "validity_open": "open-ended",
}

PRICE_LIST_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "active": "Active",
    "inactive": "Inactive",
}

PRICE_SCOPE_LABELS: Final[dict[str, str]] = {
    "buyer": "buyer's own list",
    "country": "list for the buyer's country",
    "general": "general list",
}

PRICE_CANDIDATE_LABELS: Final[dict[str, str]] = {
    "matched": "Used for this price",
    "outranked": "Applies, but a more specific or more recent list wins",
    "not_active": "List isn't active",
    "not_valid_on_date": "List isn't valid on this date",
    "buyer_not_covered": "List is for other buyers or countries",
    "currency_mismatch": "List is in another currency",
    "incoterm_mismatch": "List is on another Incoterm",
    "packing_mismatch": "Line is for another packing",
    "unit_not_convertible": "Line's unit doesn't convert to the asked unit",
    "below_moq": "Quantity is below the line's minimum order",
}

EXPORT_POLICY_LABELS: Final[dict[str, str]] = {
    "free": "Free",
    "restricted": "Restricted (licence needed)",
    "prohibited": "Prohibited",
    "ste": "Only through a State Trading Enterprise",
}

PRODUCT_GROUP_LABELS: Final[dict[str, str]] = {
    "dg": "Dangerous goods",
    "not_dg": "Not dangerous goods",
    "none": "Not set",
}


# Commercial module: status labels for boards and messages for refused actions.
ORDER_STATUS_LABELS: Final[dict[str, str]] = {
    "new": "New",
    "analysing": "Analysing",
    "quoted": "Quoted",
    "won": "Won",
    "lost": "Lost",
    "cancelled": "Cancelled",
    "draft": "Draft",
    "sent": "Sent",
    "accepted": "Accepted",
    "rejected": "Rejected",
    "expired": "Expired",
    "superseded": "Superseded",
    "pi_issued": "PI issued",
    "confirmed": "Confirmed",
    "partially_shipped": "Partially shipped",
    "shipped": "Shipped",
    "closed": "Closed",
    "issued": "Issued",
    "acknowledged": "Acknowledged",
    "in_production": "In production",
    "ready": "Ready",
    "dispatched": "Dispatched",
}

ORDERS: Final[dict[str, str]] = {
    "no_customer": "No customer",
    "no_supplier": "No supplier",
    "requirement_not_found": "Requirement not found.",
    "quotation_not_found": "Quotation not found.",
    "sales_order_not_found": "Sales order not found.",
    "purchase_order_not_found": "Purchase order not found.",
    "customer_not_found": "Choose an existing customer.",
    "supplier_not_found": "Choose an existing supplier.",
    "product_not_found": "One of the products doesn't exist.",
    "not_a_customer": "{name} isn't set up as a customer.",
    "not_a_supplier": "{name} isn't set up as a supplier.",
    "bad_transition": "A {kind} can't move from {current} to {target}.",
    "reason_required": "Give a reason.",
    "not_editable": "This {kind} can't be changed once it is {status}.",
    "needs_customer": "Link the requirement to a customer before drafting a quotation.",
    "needs_lines": "Add at least one line first.",
    "pricing_incomplete": "Finish the pricing before sending. Still missing: {missing}.",
    "quotation_expired": "This quotation expired on {date}. Revise it before accepting.",
    "lines_need_products": "Match every line to a product before accepting.",
    "revise_from": "Only a sent, rejected or expired quotation can be revised.",
    "no_lines_for_purchase": "No selected lines are ready for purchase orders. Refresh the sales order to check which lines are still available.",
    "lines_need_costs": "Add a supplier cost to every line that has a supplier.",
    "advance_both": "Give the advance as a percentage or an amount, not both.",
    "advance_too_large": "The advance can't be more than the order total.",
    "pi_needs_lines": "Add priced lines before issuing a proforma invoice.",
    "pi_already_issued": "Proforma invoice {number} is already issued.",
    "delivery_window": "The delivery window must end on or after it starts.",
    "quantity_needs_unit": "Give the quantity and its unit together.",
    "quantity_missing": "Add the quantity and unit to line {lines} before drafting a quotation.",
    "use_action": "Use {action} to do that.",
    "price_list_needs_ref": (
        "A price from a price list needs the price and the lookup's source reference."
    ),
    "purchase_needs_confirmed": "Confirm the sales order before ordering from suppliers.",
    "missing_price": "the price on line {n}",
    "missing_freight": "freight",
    "missing_insurance": "insurance",
    "expiry_needs_date": "Set how long the quotation is valid before sending it.",
    "validity_past": "The validity date has already passed. Choose a later date.",
}

# Cost sheets and the Incoterm ladder (app/services/costing.py, ADR 0086).
COSTING: Final[dict[str, str]] = {
    "not_finite": "Enter a real number.",
    "no_lines": "Add at least one line to cost.",
    "too_many": "A cost sheet can have up to 200 lines, 100 cost elements and 20 incentives.",
    "unknown_currency": "{currency} isn't a currency we can cost in. Use an ISO 4217 code like USD.",
    "quantity_not_positive": "Quantities must be more than zero.",
    "negative_amount": "Costs can't be negative.",
    "target_not_positive": "A target price must be more than zero.",
    "margin_out_of_range": "The margin must be more than -100% and less than 100%.",
    "margin_required": "Give a target margin, or a target price on every line.",
    "target_incoterm_required": "Say which Incoterm the target prices are for.",
    "duplicate_element": "{code} appears twice. Combine the amounts into one element.",
    "element_line_unknown": "There is no line {line} on this cost sheet.",
    "stage_only_other": "Only an 'other' cost can say where it arises.",
    "percent_not_allowed": "{code} can't be a percentage. Enter an amount.",
    "percent_needs_rate": "Give {code} as a percentage (rate) only.",
    "percent_out_of_range": "Percentages must be at least 0 and less than 100.",
    "amount_needs_amount": "Give {code} as an amount only.",
    "amount_too_large": "That amount is too large.",
    "per_unit_mixed_units": "The lines use different units, so {code} per unit must name its line.",
    "cover_only_insurance": "Only a percentage insurance element has a cover.",
    "cover_out_of_range": "Insurance cover must be between 100% and 200% of the price.",
    "duplicate_incentive": "{code} appears twice.",
    "fx_rate_not_positive": "The {base}/{quote} rate must be more than zero.",
    "fx_rate_missing": "Add an exchange rate from {currency} to {to}, or record one under FX rates.",
    "percentages_too_high": "The margin and percentages leave nothing to cover the costs at {incoterm}.",
    "incentive_unknown": "{code} isn't an export incentive of your country pack.",
    "incentive_needs_export": "Export incentives apply to export quotations only.",
    "sheet_lines": "Cost each line of the quotation at most once, by its line id.",
    "sheet_line_unknown": "Line {line} isn't on this quotation.",
    "apply_needs_draft": "Only a draft quotation takes prices from its cost sheet.",
    # Rates from country-pack data (ADR 0138).
    "incentive_rate_or_lines": "{code} takes one rate on the total or a rate per line, not both.",
    "incentive_line_unknown": "{code} names line {line}, which isn't on this cost sheet.",
    "incentive_cap_currency": "A cap on {code} needs its amount and its currency together.",
    "incentive_manual_needs_rate": "Enter the rate of {code}, or take it from your country pack.",
    "incentive_pack_no_rate": "{code} comes from your country pack: don't type a rate for it.",
    "incentive_pack_no_data": "Your country pack has no {code} rates to take.",
}

# Why a pack rate was or wasn't applied to a cost-sheet line (ADR 0138).
INCENTIVE_RATE_STATUS: Final[dict[str, str]] = {
    "applied": "Applied",
    "unverified": "Not applied: the rate still has to be confirmed against its source",
    "no_code": "No export tariff code on this product for your country",
    "no_rate": "No rate in force for this code, date and destination",
    "cap_unit": "Not applied: the rate's cap is per a unit this line can't be converted to",
    "fx_missing": "Not applied: no exchange rate for the cap's currency",
}

# Where a quotation line's cost came from when a cost sheet set it.
COSTING_REF: Final = "Cost sheet"

COST_ELEMENT_LABELS: Final[dict[str, str]] = {
    "goods": "Goods",
    "packing": "Packing and marking",
    "inland_origin": "Inland freight to port",
    "export_clearance": "Export clearance",
    "origin_terminal": "Origin terminal and loading",
    "main_freight": "Main freight",
    "insurance": "Cargo insurance",
    "destination_terminal": "Destination terminal",
    "inland_destination": "Delivery to the named place",
    "unloading": "Unloading at destination",
    "import_clearance": "Import clearance",
    "duties_taxes": "Import duties and taxes",
    "finance": "Finance cost",
    "commission": "Commission",
    "bank_charges": "Bank charges",
    "other": "Other cost",
}

# Sales (C1): pipeline, archive, margin approvals, buyer responses, amendments, line cancellation,
# fulfilment (ADRs 0087-0089).
SALES: Final[dict[str, str]] = {
    "not_a_draft": "Only a draft {kind} can be archived. Cancel it instead, with a reason.",
    "from_quotation": (
        "This {kind} came from an accepted quotation. Cancel it instead, with a reason."
    ),
    "requirement_not_new": (
        "Only an enquiry that hasn't been quoted can be archived. Mark it lost or cancel it instead."
    ),
    "archived": "This record is archived. Restore it first.",
    "below_margin_floor": (
        "The margin of {margin}% is below the workspace floor of {floor}%. "
        "Ask an approver to approve it first."
    ),
    "margin_not_below_floor": "This quotation's margin isn't below the floor; no approval is needed.",
    "margin_unknown": "Add a cost to every line so the margin can be checked.",
    "margin_not_requested": "Request the approval before deciding on it.",
    "margin_already": "This margin is already {status}.",
    "margin_status": "Margin approval applies to draft and sent quotations only.",
    "margin_self": "Someone other than the person who prepared or requested it must approve.",
    "margin_no_limit": "Your role has no approval limit. Ask an owner or set limits in Settings.",
    "margin_over_limit": "This quotation ({amount}) is above your approval limit ({limit}).",
    "margin_needs_rate": "Record a {base}/{quote} exchange rate to compare with your approval limit.",
    "margin_cannot_decide": "Your role can't approve margins.",
    "margin_request_summary": "Margin approval for quotation {ref} r{revision}",
    "counter_offer_ref": "Buyer's counter-offer on {ref}",
    "response_needs_sent": "Record a buyer's response on a sent quotation.",
    "response_lines": "Answer each quotation line at most once.",
    "response_line_unknown": "Line {line} isn't on this quotation.",
    "response_counter_needs": "A counter-offer needs a price or a quantity.",
    "response_counter_only": "Only a counter-offer carries a price or quantity.",
    "response_not_found": "That buyer response isn't on this quotation.",
    "amend_status": "Only an open sales order can be amended.",
    "amend_nothing": "Nothing to amend: the order already says that.",
    "amend_line_unknown": "Line {line} isn't on this sales order.",
    "amend_line_twice": "Line {line} appears twice.",
    "amend_line_in_use": "Line {line} is on a shipment or purchase order and can't be removed.",
    "amend_qty_below": "Line {line} can't go below {qty} {unit} (shipped, allocated or cancelled).",
    "amend_product_in_use": "Line {line} is on a shipment or purchase order; its product can't change.",
    "cancel_status": "Lines can be cancelled on open orders only.",
    "line_not_found": "That line isn't on this sales order.",
    "nothing_to_cancel": "Nothing is left to cancel on line {line}.",
    "cancel_too_much": "Only {qty} {unit} of line {line} is open to cancel.",
    "unit_mismatch": "Shipment quantities in {unit} can't be converted to {expected}.",
    "ack_status": "Record the acknowledgement on an issued purchase order.",
    "revision_moved_on": (
        "The quotation moved on since this revision was archived. Revise the latest one instead."
    ),
    "lines_reordered": "Its order lines are on another purchase order now.",
    "pi_document_failed": "The proforma invoice number is issued, but its document couldn't be drafted.",
}

PIPELINE_LABELS: Final[dict[str, str]] = {
    "requirement": "Enquiries",
    "quotation": "Quotations",
    "sales_order": "Sales orders",
}

RESPONSE_LABELS: Final[dict[str, str]] = {
    "accepted": "Accepted",
    "rejected": "Rejected",
    "counter": "Counter-offer",
    "countered": "Counter-offer",
    "mixed": "Mixed",
}

MARGIN_APPROVAL_LABELS: Final[dict[str, str]] = {
    "requested": "Approval requested",
    "approved": "Approved",
    "rejected": "Rejected",
}


# Status tracks (ADR 0071): the track names, each track's states, the board phases.
TRACK_LABELS: Final[dict[str, str]] = {
    "ops": "Operations",
    "documents": "Documents",
    "money": "Money",
    "regulatory": "Regulatory",
    "shipment": "Shipment",
}

TRACK_STATE_LABELS: Final[dict[str, dict[str, str]]] = {
    "ops": {
        "planning": "Planning",
        "booked": "Booked",
        "cargo_ready": "Cargo ready",
        "gated_in": "Gated in",
        "sailed": "Sailed",
        "arrived": "Arrived",
        "delivered": "Delivered",
    },
    "documents": {
        "not_started": "Not started",
        "in_progress": "In progress",
        "approved": "Approved",
        "released": "Released",
    },
    "money": {
        "not_invoiced": "Not invoiced",
        "invoiced": "Invoiced",
        "partly_paid": "Partly paid",
        "paid": "Paid",
        "realised": "Realised",
    },
    "regulatory": {
        "not_started": "Not started",
        "filed": "Declaration filed",
        "cleared": "Cleared",
        "post_shipment": "Post-shipment pending",
        "complete": "Complete",
        "not_applicable": "Not applicable",
    },
    "shipment": {
        "open": "Open",
        "on_hold": "On hold",
        "closed": "Closed",
        "cancelled": "Cancelled",
    },
}

PHASE_LABELS: Final[dict[str, str]] = {
    "planning": "Planning",
    "pre_shipment": "Pre-shipment",
    "in_transit": "In transit",
    "post_shipment": "Post-shipment",
    "ready_to_close": "Ready to close",
    "on_hold": "On hold",
    "closed": "Closed",
    "cancelled": "Cancelled",
}

TRACK_SOURCE_LABELS: Final[dict[str, str]] = {
    "manual": "Changed by a person",
    "derived": "Updated from recorded facts",
    "opening_balance": "Opening balance (imported)",
}


def track_state_label(track: str, state: str) -> str:
    return TRACK_STATE_LABELS.get(track, {}).get(state, state)


RISK_LABELS: Final[dict[str, str]] = {
    "blocking": "Blocking",
    "watch": "Watch",
    "on_track": "On track",
}

CUTOFF_LABELS: Final[dict[str, str]] = {
    "si": "SI cut-off",
    "vgm": "VGM cut-off",
    "dg": "DG cut-off",
    "cy": "Gate-in cut-off",
    "doc": "Documents cut-off",
}

MILESTONE_LABELS: Final[dict[str, str]] = {
    "CARGO_READY": "Cargo ready",
    "EMPTY_PICKUP": "Empty container picked up",
    "STUFFED": "Container stuffed",
    "SI_SUBMITTED": "Shipping instructions sent",
    "VGM_SUBMITTED": "VGM submitted",
    "DG_SUBMITTED": "DG declaration submitted",
    "DOCS_SUBMITTED": "Documents submitted",
    "GATE_IN": "Gated in at port",
    "CUSTOMS_CLEARED": "Cleared by customs",
    "LOADED": "Loaded on vessel",
    "SAILED": "Sailed",
    "TRANSHIPMENT": "Transhipment",
    "ARRIVED": "Arrived",
    "DISCHARGED": "Discharged",
    "IMPORT_CLEARED": "Cleared for import",
    "DELIVERED": "Delivered",
    "DOCS_TO_BANK": "Documents sent to bank",
    "PAYMENT_RECEIVED": "Payment received",
}

CALENDAR_LABELS: Final[dict[str, str]] = {
    "sailing": "Sails",
    "arrival": "Arrives",
    "task_due": "Task due",
}

# Activity lines for shipment domain events, keyed by event type.
SHIPMENT_DOCUMENT_EVENTS: Final[dict[str, str]] = {
    "document.uploaded": "Document uploaded",
    "document.version_added": "Document version uploaded",
    "document.generated": "Document generated",
    "document.revised": "Document revised",
    "document.reissued": "Document reissued",
    "document.drafted": "Document drafted",
    "document.finalized": "Document finalised",
    "document.issued": "Document issued",
    "document.approved": "Document approved",
    "document.rejected": "Document rejected",
}

SHIPMENT_EVENTS: Final[dict[str, str]] = {
    "shipment.created": "Shipment created",
    "shipment.updated": "Shipment details updated",
    "shipment.track_changed": "Status changed",
    "shipment.opening_balance": "Opening balance recorded",
    "shipment.status_changed": "Shipment status changed",
    "shipment.tracks_updated": "Status updated from recorded facts",
    "shipment.line_added": "Cargo line added",
    "shipment.line_updated": "Cargo line updated",
    "shipment.line_removed": "Cargo line removed",
    "shipment.booking_recorded": "Booking added",
    "shipment.booking_confirmed": "Booking confirmed",
    "shipment.booking_updated": "Booking updated",
    "shipment.cutoff_changed": "Cut-off changed",
    "shipment.milestone_recorded": "Milestone recorded",
    "shipment.container_added": "Container added",
    "shipment.container_updated": "Container updated",
    "shipment.container_content_added": "Cargo packed into a container",
    "shipment.task_added": "Task added",
    "shipment.task_updated": "Task updated",
    "shipment.risk_changed": "Risk changed",
    "shipment.risk_signals_updated": "Checks and payments updated",
    "shipment.cutoff_reminder": "Cut-off reminder",
    "shipment.requirements_changed": "Required documents updated",
    "shipment.requirement_waived": "Required document waived",
    "shipment.requirement_unwaived": "Waiver withdrawn",
    "shipment.schedule_changed": "Sailing schedule changed",
    # Shipment execution (C2, ADRs 0090-0093)
    "shipment.booking_rolled_over": "Booking rolled to another sailing",
    "shipment.booking_cancelled": "Booking cancelled",
    "shipment.container_archived": "Container removed",
    "shipment.container_content_updated": "Container cargo changed",
    "shipment.container_content_removed": "Cargo taken out of a container",
    "shipment.milestone_updated": "Milestone changed",
    "shipment.milestone_removed": "Milestone removed",
    "shipment.requirement_added": "Required document added",
    "shipment.requirement_updated": "Required document updated",
    "shipment.vgm_declared": "VGM declared",
    "shipment.packing_list_saved": "Packing list saved",
    "shipment.packing_list_finalized": "Packing list finalized",
    "shipment.transport_document_recorded": "Transport document draft recorded",
    "shipment.transport_document_updated": "Transport document updated",
    "shipment.transport_document_draft_approved": "Transport document draft approved",
    "shipment.transport_document_issued": "Transport document issued",
    "shipment.transport_document_released": "Transport document released",
}

SHIPMENT: Final[dict[str, str]] = {
    "not_found": "Shipment not found.",
    "line_not_found": "Cargo line not found.",
    "booking_not_found": "Booking not found.",
    "container_not_found": "Container not found.",
    "task_not_found": "Task not found.",
    "party_not_found": "We couldn't find that party in your workspace.",
    "product_not_found": "We couldn't find that product in your workspace.",
    "user_not_found": "That person isn't a member of your workspace.",
    "reason_required": "Give a reason for putting this shipment on hold or cancelling it.",
    "reason_required_track": "Give a reason for moving this status back or marking it not"
    " applicable.",
    "on_hold": "This shipment is on hold. Resume it before moving its status tracks.",
    "same_state": "This status is already {state}.",
    "closed": "This shipment is closed or cancelled and can't be changed.",
    "currency_mismatch": "All cargo lines on a shipment must use the same currency.",
    "line_has_contents": "This cargo line is packed in a container. Remove it from the container first.",
    "booking_cancelled": "This booking is cancelled or rejected and can't be confirmed.",
    "window_too_long": "Pick a window of at most 180 days.",
    "window_order": "The end of the window must be after its start.",
    "bad_week": "Give the week as YYYY-Www, like 2026-W49.",
    "view_not_found": "Saved view not found.",
    "team_view_permission": "Only workspace admins can change team views.",
    "group_customer_unknown": "Unknown customer",
    "requirement_not_found": "This shipment doesn't need that document.",
    "waive_reason": "Give a reason for waiving this document.",
    "port_unknown": "We don't know the port {code}. Check the UN/LOCODE (for example INNSA).",
    "sales_order_not_found": "We couldn't find that sales order in your workspace.",
    "lc_not_found": "We couldn't find that letter of credit in your workspace.",
    "order_full": "No unallocated quantity remains on this sales order.",
    "order_excess": "Sales order line {line} has only {qty} {unit} left to allocate.",
    "from_order_status": "Only a confirmed or partly shipped sales order can be shipped.",
    "from_order_payment": "Set the sales order's payment method before creating its shipment.",
    "from_order_incoterm": "Set the sales order's Incoterm before creating its shipment.",
}

RISK_REASONS: Final[dict[str, str]] = {
    "blocking_discrepancies": "{count} blocking document mismatch(es) open",
    "payment_overdue": "Payment is overdue",
    "cutoff_passed": "{label} passed without being done",
    "cutoff_imminent": "{label} in {hours} h",
    "cutoff_soon": "{label} in {hours} h",
    "no_booking_near_etd": "No confirmed booking and ETD is in {days} day(s)",
    "no_booking_etd_passed": "No confirmed booking and the planned ETD has passed",
    "overdue_tasks": "{count} overdue task(s)",
    "eta_delayed": "Arrival is {hours} h later than first planned",
}

REQUIRED_DOC_STATUS_LABELS: Final[dict[str, str]] = {
    "missing": "Missing",
    "received": "Received",
    "in_review": "In review",
    "approved": "Approved",
    "waived": "Waived",
}

REMINDERS: Final[dict[str, str]] = {
    "task_title": "{label} for {ref} in {hours} h",
    "task_detail": "{label} is at {at} UTC. Make sure it is done in time.",
}

# ---------------------------------------------------------------- shipment execution (C2)

EXECUTION: Final[dict[str, str]] = {
    "content_not_found": "We couldn't find that cargo in the container.",
    "milestone_not_found": "Milestone not found.",
    "container_archived": "This container was removed from the shipment. Add it again instead.",
    "container_has_dependents": "This container still holds cargo, packing-list packages or a"
    " VGM declaration. Take them out first.",
    "over_allocated": "Line {line} has {available} {what} left to put in containers; this would"
    " put {allocated} in.",
    "booking_not_current": "Only the shipment's current booking can be rolled over.",
    "booking_dead": "This booking is cancelled, rejected or completed.",
    "already_sailed": "The cargo has sailed: it can't be rolled over any more.",
    "rollover_unchanged": "Give a different vessel, voyage or ETD for the roll-over.",
    "booking_already_cancelled": "This booking is already cancelled.",
    "line_has_packages": "This cargo line is on the packing list. Take it off the packing list"
    " first.",
    "milestone_actual_future": "An actual time can't be in the future.",
    "milestone_needs_time": "A milestone needs a planned or an actual time.",
    "requirement_exists": "This shipment already needs that document. Change its owner or due"
    " date instead.",
    "requirement_rule_fields": "The rules decide this document's name, level, stage and provider;"
    " only owner, due date and note can change.",
    "vgm_no_number": "Give the container its number before declaring its VGM.",
    "vgm_per_container": "VGM is declared per container on this shipment: use the container's"
    " VGM action.",
    "packing_list_final": "The packing list is final. Give a reason to revise it.",
    "packing_list_empty": "Add the packages before finalizing the packing list.",
    "packing_list_inconsistent": "The packing list doesn't agree with the cargo lines or the"
    " containers yet.",
    "packing_list_not_found": "This shipment has no packing list yet.",
    "package_line_not_found": "A package row names a cargo line that isn't on this shipment.",
    "package_container_not_found": "A package row names a container that isn't on this shipment.",
    "packing_without_product": "A package row takes a product packing, but its cargo line has no"
    " product.",
    "packing_not_of_product": "That packing isn't one of the cargo line's product's packings.",
    "packing_archived": "That product packing is archived. Choose another or give the figures.",
    "transport_document_not_found": "Transport document not found.",
    "transport_document_issued": "The transport document is issued: only its notes and issued"
    " copy can change.",
    "transport_document_transition": "A transport document can't go from {from_} to {to}.",
    "transport_document_number": "Give the transport document's number to issue it.",
    "transport_document_number_taken": "This shipment already has a {type} with number {number}.",
    "document_not_on_shipment": "That document isn't one of this shipment's documents.",
    "buyer_rule_exists": "This customer already has a rule for that document. Change it instead.",
    "buyer_rule_not_found": "Document rule not found.",
    "buyer_rule_customer_only": "Document rules are kept for customers (parties with the"
    " customer role).",
}

PACKING_CHECKS: Final[dict[str, str]] = {
    "no_packages": "No packages on the packing list yet.",
    "gross_total_below_net": "The gross total can't be below the net total.",
    "line_not_packed": "Line {line} has no packages on the packing list.",
    "line_packages": "Line {line}: {packed} packages on the packing list, {expected} on the cargo"
    " line.",
    "line_weight": "Line {line}: {kind} weight {packed} kg on the packing list, {expected} kg on"
    " the cargo line.",
    "line_quantity": "Line {line}: the packages hold {packed} {unit}, the cargo line says"
    " {expected} {unit}.",
    "unallocated": "{count} package row(s) aren't in a container, but the containers are packed.",
    "container_contents": "Container {container}, line {line}: {packed} packages on the packing"
    " list, {stuffed} stuffed.",
    "container_unnumbered": "(no number yet)",
    "gap": "Package numbers missing: {missing}.",
    "override": "Declared {total} {declared} instead of the computed {computed}.",
}

TRANSPORT_DOCUMENT_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft received",
    "draft_approved": "Draft approved",
    "issued": "Issued",
    "released": "Released",
}

DEADLINE_LABELS: Final[dict[str, str]] = {
    "document_due": "{name} due",
    "sailing": "Sails",
    "arrival": "Arrives",
    "invoice_due": "Invoice {ref} due",
    "realisation_due": "Realisation due",
    "task_due": "{title}",
}

SHIPPING_INSTRUCTIONS: Final[dict[str, str]] = {
    "no_forwarder": "Choose the shipment's forwarder first (or the booking's).",
    "no_contact": "The forwarder has no contact with {channel}. Add one to the party first.",
    "not_drafted": "Draft the shipping instructions first (documents: SI).",
    "forwarder_changed": "Draft the shipping instructions again for the current forwarder.",
    "wrong_document": "Attach this shipment's current shipping instructions.",
    "subject": "Shipping instructions {ref}{booking}",
    "body": "Dear {name},\n\nPlease find attached our shipping instructions for {ref}{booking}."
    " Kindly confirm and send us the draft bill of lading.\n\nThank you.",
}

BUYER_RULES: Final[dict[str, str]] = {
    "rule_name": "Required by the customer",
    "source": "Customer document requirements",
    "sets": "{originals} original(s), {copies} copy(ies)",
    "legalised": "legalised: {how}",
    "wording": "wording: {text}",
    "labelling": "labelling: {text}",
}

LEGALISATION_LABELS: Final[dict[str, str]] = {
    "none": "Not legalised",
    "chamber_of_commerce": "Chamber of commerce",
    "apostille": "Apostille",
    "embassy": "Embassy",
    "consulate": "Consulate",
    "notary": "Notary",
}

ROLLOVER: Final[dict[str, str]] = {
    "remark": "Rolled to {vessel} {voyage}: {reason}",
}


def illegal_transition(track: str, from_state: str, to_state: str) -> str:
    name = TRACK_LABELS.get(track, track)
    return (
        f"{name} can't move from {track_state_label(track, from_state)}"
        f" to {track_state_label(track, to_state)}."
    )


_REQUIREMENT_LABELS: Final[dict[str, str]] = {
    "cargo_lines": "at least one cargo line",
    "confirmed_booking": "a confirmed booking",
    "reason": "a reason",
    "invoice": "an invoice for this shipment",
    "payment": "a payment matched to its invoices",
    "invoices_paid": "every invoice paid",
    "realisation": "the realisation of every payment recorded",
    "incentive_claims": "its incentive claims settled",
    "realisation_certificate": "the realisation certificate of every payment recorded",
}


def requirement_label(code: str) -> str:
    if code.startswith("document:"):
        doc = code.split(":", 1)[1]
        return f"the {DOCUMENT_TYPES.get(doc, doc)} approved or waived"
    if code.startswith("milestone:"):
        milestone = code.split(":", 1)[1]
        return f'the milestone "{MILESTONE_LABELS.get(milestone, milestone)}"'
    if code.startswith("track:"):
        _, track, state = [*code.split(":", 2), "", ""][:3]
        name = TRACK_LABELS.get(track, track)
        if state == "complete":
            return f"{name} complete"
        return f"{name} at {track_state_label(track, state)} or later"
    if code.startswith("facts:"):
        _, track, state = [*code.split(":", 2), "", ""][:3]
        return (
            f"the recorded facts corrected first (they show"
            f" {TRACK_LABELS.get(track, track)} at {track_state_label(track, state)})"
        )
    return _REQUIREMENT_LABELS.get(code, code)


def guard_failed(track: str, to_state: str, missing: tuple[str, ...]) -> str:
    needs = ", ".join(requirement_label(m) for m in missing)
    name = TRACK_LABELS.get(track, track)
    return f"To move {name} to {track_state_label(track, to_state)} this shipment needs {needs}."


# ---------------------------------------------------------------- rule packs and document checks

DOCUMENT_TYPES: Final[dict[str, str]] = {
    "PI": "Proforma invoice",
    "CI": "Commercial invoice",
    "PL": "Packing list",
    "SI": "Shipping instructions",
    "VGM": "Verified gross mass declaration",
    "LC_COVER": "Bank covering letter (LC presentation or collection)",
    "QUOTATION": "Quotation",
    "SUPPLIER_PO": "Purchase order to supplier",
    "BKG": "Booking confirmation",
    "BL_DRAFT": "Bill of lading (draft)",
    "BL": "Bill of lading",
    "AWB": "Air waybill",
    "CMR": "Road consignment note (CMR)",
    "CIM": "Rail consignment note (CIM)",
    "COO": "Certificate of origin (non-preferential)",
    "COO_PREF": "Certificate or statement of origin (preferential)",
    "HEALTH": "Health certificate",
    "PHYTO": "Phytosanitary certificate",
    "FUMIG": "Fumigation / ISPM 15 treatment certificate",
    "NWPD": "Non-wood packing declaration",
    "DGD": "Dangerous goods declaration",
    "SDS": "Safety data sheet",
    "COA": "Certificate of analysis",
    "INS": "Insurance certificate",
    "INSP": "Inspection certificate",
    "DRAFT": "Bill of exchange (draft)",
    "BC": "Beneficiary certificate",
    "EXPORT_DECL": "Export customs declaration",
    "IMPORT_DECL": "Import customs declaration",
    "ENS": "Entry summary declaration (ICS2)",
    "ISF": "Importer security filing (10+2)",
    "REACH_CONF": "REACH registration confirmation",
    "API_WC": "Written confirmation for active substances",
    "GMP_CERT": "GMP certificate",
    "ORGANIC_COI": "Organic certificate of inspection",
    "HALAL": "Halal certificate",
    "KC_CERT": "KC safety confirmation",
    "MILL_CERT": "Mill test certificate (melt and pour)",
    "SHIPPING_ADVICE": "Shipment advice",
    "OTHER": "Other document",
}

SOURCE_LABELS: Final[dict[str, str]] = {
    "MASTER": "master data",
    "BOOKING": "booking",
    "LC": "letter of credit",
    "PRESENTATION": "presentation",
    "CI": "invoice",
    "PI": "proforma invoice",
    "PL": "packing list",
    "SI": "shipping instructions",
    "VGM": "VGM declaration",
    "BL_DRAFT": "BL draft",
    "BL": "bill of lading",
    "AWB": "air waybill",
    "COO": "certificate of origin",
    "COO_PREF": "preferential origin certificate",
    "INS": "insurance certificate",
    "DGD": "DG declaration",
    "SDS": "safety data sheet",
    "EXPORT_DECL": "export declaration",
    "IMPORT_DECL": "import declaration",
    "ECTN": "cargo tracking note",
}

FIELD_LABELS: Final[dict[str, str]] = {
    "shipper.name": "shipper",
    "shipper.address": "shipper address",
    "consignee.text": "consignee",
    "notify.text": "notify party",
    "invoice.number": "invoice number",
    "invoice.date": "invoice date",
    "invoice.amount": "invoice amount",
    "invoice.amount_due": "amount due after the advance",
    "invoice.currency": "currency",
    "goods.description": "goods description",
    "goods.hs_code": "HS code",
    "goods.quantity": "quantity",
    "goods.packages_count": "number of packages",
    "goods.net_weight_kg": "net weight (kg)",
    "goods.gross_weight_kg": "gross weight (kg)",
    "goods.volume_cbm": "volume (cbm)",
    "goods.marks": "marks and numbers",
    "goods.origin_country": "country of origin",
    "container.numbers": "container numbers",
    "container.seals": "seal numbers",
    "container.equipment": "equipment",
    "transport.vessel": "vessel",
    "transport.voyage": "voyage",
    "transport.pol": "port of loading",
    "transport.pod": "port of discharge",
    "transport.etd": "departure date",
    "transport.eta": "arrival date",
    "transport.shipped_on_board_date": "on-board date",
    "transport.bl_number": "BL number",
    "transport.freight_terms": "freight terms",
    "transport.clean": "clean on board status",
    "transport.transhipment": "transhipment",
    "shipment.partial": "partial shipment",
    "lc.number": "LC number",
    "dg.un_number": "UN number",
    "dg.class": "IMO class",
    "dg.packing_group": "packing group",
    "incoterm": "Incoterm",
    "presentation.date": "presentation date",
}

RULES: Final[dict[str, str]] = {
    "always": "applies to every shipment in this pack",
    "trade_direction": "trade direction is {value}",
    "origin_country": "origin is {value}",
    "origin_region": "origin {country} is in {value}",
    "destination_country": "destination is {value}",
    "destination_region": "destination {country} is in {value}",
    "hs_prefix": "HS {code} is within {value}",
    "product_category": "product category is {value}",
    "product_flag": "goods are flagged {value}",
    "product_flag_none": "goods are not flagged {value}",
    "packing_material": "packing includes {value}",
    "payment_method": "payment terms are {value}",
    "incoterm": "Incoterm is {value}",
    "transport_mode": "transport is by {value}",
    "lc_present": "a letter of credit is in place",
    "lc_absent": "no letter of credit",
    "preference_claimed": "a trade-agreement preference is claimed",
    "preference_not_claimed": "no trade-agreement preference is claimed",
    "starter_unverified": "Starter rule: confirm it with your customs broker before relying on it.",
}

RULE_PACKS: Final[dict[str, str]] = {
    "not_found": "Rule pack not found.",
    "code_taken": "A rule pack with this code already exists.",
    "nothing_to_publish": "There is no draft to publish. Edit the pack first.",
    "published_immutable": "A published version can't be changed. Edit the pack to start a new draft.",
    "duplicate_rule_key": "Two rules use the same key: {key}.",
    "dependency_cycle": "Document dependencies form a loop: {cycle}.",
    "self_dependency": "A document can't depend on itself: {code}.",
    "archived": "This rule pack is archived.",
    "suggestion_not_found": "Rule suggestion not found.",
    "suggestion_decided": "This suggestion has already been decided.",
}

CHECKS: Final[dict[str, str]] = {
    "mismatch": "{subject} shows {field} {subject_value}; {reference} shows {reference_value}.",
    "fix_should_be": "{subject}: {field} {subject_value} should be {reference_value} as per {reference}.",
    "numeric_mismatch": (
        "{subject} shows {field} {subject_value}; {reference} shows {reference_value} "
        "(difference {difference}, allowed {allowed})."
    ),
    "set_mismatch": "{subject} {field} don't match {reference}: {detail}.",
    "set_missing": "missing {values}",
    "set_extra": "not in {reference}: {values}",
    "fix_set": "{subject}: {field} should be {reference_value} as per {reference}.",
    "missing_value": "{subject} has no {field}.",
    "fix_add_value": "{subject}: add the {field}.",
    "fix_add_value_as": "{subject}: add the {field} {reference_value} as per {reference}.",
    "fuzzy_mismatch": "{subject} {field} reads differently from {reference} ({similarity}% similar).",
    "fix_review": "{subject}: check the {field} against {reference}.",
    "unreadable": "{subject} {field} {subject_value} couldn't be read as {kind}.",
    "fix_unreadable": "{subject}: confirm the {field}.",
    "date_order": "{subject} {field} {subject_value} must be {relation} {other_field} {other_value}.",
    "fix_date_order": "{subject}: correct the {field} or the {other_field}.",
    "not_gte": "{subject} {field} {subject_value} is less than {other_field} {other_value}.",
    "not_lte": "{subject} {field} {subject_value} is more than {other_field} {other_value}.",
    "fix_consistency": "{subject}: correct the {field} or the {other_field}.",
    "equipment_mismatch": "{subject} equipment {subject_value} doesn't match {reference} {reference_value}.",
    "count_mismatch": "{subject} lists {count} containers; {reference} has {expected}.",
    "fix_count": "{subject}: list all {expected} containers as per {reference}.",
    "lc_amount_over": (
        "{subject} amount {currency} {subject_value} is over the LC amount {currency} {lc_amount} "
        "plus {tolerance}% tolerance (maximum {currency} {maximum})."
    ),
    "fix_lc_amount": (
        "{subject}: the amount can't exceed {currency} {maximum} (LC 32B/39A); reduce it or ask "
        "the buyer to amend the LC."
    ),
    "lc_currency": "{subject} currency {subject_value} differs from the LC currency {lc_value} (32B).",
    "fix_lc_currency": "{subject}: invoice in {lc_value} as per the LC (32B).",
    "lc_late_shipment": (
        "{subject} on-board date {subject_value} is after the LC latest shipment date {lc_value} (44C)."
    ),
    "fix_lc_late_shipment": "Ship by {lc_value}, or ask the buyer to extend 44C by amendment.",
    "lc_port": "{subject} {field} {subject_value} doesn't match the LC {tag} {lc_value}.",
    "fix_lc_port": "{subject}: {field} should be {lc_value} as per the LC ({tag}).",
    "lc_presentation_late": (
        "Documents had to be presented by {deadline} ({days} days after shipment on "
        "{subject_value}, within expiry {expiry}); it is now {as_of}."
    ),
    "fix_lc_presentation": "Present the documents now and ask the bank whether the buyer will waive the late presentation.",
    "lc_expired": "The LC expired on {lc_value}; it is now {as_of}.",
    "fix_lc_expired": "Ask the buyer to extend the LC expiry (31D) by amendment.",
    "lc_not_clean": "{subject} shows a clause declaring a defective condition of the goods or packaging.",
    "fix_lc_not_clean": "Ask the carrier for a clean on-board bill of lading (UCP 600 Art. 27).",
    "lc_transhipment": "{subject} shows transhipment but the LC does not allow it (43T).",
    "fix_lc_transhipment": "Ship direct or ask the buyer to allow transhipment by amendment.",
    "lc_partial": "{subject} shows a partial shipment but the LC does not allow it (43P).",
    "fix_lc_partial": "Ship the full quantity in one shipment or ask the buyer to allow partial shipments.",
    "lc_goods": "{subject} goods description doesn't correspond with the LC (45A): missing {words}.",
    "fix_lc_goods": "{subject}: describe the goods as in the LC (45A): {lc_value}.",
    "lc_number": "{subject} LC number {subject_value} differs from the LC {lc_value} (20).",
    "fix_lc_number": "{subject}: the LC number should be {lc_value}.",
}

LETTERS_OF_CREDIT: Final[dict[str, str]] = {
    "not_found": "Letter of credit not found.",
    "number_taken": "A letter of credit with number {number} already exists.",
    "unreadable": "We couldn't read this MT700: {reason}",
    "amendment_not_found": "LC amendment not found.",
    "amendment_decided": "This amendment has already been decided.",
    "amendment_empty": "This amendment changes nothing we can apply.",
    "discrepancy_not_found": "Discrepancy not found.",
    "discrepancy_not_open": "Only open discrepancies can be accepted or dismissed.",
    "check_run_not_found": "Check run not found.",
}

INTEGRATIONS: Final[dict[str, str]] = {
    "gmail": "Gmail",
    "gmail_description": "Read and send email from a Google Workspace or Gmail mailbox.",
    "outlook": "Outlook",
    "outlook_description": "Read and send email from a Microsoft 365 or Outlook mailbox.",
    "whatsapp": "WhatsApp Business",
    "whatsapp_description": (
        "Receive messages sent or forwarded to your business number. WhatsApp can't read "
        "personal chats or groups: forward what matters to the business number."
    ),
    "not_configured": "This connection isn't available yet. Contact support to turn it on.",
    "not_connected": "Connect this app first.",
}

RISK: Final[dict[str, str]] = {
    "lookalike_domain": "Sender's address looks like a known contact's, but isn't",
    "bank_detail_change": "Asks to pay a new bank account",
    "urgency_pressure": "Pushes for urgent action",
    "risky_attachment": "Attachment could be harmful",
    "prompt_injection": "Tries to give instructions to the AI",
    "suspected_phishing": "Looks like a phishing attempt",
    "held": "Held for review: no automation will act on this until someone checks it",
}

INBOX: Final[dict[str, str]] = {
    "thread_not_found": "We couldn't find that conversation.",
    "message_not_found": "We couldn't find that message.",
    "body_missing": "The text of this message isn't available.",
    "link_target_missing": "We couldn't find that shipment or order in your workspace.",
}

IMPORTS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that import.",
    "too_large": "This file is too large. Upload a file under {limit_mb} MB.",
    "too_many_rows": "This file has more than {limit} rows. Split it into smaller files.",
    "too_many_columns": "This file has more than {limit} columns.",
    "unsupported_type": "Upload an Excel (.xlsx) or CSV file.",
    "empty": "This file has no rows to import.",
    "unreadable": "We couldn't read this file. Save it as .xlsx or CSV and try again.",
    "already_done": "This import has already been completed.",
    "unknown_column": "Column {column} isn't in this file.",
    "field_not_allowed": "{field} can't be imported as part of {kind}.",
    "missing_required": "Map a column to {fields} before importing.",
    "mapped_summary": "Mapped {mapped} of {total} columns",
    "ambiguous_one": "'{header}' is ambiguous",
    "ambiguous_many": "{count} columns are ambiguous",
    "suggested_by_ai": "Suggested by AI",
    # Import wizard (ADR 0106, 0107).
    "missing_one_of": "Map a column to one of {fields} before importing.",
    "mapping_not_confirmed": "Confirm the column mapping first.",
    "row_not_found": "Row {row} isn't in this import.",
    "row_already_imported": "Row {row} has already been imported. Change the record itself.",
    "edit_field_not_allowed": "{field} isn't part of a {kind} import.",
    "in_file_row": "row {row} of this file",
    "validated_summary": "{valid} rows ready, {invalid} to fix, {duplicate} already exist",
    "completed_summary": "{created} imported, {invalid} to fix, {duplicate} already exist",
    "kind_forbidden": "Your role can't import {kind}.",
}

IMPORT_KIND_LABELS: Final[dict[str, str]] = {
    "parties": "parties",
    "products": "products",
    "contacts": "contacts",
    "price_lists": "price lists",
    "open_orders": "open orders",
    "open_shipments": "open shipments",
    "open_invoices": "open invoices",
    "open_realisations": "open realisation entries",
    "open_lcs": "open letters of credit",
}

# What each import column holds: the template header and the label of a row error's field.
# Every header is one the deterministic mapper recognises (tests/services/imports/test_kinds.py).
IMPORT_FIELD_LABELS: Final[dict[str, str]] = {
    "legal_name": "Company name",
    "display_name": "Short name",
    "roles": "Party type",
    "country": "Country",
    "tax_id": "Tax ID",
    "email": "Email",
    "website": "Website",
    "phone": "Phone",
    "whatsapp": "WhatsApp",
    "contact_name": "Contact person",
    "address_line1": "Address",
    "address_line2": "Address line 2",
    "city": "City",
    "region": "State or region",
    "postal_code": "Postal code",
    "default_currency": "Currency",
    "payment_terms_days": "Credit days",
    "notes": "Notes",
    "sku": "SKU",
    "name": "Product name",
    "description": "Description",
    "category": "Category",
    "hs_code": "HS code",
    "unit": "Unit",
    "net_weight_per_unit": "Net weight",
    "weight_unit": "Weight unit",
    "origin_country": "Country of origin",
    "default_packing": "Packing",
    "is_dg": "Dangerous goods",
    "title": "Job title",
    "is_primary": "Primary contact",
    "buyer": "Buyer",
    "buyer_tax_id": "Buyer tax ID",
    "currency": "Currency",
    "incoterm": "Incoterm",
    "incoterm_place": "Incoterm place",
    "price_list_name": "Price list",
    "valid_from": "Valid from",
    "valid_to": "Valid to",
    "countries": "Countries",
    "moq": "MOQ",
    "unit_price": "Unit price",
    "price_breaks": "Quantity breaks",
    "active": "Active",
    "order_number": "Order number",
    "customer_po_number": "Buyer PO number",
    "customer_po_date": "Buyer PO date",
    "pi_number": "PI number",
    "pi_date": "PI date",
    "payment_term": "Payment term",
    "payment_method": "Payment method",
    "latest_ship_date": "Latest shipment date",
    "quantity": "Quantity",
    "shipped_quantity": "Shipped quantity",
    "shipment_number": "Shipment number",
    "trade_direction": "Direction",
    "mode": "Mode",
    "pol": "Port of loading",
    "pod": "Port of discharge",
    "destination_country": "Destination country",
    "etd": "ETD",
    "eta": "ETA",
    "container_numbers": "Container numbers",
    "bl_number": "BL number",
    "ops_state": "Operations status",
    "documents_state": "Documents status",
    "money_state": "Money status",
    "regulatory_state": "Customs status",
    "invoice_number": "Invoice number",
    "invoice_date": "Invoice date",
    "due_date": "Due date",
    "invoice_amount": "Invoice amount",
    "outstanding_amount": "Outstanding amount",
    "fx_rate": "Exchange rate",
    "fx_rate_date": "Rate date",
    "realised_amount": "Realised amount",
    "realised_on": "Realised on",
    "payment_reference": "Payment reference",
    "realisation_stage": "Realisation stage",
    "stage_reference": "Stage reference",
    "stage_date": "Stage date",
    "declaration_number": "Export declaration number",
    "declaration_date": "Export declaration date",
    "lc_number": "LC number",
    "applicant": "Applicant",
    "issuing_bank": "Issuing bank",
    "lc_amount": "LC amount",
    "tolerance_plus": "Tolerance plus %",
    "tolerance_minus": "Tolerance minus %",
    "issue_date": "Issue date",
    "expiry_date": "Expiry date",
    "expiry_place": "Expiry place",
    "presentation_days": "Presentation days",
    "partial_shipments": "Partial shipments",
    "drawn_amount": "Drawn amount",
    "settled_amount": "Settled amount",
    "lc_status": "LC status",
    "ignore": "Don't import",
}

# Template notes ("What to enter"), per import kind and field.
IMPORT_FIELD_NOTES: Final[dict[str, dict[str, str]]] = {
    "parties": {
        "legal_name": "The registered name, as it appears on invoices.",
        "display_name": "A shorter name used on screens. Optional.",
        "roles": (
            "Customer, supplier, forwarder, CHA, bank, carrier, insurer, notify party or "
            "consignee. Separate several with commas; blank means other."
        ),
        "country": "The country's name or 2-letter code, like Germany or DE.",
        "tax_id": "VAT, GSTIN, EIN, TRN or another tax number. Its type is worked out from the country.",
        "email": "The main contact's email. Its domain helps match incoming mail to this party.",
        "website": "Optional.",
        "phone": "With the country code (+49 30 1234567), or a local number of the party's country.",
        "whatsapp": "A WhatsApp number, written like a phone number.",
        "contact_name": "The main contact. Becomes the party's primary contact.",
        "address_line1": "Street and number. The address is kept when the city is filled too.",
        "address_line2": "Optional.",
        "city": "The city of the address.",
        "region": "State, province or emirate. Optional.",
        "postal_code": "Optional.",
        "default_currency": "3-letter code, like USD or EUR.",
        "payment_terms_days": "Whole days of credit, 0 to 365.",
        "notes": "Anything else worth keeping. Optional.",
    },
    "products": {
        "sku": "Your item code. Must be unique; spaces become hyphens.",
        "name": "The product name used on quotations and invoices.",
        "description": "Optional.",
        "category": "Food, chemicals, textiles, engineering, pharma… Anything else becomes other.",
        "hs_code": "The tariff code, 4 to 12 digits (dots and spaces are fine). Keep leading zeros.",
        "unit": "Unit of sale: kg, pcs, MT, litre, box… or a UN/ECE code like KGM. Blank means pieces.",
        "net_weight_per_unit": "Net weight of one unit, a number like 25 or 0.5.",
        "weight_unit": "Unit of the net weight. Blank means kg.",
        "origin_country": "The country's name or 2-letter code.",
        "default_packing": "How it's usually packed, like 25 kg bags. Optional.",
        "is_dg": "Yes or no. Blank means no.",
    },
    "contacts": {
        "legal_name": (
            "The company this person works for, as it is named in EximFlow (or its short name). "
            "Use the tax ID instead when two companies share a name."
        ),
        "tax_id": "The company's tax ID. When given, it decides the company.",
        "country": "The company's country. Only needed to tell apart companies with the same name.",
        "contact_name": "The person's full name.",
        "title": "Job title or designation. Optional.",
        "email": "At least one of email, phone or WhatsApp.",
        "phone": "With the country code, or a local number of the company's country.",
        "whatsapp": "A WhatsApp number, written like a phone number.",
        "is_primary": "Yes makes this person the company's primary contact. Blank means no.",
        "notes": "Optional.",
    },
    "price_lists": {
        "price_list_name": "The list's name. Rows with the same name are lines of one list; fill the list's own columns on its first row.",
        "currency": "3-letter code of the list's prices, like USD or EUR.",
        "incoterm": "The prices' Incoterm, like FOB or CIF. Optional.",
        "incoterm_place": "The Incoterm's named place, like Nhava Sheva. Optional.",
        "valid_from": "First day the prices apply. A date, day first: 30/11/2026, 30-Nov-2026 or 2026-11-30. Blank means always.",
        "valid_to": "Last day the prices apply. Blank means until changed.",
        "buyer": "For a list agreed with one buyer: the buyer as named in your parties. Blank means for everyone.",
        "buyer_tax_id": "The buyer's tax ID. When given, it decides the buyer.",
        "countries": "For a list for some countries: names or 2-letter codes separated by commas. Optional.",
        "sku": "The product's SKU, as in your products.",
        "unit": "Unit the price is per (kg, MT, pcs…). Blank means the product's own unit.",
        "moq": "Minimum order quantity, in that unit. Optional.",
        "unit_price": "Price per unit, in the list's currency (up to 4 decimals).",
        "price_breaks": "Lower prices from a quantity up: 500=9.50; 1000=9.00. Optional.",
        "active": "Yes puts the list in use; no keeps it as a draft. Blank means yes.",
        "notes": "Optional.",
    },
    "open_orders": {
        "order_number": "The order's number. It stays its number in EximFlow. Rows with the same number are lines of one order; fill the order's own columns on its first row.",
        "buyer": "The buyer as named in your parties (or its short name). Use the tax ID instead when two companies share a name.",
        "buyer_tax_id": "The buyer's tax ID. When given, it decides the buyer.",
        "customer_po_number": "The buyer's purchase order number. Optional.",
        "customer_po_date": "Date of the buyer's PO. A date, day first: 30/11/2026, 30-Nov-2026 or 2026-11-30.",
        "pi_number": "The proforma invoice number already issued. Optional.",
        "pi_date": "Date of that proforma invoice.",
        "currency": "3-letter code of the order's prices.",
        "incoterm": "FOB, CIF, CFR, EXW, DAP…",
        "incoterm_place": "The Incoterm's named place. Optional.",
        "payment_term": "A payment term from Settings by its name, or the wording of the terms.",
        "payment_method": "Advance, LC at sight, LC usance, CAD, DP, DA or open account. Optional.",
        "latest_ship_date": "The latest date the order may ship. Optional.",
        "sku": "The product's SKU, as in your products.",
        "description": "The line's wording on documents. Blank means the product name.",
        "quantity": "The quantity ordered on this line.",
        "unit": "Unit of the quantity. Blank means the product's own unit.",
        "unit_price": "Price per unit, in the order's currency.",
        "shipped_quantity": "What already shipped on this line on shipments you are not importing. Blank means nothing.",
        "notes": "Optional.",
    },
    "open_shipments": {
        "shipment_number": "The shipment's file number. It stays its number in EximFlow. Rows with the same number are its cargo lines; fill the shipment's own columns on its first row.",
        "trade_direction": "Export or import. Blank means export.",
        "buyer": "The buyer as named in your parties (or its short name). Use the tax ID instead when two companies share a name.",
        "buyer_tax_id": "The buyer's tax ID. When given, it decides the buyer.",
        "order_number": "The sales order it ships, by its number in EximFlow. Optional.",
        "mode": "Sea, air, road, rail or multimodal. Blank means sea.",
        "pol": "Port of loading as a UN/LOCODE, like INNSA. Optional.",
        "pod": "Port of discharge as a UN/LOCODE, like DEHAM. Optional.",
        "origin_country": "The country's name or 2-letter code. Optional.",
        "destination_country": "The country's name or 2-letter code.",
        "incoterm": "FOB, CIF, CFR, EXW, DAP…",
        "incoterm_place": "The Incoterm's named place. Optional.",
        "payment_method": "Advance, LC at sight, LC usance, CAD, DP, DA or open account.",
        "etd": "Departure date (estimated or actual). Optional.",
        "eta": "Arrival date (estimated or actual). Optional.",
        "container_numbers": "Container numbers separated by commas, like MSCU1234566. Optional.",
        "bl_number": "The bill of lading (or air waybill) number. Optional.",
        "ops_state": "Where the cargo is: planning, booked, cargo ready, gated in, sailed, arrived or delivered.",
        "documents_state": "Not started, in progress, approved or released. Blank means not started.",
        "money_state": "Not invoiced, invoiced, partly paid or paid. Blank means not invoiced.",
        "regulatory_state": "Not started, filed, cleared, post shipment, complete or not applicable. An export that sailed has cleared customs.",
        "sku": "A cargo line: the product's SKU. Leave the line columns blank for a shipment without lines.",
        "quantity": "The line's quantity.",
        "unit": "Unit of the quantity. Blank means the product's own unit.",
        "notes": "Optional.",
    },
    "open_invoices": {
        "invoice_number": "The invoice's number. It stays its number in EximFlow.",
        "buyer": "The buyer as named in your parties (or its short name). Use the tax ID instead when two companies share a name.",
        "buyer_tax_id": "The buyer's tax ID. When given, it decides the buyer.",
        "order_number": "The sales order invoiced, by its number in EximFlow. Optional.",
        "shipment_number": "The shipment invoiced, by its number in EximFlow. Optional.",
        "currency": "3-letter code of the invoice.",
        "invoice_date": "The invoice date. A date, day first: 30/11/2026, 30-Nov-2026 or 2026-11-30.",
        "due_date": "When payment is due. Blank means invoice date plus credit days.",
        "payment_terms_days": "Days of credit when there is no due date. Blank means the buyer's terms.",
        "invoice_amount": "The invoice total, in its currency.",
        "outstanding_amount": "What is still unpaid today (0 for a paid invoice still awaiting realisation).",
        "customer_po_number": "The reference the buyer pays against. Optional.",
        "fx_rate": "Today's rate: 1 unit of the invoice currency in your base currency. Optional; recorded as an exchange rate.",
        "fx_rate_date": "The rate's date. Blank means today.",
        "notes": "Optional.",
    },
    "open_realisations": {
        "invoice_number": "The invoice the proceeds belong to, by its number in EximFlow.",
        "realised_amount": "The amount received, in the invoice's currency.",
        "realised_on": "When the payment was received. A date, day first: 30/11/2026, 30-Nov-2026 or 2026-11-30.",
        "payment_reference": "The bank's reference of the payment. Optional.",
        "realisation_stage": "The last step done, as your country pack names it (for India: bank advice or e-BRC filed).",
        "stage_reference": "That step's reference, like the FIRA or IRM number. Optional.",
        "stage_date": "When that step was done. Blank means the payment date.",
        "declaration_number": "The export declaration the proceeds belong to (in India the shipping bill). Optional.",
        "declaration_date": "That declaration's date. Optional.",
    },
    "open_lcs": {
        "lc_number": "The LC number (MT700 field 20).",
        "applicant": "The applicant (usually the buyer) as written on the LC. Optional.",
        "issuing_bank": "The issuing bank. Optional.",
        "currency": "3-letter code of the LC.",
        "lc_amount": "The LC amount (field 32B).",
        "tolerance_plus": "Plus tolerance in percent (field 39A). Optional.",
        "tolerance_minus": "Minus tolerance in percent. Optional.",
        "issue_date": "The issue date. Optional. A date, day first: 30/11/2026, 30-Nov-2026 or 2026-11-30.",
        "expiry_date": "The expiry date (field 31D).",
        "expiry_place": "The place of expiry. Optional.",
        "latest_ship_date": "The latest shipment date (field 44C). Optional.",
        "presentation_days": "Days to present documents after shipment. Blank means 21.",
        "partial_shipments": "Allowed or not allowed. Optional.",
        "drawn_amount": "What was already drawn under the LC. Blank means nothing.",
        "settled_amount": "What of that the bank already paid. Blank means nothing.",
        "lc_status": "Received, under review, accepted or utilized. Blank means accepted.",
        "order_number": "The sales order it covers, by its number in EximFlow. Optional.",
        "shipment_number": "The shipment it covers, by its number in EximFlow. Optional.",
    },
}

# Row errors of an import (ADR 0106). `{label}` is the field's label; validators' own codes use
# VALIDATION_MESSAGES instead.
IMPORT_ROW_ERRORS: Final[dict[str, str]] = {
    "required": "{label} is empty.",
    "too_long": "{label} is longer than {limit} characters.",
    "invalid": "{label} isn't valid: {detail}",
    "country_unknown": "We don't recognise the country '{value}'. Use its name or 2-letter code.",
    "unit_unknown": "We don't recognise the unit '{value}'. Use kg, pcs, MT, litre or a UN/ECE code.",
    "role_unknown": (
        "We don't recognise the party type '{value}'. Use customer, supplier, forwarder, CHA, "
        "bank, carrier or insurer."
    ),
    "not_yes_no": "{label} must be yes or no, not '{value}'.",
    "not_a_number": "{label} must be a number, not '{value}'.",
    "out_of_range": "{label} must be between {low} and {high}.",
    "template_example": "This is the template's example row. Replace it with your data or delete it.",
    "party_not_found": "No company in your parties matches '{value}'.",
    "party_ambiguous": (
        "{count} companies match '{value}'. Add the tax ID or the country to choose one."
    ),
    "party_archived": "'{value}' is archived. Restore it before adding contacts.",
    "contact_unreachable": "Add an email, phone or WhatsApp number for this contact.",
    "not_created": "This row couldn't be imported: {detail}",
    "row_invalid": "This row isn't valid.",
    # Open balances (ADR 0112).
    "date_invalid": "{label} '{value}' isn't a date. Write it like 30/11/2026 or 2026-11-30.",
    "date_month_first": (
        "{label} '{value}' looks month first. Write the day first (30/11/2026) or as 2026-11-30."
    ),
    "number_ambiguous": (
        "{label} '{value}' could be a decimal or a thousand. Write it without thousands "
        "separators (12500) or with a point for decimals (12.5)."
    ),
    "not_positive": "{label} must be more than 0, not '{value}'.",
    "amount_precision": "{label} '{value}' has more decimals than {currency} allows.",
    "breaks_invalid": (
        "{label} '{value}' isn't readable. Write quantity=price pairs separated by semicolons, "
        "like 500=9.50; 1000=9.00 (up to {limit})."
    ),
    "container_invalid": "'{value}' isn't a valid container number (4 letters, 7 digits).",
    "breaks_below_moq": "Quantity breaks must start above the MOQ ({moq}).",
    "choice_unknown": "{label} '{value}' isn't one we know. {choices}",
    "currency_unknown": "'{value}' isn't a currency code we know. Use a 3-letter code like USD.",
    "incoterm_unknown": "'{value}' isn't an Incoterm. Use FOB, CIF, CFR, EXW, DAP…",
    "port_unknown": "'{value}' isn't a UN/LOCODE (5 characters, like INNSA).",
    "buyer_archived": "'{value}' is archived. Restore it before importing its {what}.",
    "buyer_role": "'{value}' isn't a {role} in your parties. Add that role to it first.",
    "product_not_found": "No product has the SKU '{value}'.",
    "product_archived": "The product '{value}' is archived. Restore it first.",
    "unit_not_convertible": "'{value}' can't be converted to the product's unit ({unit}).",
    "order_not_found": "No sales order is numbered '{value}'. Import the open orders first.",
    "order_line_not_found": (
        "Order {order} has no line for '{value}' in a unit that converts. Add it to the order first."
    ),
    "order_line_ambiguous": "Order {order} has {count} lines for '{value}'. Split the cargo by hand.",
    "order_other_buyer": "Order {order} is for another buyer.",
    "order_currency": "Order {order} is in {currency}.",
    "order_not_invoiceable": "Order {order} isn't confirmed yet; invoice a confirmed order.",
    "shipment_other_order": "Shipment {shipment} belongs to another order.",
    "invoice_cancelled": "Invoice {invoice} is cancelled.",
    "order_closed": "Order {order} is {status}.",
    "shipment_not_found": "No shipment is numbered '{value}'. Import the open shipments first.",
    "shipment_other_buyer": "Shipment {shipment} is for another buyer.",
    "invoice_not_found": "No invoice is numbered '{value}'. Import the open invoices first.",
    "invoice_not_settled": (
        "Only {available} of invoice {invoice} was paid before the import and isn't realised yet."
    ),
    "invoice_direction": "Your country pack doesn't track realisation for invoice {invoice}.",
    "stage_unknown": "'{value}' isn't a realisation stage. Use one of: {stages}.",
    "stage_complete": "'{value}' is the last stage: a complete entry isn't open. Leave it out.",
    "number_taken": "'{value}' already exists.",
    "number_in_series": (
        "'{value}' could still be issued by your {series} numbering (next {next_number}). Raise "
        "its next number in Settings, Numbering first, so the two never collide."
    ),
    "group_mismatch": (
        "{label} '{value}' differs from row {row}, the first row of this {what} ('{first}')."
    ),
    "group_has_errors": "Fix row {rows} first: this {what} is imported with all its rows.",
    "group_already_imported": (
        "This {what} was already imported. Add the line on the record itself."
    ),
    "line_duplicate": "Row {row} has the same product and unit in this {what}.",
    "nothing_open": "Every line has shipped in full, so this order isn't open.",
    "shipped_above_ordered": "Shipped quantity is more than the quantity ordered.",
    "outstanding_above_total": "The outstanding amount is more than the invoice amount.",
    "settled_above_drawn": "Settled is more than drawn.",
    "drawn_above_maximum": "Drawn is more than the LC allows ({maximum}).",
    "date_order": "{label} can't be before {other}.",
    "state_unknown": "'{value}' isn't a {track} status. Use one of: {states}.",
    "state_not_available": "{label} '{value}' doesn't apply here: {why}",
    "states_conflict": "{label} doesn't fit the other statuses: {why}",
    "fx_same_currency": "The invoice is in your base currency; leave the exchange rate empty.",
    "fx_rate_conflict": (
        "A rate of {rate} is already recorded for {pair} on {date}. Use it or leave this empty."
    ),
    "lc_status_unknown": "'{value}' isn't an open LC status. Use received, under review, accepted or utilized.",
    "realisation_duplicate": "Row {row} is the same realisation entry.",
}

# Why a row is a duplicate; `{other}` names the existing record or "row 2 of this file".
IMPORT_DUPLICATE_REASONS: Final[dict[str, str]] = {
    "tax_id": "Same tax ID as {other}",
    "email_domain": "Same email domain as {other}",
    "name": "Similar name to {other}",
    "sku": "Same SKU as {other}",
    "product": "Same product as {other}",
    "contact_email": "Same email as {other}",
    "contact_phone": "Same phone number as {other}",
    "price_list_name": "Same name as price list {other}",
    "order_number": "Same number as sales order {other}",
    "shipment_number": "Same number as shipment {other}",
    "invoice_number": "Same number as invoice {other}",
    "lc_number": "Same number as LC {other}",
    "realisation": "Same entry as {other}",
}

# Why an imported shipment's statuses don't fit together (ADR 0113 §3), by the requirement code.
OPENING_STATE_CONFLICTS: Final[dict[str, str]] = {
    "track:regulatory:cleared": (
        "cargo that sailed (export) or was delivered (import) has cleared customs. Set the "
        "customs status to cleared or later."
    ),
    "track:ops:sailed": (
        "documents released or customs post-shipment mean the cargo sailed. Set the operations "
        "status to sailed or later."
    ),
    "track:money:realised": "customs complete needs the proceeds realised first.",
    "money_realised": "your country pack doesn't realise proceeds for this direction.",
}

# Template intros per kind where a row is a line, not a record (ADR 0112 §2).
IMPORT_TEMPLATE_INTROS: Final[dict[str, str]] = {
    "price_lists": (
        "One row per price line from row 3 on; rows with the same price list name make one "
        "list. Fill the list's own columns (currency, validity, buyer) on its first row. Delete "
        "the example in row 2."
    ),
    "open_orders": (
        "One row per order line from row 3 on; rows with the same order number make one "
        "order. Fill the order's own columns (buyer, currency, Incoterm) on its first row. "
        "Import your parties and products first. Delete the example in row 2."
    ),
    "open_shipments": (
        "One row per cargo line from row 3 on; rows with the same shipment number make one "
        "shipment. Fill the shipment's own columns on its first row. Import your open orders "
        "first. Delete the example in row 2."
    ),
}

# Records created as opening balances (ADR 0112-0114): what the target modules say.
OPENING_BALANCES: Final[dict[str, str]] = {
    "imported_summary": "Imported as an opening balance from {filename}",
    "order_number_taken": "A sales order numbered {number} already exists.",
    "pi_number_taken": "PI number {number} is already on another sales order.",
    "shipped_above_ordered": "Line {line} shipped more than was ordered.",
    "order_not_open": (
        "Order {number} has shipped in full. Only orders with something left to ship are open."
    ),
    "opening_balance_refused": (
        "An opening balance is set once, on a new shipment whose tracks haven't moved yet."
    ),
    "opening_states_conflict": "These track states don't fit together: {conflicts}.",
    "shipment_number_taken": "A shipment numbered {number} already exists.",
    "invoice_number_taken": "An invoice numbered {number} already exists.",
    "outstanding_above_total": "The outstanding amount can't be more than the invoice amount.",
    "invoice_dates": "The due date can't be before the invoice date.",
    "realisation_not_tracked": (
        "Your country pack doesn't track the realisation of {direction} proceeds."
    ),
    "realisation_invoice_status": "Realisation entries are recorded for issued invoices only.",
    "realisation_above_settled": (
        "Only {amount} of invoice {number} was paid before the import and isn't realised yet."
    ),
    "realisation_stage_unknown": "{stage} isn't a realisation stage of your country pack.",
    "realisation_complete": "An entry at its last stage is complete, not open.",
    "lc_drawn_above_maximum": "Drawn {drawn} is more than this LC allows ({maximum}).",
    "lc_settled_above_drawn": "Settled can't be more than drawn.",
    "fx_rate_conflict": (
        "A {base}/{quote} rate of {rate} is already recorded for {date}. Use that rate or leave "
        "the rate empty."
    ),
}

# The downloadable import templates (ADR 0106).
IMPORT_TEMPLATES: Final[dict[str, str]] = {
    "notes_sheet": "Notes",
    "column": "Column",
    "required": "Required",
    "what_to_enter": "What to enter",
    "example": "Example",
    "yes": "Yes",
    "no": "",
    "intro": (
        "Fill one row per record from row 3 on, and delete the example in row 2. "
        "Keep the headers; columns you don't need can be left empty."
    ),
}


# Deterministic validator messages, keyed by `app.validators.codes.ValidationCode` values.
# `{placeholders}` are filled by the validator; every code must have an entry (tested).
VALIDATION_MESSAGES: Final[dict[str, str]] = {
    "required": "{field} is required.",
    "container.format": "A container number is 4 letters followed by 7 digits.",
    "container.category": "The 4th letter of a container number must be U, J or Z.",
    "container.check_digit": "The container number's check digit should be {expected}, not {actual}.",
    "container.check_digit_ten": "This container serial gives check digit 10, which ISO 6346 advises against; please confirm the number.",
    "container.type_format": "A container size/type code has 4 characters, like 22G1 or 45R1.",
    "container.type_unknown": "Container size/type code {code} is not recognised.",
    "locode.format": "A UN/LOCODE is a 2-letter country code and 3 letters or digits 2-9.",
    "locode.country": "{country} is not a country code, so {locode} can't be a UN/LOCODE.",
    "locode.unknown": "{locode} is not in the UN/LOCODE list.",
    "country.format": "Use a 2-letter or 3-letter ISO country code.",
    "country.unknown": "{code} is not an ISO country code.",
    "currency.format": "Use a 3-letter ISO currency code, like USD.",
    "currency.unknown": "{code} is not an ISO currency code.",
    "currency.not_tradable": "{code} is not a currency that amounts can be invoiced in.",
    "currency.precision": "{currency} amounts have at most {digits} decimal places.",
    "currency.mismatch": "Documents use different currencies: {currencies}.",
    "hs.format": "A tariff code contains digits only (dots and spaces are fine).",
    "hs.length": "{schedule} codes have {expected} digits; this one has {actual}.",
    "hs.chapter": "Chapter {chapter} does not exist in the Harmonized System.",
    "hs.implausible": "Chapter {chapter} does not usually cover {category}; please check the code.",
    "cas.format": "A CAS number has 2-7 digits, 2 digits and a check digit, like 67-64-1.",
    "cas.check_digit": "The CAS number's check digit should be {expected}, not {actual}.",
    "iban.format": "An IBAN starts with a 2-letter country code and 2 check digits.",
    "iban.country": "{country} does not use IBANs.",
    "iban.length": "IBANs from {country} have {expected} characters; this one has {actual}.",
    "iban.bban_format": "The account part of this {country} IBAN is not in the expected format.",
    "iban.checksum": "The IBAN check digits don't match; please re-check the number.",
    "bic.format": "A SWIFT/BIC code has 8 or 11 letters and digits.",
    "bic.country": "{country} in this SWIFT/BIC code is not a country code.",
    "bic.country_mismatch": "This SWIFT/BIC code is for {actual}, but the account is in {expected}.",
    "bic.test": "This SWIFT/BIC code is a test code and can't receive payments.",
    "dg.un_number_format": "A UN number is 4 digits, like UN 1263.",
    "dg.class_format": "Hazard class {value} is not a valid class (1.1 to 9).",
    "dg.packing_group_format": "Packing group must be I, II or III.",
    "dg.unknown_un_number": "{un_number} is not in the dangerous goods list.",
    "dg.class_mismatch": "{un_number} is class {expected}, not {actual}.",
    "dg.packing_group_mismatch": "{un_number} is packing group {expected}, not {actual}.",
    "dg.packing_group_not_applicable": "{un_number} (class {dg_class}) has no packing group.",
    "dg.packing_group_required": "{un_number} needs a packing group ({expected}).",
    "incoterm.unknown": "{term} is not an Incoterms 2020 rule.",
    "incoterm.legacy": "{term} is not in Incoterms 2020; use {replacement}.",
    "incoterm.place_required": "{term} needs a named place.",
    "incoterm.port_required": "{term} needs a named port, not an inland place.",
    "incoterm.sea_only": "{term} is for sea and inland waterway transport only; use {replacement} for {mode}.",
    "incoterm.container_hint": "For containers, {replacement} usually fits better than {term}.",
    "date.etd_after_eta": "Departure ({etd}) is after arrival ({eta}).",
    "date.issue_after_shipment": "The document date ({issued}) is after the shipment date ({shipped}).",
    "date.lc_shipment_after_expiry": "The LC's latest shipment date ({latest}) is after its expiry ({expiry}).",
    "date.lc_issue_after_shipment": "The LC was issued ({issued}) after its latest shipment date ({latest}).",
    "date.shipment_after_lc_latest": "Shipment ({shipped}) is after the LC's latest shipment date ({latest}).",
    "date.presentation_late": "Documents presented on {presented} are later than {deadline} ({days} days after shipment).",
    "date.presentation_after_expiry": "Documents presented on {presented} are after the LC expiry ({expiry}).",
    "date.presentation_before_shipment": "Documents presented on {presented} are before the shipment date ({shipped}).",
    "number.not_decimal": "{field} must be an exact number.",
    "number.negative": "{field} can't be negative.",
    "amount.line_total_mismatch": "Line total {stated} should be {expected} ({quantity} x {price}).",
    "amount.invoice_total_mismatch": "Invoice total {stated} should be {expected}.",
    "amount.freight_not_expected": "Freight is charged on a {term} invoice, but {term} excludes main carriage.",
    "amount.insurance_not_expected": "Insurance is charged on a {term} invoice, but {term} excludes insurance.",
    "weight.gross_below_net": "Gross weight ({gross}) is less than net weight ({net}).",
    "weight.net_mismatch": "Net weight {stated} doesn't match {packages} packages x {unit_weight} = {expected}.",
    "weight.vgm_too_low": "VGM {vgm} is less than cargo plus tare ({expected}).",
    "unit.unknown": "{unit} is not a recognised unit.",
    "unit.ambiguous": "{unit} is ambiguous; use {options}.",
    "unit.incompatible": "Can't convert {from_unit} to {to_unit}.",
    "contact.phone_invalid": "This is not a valid phone number.",
    "contact.phone_region_required": "Add the country code (like +91) to this phone number.",
    "contact.email_invalid": "This is not a valid email address.",
    "tax_id.format": "This {name} is not in the expected format ({hint}).",
    "tax_id.checksum": "This {name} has a wrong check character; please re-check the number.",
    "tax_id.prefix": "This {name} starts with {prefix}, which is not issued.",
    "tax_id.type_unknown": "{tax_id_type} is not a tax id used in {country}.",
    "registration.type_unknown": "{registration_type} is not a registration used in {country}.",
}


class _Blank(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def validation_message(code: str, params: dict[str, str] | None = None) -> str:
    """Render a validator message; unknown placeholders stay visible instead of raising."""
    template = VALIDATION_MESSAGES.get(code, code)
    return template.format_map(_Blank(params or {}))


FIELD_GROUPS: Final[dict[str, str]] = {
    "parties": "Parties",
    "references": "References",
    "commercial": "Commercial terms",
    "goods": "Goods",
    "lines": "Goods lines",
    "transport": "Transport",
    "equipment": "Containers",
    "dangerous_goods": "Dangerous goods",
    "certificate": "Certificate",
    "insurance": "Insurance",
    "letter_of_credit": "Letter of credit",
    "payment": "Payment",
    "customs": "Customs",
}

DOCUMENTS: Final[dict[str, str]] = {
    "not_found": "Document not found.",
    "approved": "Approved {name}",
    "review_rejected": "Sent back {name}: {reason}",
    "review_not_current": "Only the latest version of a document can be reviewed.",
    "review_reason": "Say why the document is sent back.",
    "empty_file": "The file is empty.",
    "too_large": "The file is larger than {limit_mb} MB. Split it or compress it and try again.",
    "unsupported_type": "Upload a PDF, PNG, JPEG or TIFF file.",
    "rejected": "This file was blocked by the virus scan.",
    "unknown_type": "We don't know the document type {code}.",
    "newer_version_exists": "A newer version of this document exists. Upload against that one.",
    "subject_mismatch": "A new version must stay on the same shipment or order as the one it replaces.",
    "page_not_found": "This page doesn't exist.",
    "page_not_ready": "This page isn't ready yet. Try again in a moment.",
    "field_unknown": "There's no field called {key}.",
    "field_not_found": "This field hasn't been read from the document.",
    "row_required": "Say which row of the table this value belongs to.",
    "row_not_allowed": "This field isn't part of a table, so it has no rows.",
    "render_failed": "We couldn't prepare the pages of this file.",
    "uploaded": "Uploaded {name}",
    "uploaded_version": "Uploaded version {version} of {name}",
    "corrected": "Corrected {label}",
    "confirmed": "Confirmed {label}",
    "read_fields": "Read {count} fields from {name}",
}


# ---------------------------------------------------------------- document reading and check

EXTRACTION: Final[dict[str, str]] = {
    "not_rendered": "This document's pages aren't ready yet. Try again in a moment.",
    "generated": "Documents drafted by EximFlow are built from your records, so there is nothing to read.",
    "run_not_found": "This document hasn't been read yet.",
    "threshold_not_found": "There's no auto-accept threshold for {key}.",
    "threshold_too_low": "An auto-accept threshold must be at least {minimum}.",
    "threshold_set": "Set the auto-accept threshold for {label} to {threshold}",
    "threshold_removed": "Removed the auto-accept threshold for {label}; its values now need review",
    "calibrated": "Calibrated auto-accept thresholds for {count} field types",
    "queued": "Queued AI reading of {name}",
}

CHECK_WORKFLOW: Final[dict[str, str]] = {
    "shipment_not_found": "Shipment not found.",
    "ai_review_title": "AI analysis",
    "correction_summary": "Request a correction of the {document} for {shipment}",
    "correction_subject": "Correction needed: {document} for {shipment}",
    "correction_greeting": "Hello,",
    "correction_intro": (
        "Please correct the {document} for our shipment {shipment}. Our document check found:"
    ),
    "correction_closing": "Please send the corrected {document}. Thank you.",
    "correction_trigger": "Document check found {count} blocking issues on the {document}.",
    "correction_reasoning": (
        "The issues were found by deterministic check rules comparing the {document} with our "
        "records and the other documents of {shipment}."
    ),
    "correction_if_approved": (
        "The request goes to {party} by {channel}; the check runs again when the corrected "
        "document arrives."
    ),
    "skip_no_recipient": "No contact in your records for this document's issuer.",
    "skip_internal": "This is our own document: fix it in EximFlow, no request is needed.",
    "skip_no_contact": (
        "The forwarder or carrier in your records has no contact with an email address or "
        "WhatsApp number."
    ),
}


# ---------------------------------------------------------------- approvals and automations

ACTION_LABELS: Final[dict[str, str]] = {
    "send_message": "Send a message",
    "send_reminder": "Send a reminder",
    "send_document": "Send a document",
    "send_buyer_update": "Send a shipment update to the buyer",
    "request_amendment": "Request a correction",
    "send_payment_reminder": "Send a payment reminder",
    "submit_shipping_instructions": "Submit shipping instructions",
    "finalize_document": "Finalize a document",
    "select_freight_quote": "Choose a freight quote",
    "move_money": "Move money",
    "change_bank_details": "Change bank details",
    "government_filing": "File with a government system",
    "accept_lc_amendment": "Accept an LC amendment",
    "change_buyer_commitment": "Change price, quantity or dates agreed with the buyer",
    "delete_data": "Delete data",
    "confirm_memory": "Remember a fact learned by AI",
    "adopt_rule": "Add a suggested document rule",
    "apply_record_change": "Update a record with what AI read",
}

RECIPIENT_CLASS_LABELS: Final[dict[str, str]] = {
    "regular_forwarder": "Forwarders and logistics partners",
    "customer": "Customers",
    "supplier": "Suppliers",
    "bank": "Banks",
    "government": "Government systems",
    "new_recipient": "New recipients",
    "other": "Internal",
}

LEVEL_LABELS: Final[dict[str, str]] = {
    "always_ask": "Always ask",
    "ask_if_unsure": "Ask if unsure",
    "act_then_tell": "Act, then tell me",
}

APPROVAL_STATUS_LABELS: Final[dict[str, str]] = {
    "pending": "Waiting for you",
    "approved": "Approved",
    "edited_and_approved": "Edited and approved",
    "rejected": "Rejected",
    "expired": "Expired",
    "cancelled": "Undone",
}

ROUTE_REASON_LABELS: Final[dict[str, str]] = {
    "never_automatic": "This always needs a person's approval.",
    "first_contact": "This is the first message to this recipient.",
    "sensitive_recipient": "Messages to this recipient always need approval.",
    "risk_flags": "Suggested by AI, with something to check first.",
    "no_policy": "You haven't allowed this to run on its own.",
    "policy_mismatch": "You haven't allowed this to run on its own.",
    "always_ask": "You asked to approve these yourself.",
    "low_confidence": "The AI isn't sure enough to do this on its own.",
    "conditions_not_met": "This falls outside what you allowed to run on its own.",
    "policy_allows": "Done for you, as you allowed.",
    "sent_by_person": "Written and sent by a person.",
    "allowance_exhausted": (
        "This month's allowance for automatic actions is used up, so this waits for you."
    ),
}

SCAN_FINDING_LABELS: Final[dict[str, str]] = {
    "other_customer_price": "Mentions a price quoted to another customer",
    "bank_details_to_non_bank": "Contains bank details, and the recipient isn't a bank",
    "unexpected_link": "Contains a link to an unknown website",
    "injected_instructions": "Contains text that reads like instructions to the AI",
    "copied_instructions": "Copies instructions from the message it replies to",
    "first_contact": "First message to this recipient",
    "scan_blocked": "Blocked by the outbound check",
    "blocking_discrepancy": "The document check found a blocking discrepancy",
    "quiet_hours": "Drafted outside the recipient's working hours",
    "chat_draft": "Drafted in Purser at your request",
    "untrusted_context": "Drafted after reading outside messages or documents: check it closely",
}

LEVEL_SUGGESTIONS: Final[dict[str, str]] = {
    "raise": 'You approved the last {count} without changes. Let it run as "{level}"?',
    "lower": 'You rejected the last one. Switch to "{level}"?',
}

ACTIVITY: Final[dict[str, str]] = {
    "approval_created": "Suggested by AI: {summary}",
    "approval_auto": "Done for you: {summary}",
    "approval_approved": "Approved: {summary}",
    "approval_rejected": "Rejected: {summary}",
    "approval_expired": "Expired before anyone decided: {summary}",
    "approval_undone": "Undone: {summary}",
    "approval_sent_by_person": "Sent by a person: {summary}",
    "approval_cancelled": "Closed without sending: {summary}",
    "policy_updated": '{automation} now set to "{level}" for {action}',
    "message_sent": "Sent: {summary}",
    "message_failed": "Couldn't send: {summary}",
    "action_done": "Done: {summary}",
    "timer_parked": "Stopped retrying {what} after {attempts} failed attempts. Check it.",
}

TIMER_KIND_LABELS: Final[dict[str, str]] = {
    "desk.wake": "a desk's next look at a record",
    "shipment.cutoff_reminder": "a cut-off reminder",
    "approval.expire": "an approval expiry",
    "quotation.expire": "a quotation expiry",
    "registration.expiry": "a registration renewal reminder",
}

# What a non-message outbox item does, when it carries no summary of its own.
OUTBOX_KIND_LABELS: Final[dict[str, str]] = {
    "integration.disconnect": "Revoke a disconnected app's access",
    "auth.invitation.create": "Send an invitation",
    "auth.invitation.revoke": "Revoke an invitation",
    "auth.membership.remove": "Remove a member from sign-in",
}

APPROVAL_ERRORS: Final[dict[str, str]] = {
    "not_found": "Approval not found.",
    "already_decided": "Someone already decided this one. Reload to see what happened.",
    "expired": "This approval expired before it was decided.",
    "over_limit": "This is above your approval limit. Ask someone with a higher limit.",
    "limit_currency": "Your approval limit is in another currency. Ask someone who can approve {currency}.",
    "allow_similar_role": "Only an owner or admin can allow this to run on its own.",
    "allow_similar_never": "This kind of action always needs a person's approval.",
    "blocked": "This can't be sent as it is: {reasons}. Edit it first.",
    "edit_not_allowed": "These details can't be edited here: {fields}.",
    "recipient_gone": "The recipient is no longer in your contacts. Reject this and draft it again.",
    "recipient_no_address": "{name} has no {channel} address in your contacts.",
    "outbox_not_found": "Nothing to undo.",
    "undo_closed": "Too late to undo: it has already been sent or the undo window has closed.",
    "policy_not_allowed": "This can't be set to run on its own: {reason}",
    "automation_unknown": "Unknown automation.",
    "action_not_in_automation": "{automation} doesn't do this kind of action.",
    "no_applier": "This can't be approved from here. Open it where it was suggested.",
}

OUTBOX_ERRORS: Final[dict[str, str]] = {
    "quiet_hours": "Waiting for the recipient's working hours.",
    "rate_limited": "Waiting: many messages to this recipient recently.",
    "collection_disputed": "Resolve the open claim or case before following up on payment.",
    "bank_advice_changed": "Check the latest remittance and bank details before contacting the bank.",
    "quotation_changed": "Check the quotation and generate a current document before sending.",
    "transport_changed": "Check the latest transport document before contacting the forwarder.",
    "quotation_closed": "Review the quotation. It is no longer awaiting a buyer response or has expired.",
    "collection_changed": "The invoice or balance changed. Review the latest invoice before contacting the buyer.",
    "commitment_closed": "This follow-up has ended or is no longer available.",
    "thread_held": "Sending stopped because the conversation is on hold or its approval could not be verified.",
    "channel_disabled": "Channel disabled. This message was not sent.",
    "recipient_changed": "Not sent: the recipient's contact details changed after approval.",
    # Notification emails to members, re-checked when sent (ADR 0076, amendment 1).
    "member_inactive": "Not sent: the person is no longer an active member of this workspace.",
    "member_email_changed": "Not sent: the person's email address changed after this was queued.",
    "member_no_access": "Not sent: the person can no longer see this kind of record.",
    "blocked": "Not sent: the outbound check found a problem.",
    "no_handler": "Not sent: nothing can carry out this kind of action yet.",
    "refused": "Not done: the conditions changed after approval.",
    "rate_limiter_down": "Waiting: send limits can't be checked right now.",
    "no_connection": "Not sent: connect an email or WhatsApp account in Integrations first.",
    "channel_unsupported": "Not sent: this channel can't send messages yet.",
    # Older items only: attachments and template variables are sent since ADR 0108.
    "attachments_unsupported": "Not sent: sending attachments isn't available yet.",
    "one_recipient_only": "Not sent: a WhatsApp message goes to one number at a time.",
    "template_parameters_unsupported": (
        "Not sent: WhatsApp templates with variables can't be sent yet. Use one without."
    ),
    "one_attachment_only": "Not sent: a WhatsApp message can carry one file.",
    "whatsapp_file_outside_window": (
        "Not sent: files go on WhatsApp only within 24 hours of the contact's last message."
    ),
    "caption_too_long": "Not sent: a WhatsApp file's message is at most 1,024 characters.",
    "attachment_unavailable": (
        "Not sent: an attached document can't be read any more. Attach it again."
    ),
    "attachments_too_large": (
        "Not sent: the attachments are too large for this account. Send fewer or smaller files."
    ),
    "costs_hidden": (
        "Not sent: the person who sent this can no longer see a supplier-cost document it attaches."
    ),
    "attachment_type_unsupported": (
        "Not sent: WhatsApp takes PDF, Word, Excel and PowerPoint files and JPEG or PNG images."
    ),
    "provider_rejected": "Not sent: the email or WhatsApp service refused it.",
    "provider_unavailable": "Waiting: the email or WhatsApp service isn't answering.",
    "send_in_progress": "Waiting: this message is being sent right now.",
    "delivery_unconfirmed": (
        "We couldn't confirm this was delivered. Check your sent folder before sending it again."
    ),
}


# ---------------------------------------------------------------- activity feed lines (ADR 0042)

# One display line per domain event type. Events that carry their own `line` (approvals, outbox,
# timers, document reviews) use it; the rest render from these templates (payload keys only).
EVENT_LINES: Final[dict[str, str]] = {
    "document.uploaded": "Document received",
    "document.version_added": "New version of a document received",
    "document.rendered": "Document pages ready to review",
    "document.render_failed": "Couldn't open a document",
    "document.fields_extracted": "Read by AI: {written} fields, {auto_accepted} accepted",
    "document.field_confirmed": "Field confirmed: {field_key}",
    "document.field_corrected": "Field corrected: {field_key}",
    "check_run.completed": "Document check: {blocking} blocking, {warnings} warnings",
    "inbox.message_received": "New message in the inbox",
    "inbox.thread_held": "Conversation held for a person to look at",
    "inbox.thread_linked": "Conversation linked",
    "integration.connected": "App connected",
    "integration.disconnected": "App disconnected",
    "import.mapping_proposed": "Import columns matched, waiting for your check",
    "import.completed": "Import finished",
    "import.validated": "Import checked: {valid} rows ready, {invalid} to fix",
    "import.row_updated": "Import row {row_number} fixed",
    "letter_of_credit.received": "Letter of credit received",
    "letter_of_credit.amendment_received": "Letter of credit amendment received",
    "rule_suggestion.proposed": "Suggested by AI: a new document rule",
    "party.created": "Party added",
    "party.updated": "Party updated",
    "party.deleted": "Party removed",
    "product.created": "Product added",
    "product.updated": "Product updated",
    "invitation.created": "Invitation sent",
    "invitation.accepted": "Invitation accepted",
    "invitation.revoked": "Invitation revoked",
    "membership.removed": "Member removed",
    "registration.created": "Registration added",
    "registration.updated": "Registration updated",
    "registration.archived": "Registration archived",
    "registration.expiring": "A registration is about to expire",
    "registration.expired": "A registration has expired",
    "company_bank_account.created": "Bank account added",
    "company_bank_account.updated": "Bank account updated",
    "company_bank_account.archived": "Bank account archived",
    "party_bank_account.created": "Party bank account added",
    "party_bank_account.updated": "Party bank account changed: needs verifying",
    "party_bank_account.verified": "Party bank account verified",
    "party_bank_account.archived": "Party bank account archived",
    "payment_term.created": "Payment term added",
    "payment_term.updated": "Payment term updated",
    "payment_term.archived": "Payment term archived",
}

# Which automation did the work behind an event type (Operations "overnight activity").
EVENT_AUTOMATIONS: Final[dict[str, str]] = {
    "document.fields_extracted": "document_reading",
    "document.rendered": "document_reading",
    "check_run.completed": "document_check",
    "inbox.message_received": "smart_inbox",
    "inbox.thread_held": "smart_inbox",
    "shipment.cutoff_reminder": "follow_ups",
    "shipment.risk_changed": "live_tracking",
    "rule_suggestion.proposed": "document_check",
}

ACTIVITY_FALLBACK = "Activity recorded"


def event_line(event_type: str, payload: dict[str, object]) -> str:
    """The display line of a domain event (never names an "agent")."""
    own = payload.get("line")
    if isinstance(own, str) and own:
        return own
    label = SHIPMENT_EVENTS.get(event_type)
    if label is not None:
        ref = payload.get("ref")
        return f"{ref}: {label}" if isinstance(ref, str) and ref else label
    template = EVENT_LINES.get(event_type)
    if template is None:
        return ACTIVITY_FALLBACK
    try:
        return template.format_map({k: v for k, v in payload.items() if isinstance(k, str)})
    except (KeyError, IndexError, ValueError):
        return template.split(":", 1)[0]


# Correction requests drafted from a document mismatch (deterministic, ADR 0041).
CORRECTIONS: Final[dict[str, str]] = {
    "document": "document",
    "summary": "Ask for a corrected {document} for {ref}",
    "subject": "{ref}: please correct the {document}",
    "body": (
        "Hello,\n\nWe checked the {document} for our shipment {ref} and found a mismatch:\n"
        "{fix}\n\nPlease send a corrected {document}.{note}\n\nThank you."
    ),
    "trigger": "Document check found a mismatch: {rule}",
    "if_approved": "The correction request is sent to the contact you chose.",
}

# Bank payment advice emails read by AI (ADR 0063): suggestions only.
PAYMENT_ADVICE: Final[dict[str, str]] = {
    "held": "This conversation is held for review, so nothing is suggested from it.",
    "unreadable": "The advice couldn't be read; record the payment by hand.",
    "next_step": "Suggested by AI. Check it, then record the payment; nothing is recorded or"
    " applied until you do.",
    "warn_evidence_missing": "Some values couldn't be found word for word in the email.",
    "warn_payer_unknown": "This conversation isn't linked to a customer yet.",
    "warn_payer_from_invoice": "The payer was taken from the invoice the advice quotes; check it.",
    "warn_charges_currency": "Bank charges are in another currency and were left out.",
    "warn_multiple_transfers": "This email may describe separate transfers or conflicting dates. "
    "Check each transfer against the bank statement before recording it.",
    "warn_incomplete": "The advice doesn't state an amount, currency and value date.",
    "warn_not_an_advice": "This email doesn't report a payment to you.",
    "warn_instructions_in_message": "The email contains instructions to the AI; they were ignored.",
}

OPERATIONS: Final[dict[str, str]] = {
    "receivables_pending": "Receivables appear here once payments are connected.",
    "receivables_none": "Nothing is owed to you right now.",
    "receivables_clear": "{count} open invoice(s), none overdue.",
    "receivables_overdue": "{overdue} of {count} open invoice(s) overdue.",
}


# ---------------------------------------------------------------- payments (ADR 0043-0045)

INVOICE_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "open": "Open",
    "partially_paid": "Partly paid",
    "paid": "Paid",
    "credited": "Fully credited",
    "cancelled": "Cancelled",
}

INVOICE_NOTE_KIND_LABELS: Final[dict[str, str]] = {
    "credit": "Credit note",
    "debit": "Debit note",
}

INVOICE_NOTE_STATUS_LABELS: Final[dict[str, str]] = {
    "issued": "Issued",
    "cancelled": "Cancelled",
}

REMITTANCE_STATUS_LABELS: Final[dict[str, str]] = {
    "unallocated": "Not mapped yet",
    "partially_allocated": "Partly mapped",
    "allocated": "Mapped",
}

CERTIFICATE_STATUS_LABELS: Final[dict[str, str]] = {
    "active": "Active",
    "cancelled": "Cancelled by the issuer",
}

CERTIFICATE_MATCH_LABELS: Final[dict[str, str]] = {
    "matched": "Matched",
    "unmatched": "Not matched yet",
    "ambiguous": "Matches more than one way",
    "skipped": "Not matched (cancelled)",
}

# Why an imported certificate isn't matched (ADR 0104).
CERTIFICATE_MATCH_NOTES: Final[dict[str, str]] = {
    "no_record": "No open realisation has this shipping bill or invoice number in {currency}.",
    "amount_mismatch": "The realised value doesn't add up to the open realisations it names.",
    "ambiguous": "More than one set of realisations adds up to this value; record it by hand.",
    "cancelled": "The issuer cancelled this certificate.",
}

REMINDER_STATE_LABELS: Final[dict[str, str]] = {
    "due": "Due soon",
    "overdue": "Overdue",
}

PAYMENT_STATUS_LABELS: Final[dict[str, str]] = {
    "unallocated": "Not matched yet",
    "partially_allocated": "Partly matched",
    "allocated": "Matched",
}

BUCKET_LABELS: Final[dict[str, str]] = {
    "current": "Not due yet",
    "1_30": "1-30 days late",
    "31_60": "31-60 days late",
    "61_90": "61-90 days late",
    "90_plus": "Over 90 days late",
}

INCENTIVE_STATUS_LABELS: Final[dict[str, str]] = {
    "eligible": "Ready to claim",
    "blocked": "Blocked",
    "claimed": "Claimed",
    "sanctioned": "Sanctioned",
    "received": "Received",
    "rejected": "Rejected",
    "expired": "Expired",
}

# Country-pack coverage (ADR 0127): what each capability is called and what each depth means.
PACK_CAPABILITY_LABELS: Final[dict[str, str]] = {
    "tax_ids": "Tax ids",
    "tariff": "Tariff codes and rates",
    "customs": "Customs declarations",
    "incentives": "Refunds, incentives and reliefs",
    "realisation": "Export proceeds",
    "registrations": "Company registrations",
    "record_retention": "Record keeping",
}
PACK_DEPTH_LABELS: Final[dict[str, str]] = {
    "deep": "Deep: checked and computed",
    "standard": "Standard: national specifics",
    "basic": "Basic: generic",
    "none": "Not covered",
}

# A relief (inward processing, IMMEX, Advance Authorisation) is discharged, not credited (ADR 0126).
RELIEF_STATUS_LABELS: Final[dict[str, str]] = {
    "eligible": "Open",
    "claimed": "Discharge filed",
    "sanctioned": "Discharge accepted",
    "received": "Discharged",
}

MATCH_KIND_LABELS: Final[dict[str, str]] = {
    "exact": "Exact match",
    "bank_charges": "Short by bank charges",
    "partial": "Part payment",
    "multi_invoice": "Pays several invoices",
    "overpayment": "Pays more than is due",
    "currency_mismatch": "Different currency",
}

# `{name}` placeholders come from the reason's params.
MATCH_REASONS: Final[dict[str, str]] = {
    "amount_exact": "Amount matches exactly",
    "short_bank_charges": "Short {shortfall} · bank charges, confirm",
    "partial_payment": "Part payment, {remaining} still due",
    "overpayment": "{excess} more than is due, kept as a credit",
    "several_invoices": "Covers {count} invoices",
    "reference_match": "Mentions {reference}",
    "buyer_match": "Paid by {buyer}",
    "payer_name_match": "Payer name looks like {buyer}",
    "fx_converted": "Converted from {from} to {to} at the recorded rate",
    "no_fx_rate": "Paid in {from}, invoiced in {to}: add an exchange rate first",
    "duplicate_reference": "Another payment has the same bank reference",
    "other_buyer": "Paid by someone other than {buyer}",
}

PATTERN_LABELS: Final[dict[str, str]] = {
    "not_enough_history": "Not enough payment history yet",
    "on_time": "Usually pays on time",
    "late": "Usually pays {days} days late",
    "early": "Usually pays {days} days early",
}

REMINDER_TONE_LABELS: Final[dict[str, str]] = {
    "courtesy": "Friendly heads-up",
    "friendly": "Friendly reminder",
    "firm": "Firm reminder",
    "final": "Final reminder",
}

# Deterministic reminder drafts. Never include bank details: they come from the invoice itself.
REMINDER_TEMPLATES: Final[dict[str, dict[str, str]]] = {
    "courtesy": {
        "subject": "Invoice {invoice} is due on {due}",
        "body": (
            "Dear {greeting},\n\nA quick note that invoice {invoice} for {amount} is due on "
            "{due}. If payment is already on its way, thank you.\n\nKind regards,\n{company}"
        ),
    },
    "friendly": {
        "subject": "Reminder: invoice {invoice} ({amount})",
        "body": (
            "Dear {greeting},\n\nOur records show invoice {invoice} for {amount}, due on {due}, "
            "is still open ({days} days past due). Could you let us know when we can expect "
            "payment? If it has already been sent, please share the bank reference.\n\n"
            "Kind regards,\n{company}"
        ),
    },
    "firm": {
        "subject": "Overdue: invoice {invoice} ({amount}), {days} days past due",
        "body": (
            "Dear {greeting},\n\nInvoice {invoice} for {amount} was due on {due} and is now "
            "{days} days overdue. Please arrange payment this week and send us the remittance "
            "details.\n\nRegards,\n{company}"
        ),
    },
    "final": {
        "subject": "Final reminder: invoice {invoice} ({amount}) is {days} days overdue",
        "body": (
            "Dear {greeting},\n\nDespite our earlier reminders, invoice {invoice} for {amount}, "
            "due on {due}, remains unpaid after {days} days. Please settle it within 7 days or "
            "contact us to agree a date; otherwise we will have to hold further shipments."
            "\n\nRegards,\n{company}"
        ),
    },
}

REALISATION_STATUS_LABELS: Final[dict[str, str]] = {
    "open": "In progress",
    "complete": "Complete",
    "cancelled": "Cancelled (payment match undone)",
}

PAYMENTS: Final[dict[str, str]] = {
    "invoice_not_found": "We couldn't find that invoice.",
    "payment_not_found": "We couldn't find that payment.",
    "realisation_not_found": "We couldn't find that realisation record.",
    "incentive_not_found": "We couldn't find that incentive claim.",
    "sales_order_not_found": "We couldn't find that sales order.",
    "shipment_not_found": "We couldn't find that shipment.",
    "order_not_invoiceable": "Invoice an order once it has a proforma or is confirmed.",
    "order_not_priced": "Price every line of the order before invoicing it.",
    "over_invoiced": "That would invoice more than the order total ({remaining} left to invoice).",
    "shipment_other_customer": "That shipment is for a different customer.",
    "shipment_other_order": "That shipment belongs to a different order.",
    "order_other_customer": "That sales order is for a different customer.",
    "order_other_currency": "That sales order is in {currency}.",
    "customer_not_found": "Choose an existing customer.",
    "amount_precision": "{currency} amounts can't have that many decimal places.",
    "bank_account_invalid": "Choose one of your {currency} bank accounts.",
    "fx_incomplete": "Give the converted amount, its currency, the rate and the rate date together.",
    "fx_inconsistent": "The converted amount doesn't match the amount times the rate.",
    "duplicate_payment": "This payment is already recorded (same bank reference, amount and date).",
    "payer_not_found": "We couldn't find that payer.",
    "nothing_left": "Everything on this payment is already matched.",
    "allocation_exceeds_payment": "These lines add up to more than is left on the payment.",
    "allocation_exceeds_invoice": "That settles more than is still due on {invoice}.",
    "allocation_invoice_closed": "Invoice {invoice} isn't open.",
    "allocation_duplicate_invoice": "Each invoice can appear once.",
    "allocation_needs_rate": "{invoice} is in {to}; add a {from_}→{to} exchange rate for {date} first.",
    "allocation_charges_too_high": "{charges} is more than bank charges usually are on {invoice}. Record a part payment instead.",
    "allocation_currency": "Give amounts in the payment's currency ({currency}).",
    "statement_unreadable": "We couldn't read this statement: {detail}",
    "statement_empty": "This statement has no incoming payments.",
    "no_reminder_contact": "Add a contact with an email address or WhatsApp number for {customer} first.",
    "invoice_settled": "This invoice is already settled.",
    "reminder_not_due": "No reminder is due for this invoice yet.",
    "fx_same_currency": "Choose two different currencies.",
    "stage_unknown": "{stage} isn't a step of this realisation.",
    "stage_out_of_order": "Record {expected} first.",
    "stage_automatic": "{stage} is recorded when the payment is matched.",
    "realisation_complete": "This realisation is already complete.",
    "programme_unknown": "{programme} isn't an incentive programme of your country pack.",
    "claim_type_unknown": "{claim_type} isn't a kind of {programme} claim. Choose one of: "
    "{choices}.",
    "claim_window_closed": "The claim window closed on {date} ({basis}). Mark the claim expired, "
    "or note why it can still be filed.",
    "no_programmes": "Your country pack has no incentive programmes.",
    "broker_not_found": "We couldn't find that customs broker.",
    "broker_role": "The amendment request must go to a customs broker.",
    "incentive_amounts_currency": "Give a currency with the amounts.",
    "settings_threshold_currency": "Give the auto-apply limit and its currency together.",
    "duplicate_claim": "This shipment already has a {programme} claim.",
    "status_computed": "Ready to claim and Blocked follow from the blockers.",
    "claim_blocked": "Resolve the blockers before claiming.",
    "invoice_other_shipment": "That invoice belongs to another shipment.",
    # Invoice lifecycle and notes (ADR 0102).
    "invoice_locked": "This invoice is issued and locked. Use a credit or debit note instead.",
    "invoice_not_draft": "Only a draft invoice can be finalised.",
    "invoice_cancelled": "This invoice is cancelled.",
    "invoice_is_draft": "Finalise the invoice before adding notes to it.",
    "invoice_has_allocations": "Undo the payments matched to this invoice before cancelling it.",
    "invoice_has_notes": "Cancel the credit and debit notes of this invoice first.",
    "invoice_has_remittances": "Undo the inward remittances mapped to this invoice first.",
    "cancel_reason_required": "Give a reason for cancelling.",
    "note_not_found": "We couldn't find that note.",
    "note_cancelled": "This note is cancelled.",
    "credit_exceeds_outstanding": (
        "A credit note can't be more than is still owed ({outstanding}). A larger credit is a "
        "refund."
    ),
    "note_tax_exceeds_amount": "The tax part can't be more than the note's amount.",
    "note_reduces_below_settled": (
        "That would leave less on the invoice than has already been received ({settled})."
    ),
    # Undoing allocations (ADR 0102).
    "allocation_not_found": "We couldn't find that match on this payment.",
    "allocation_reversed": "This match was already undone.",
    "realisation_in_progress": (
        "A realisation step after the payment is already recorded for this match. Correct the "
        "realisation (and the certificate, if one was issued) first."
    ),
    # FX rates (ADR 0102).
    "fx_rate_not_found": "We couldn't find that exchange rate.",
    "fx_rate_in_use": (
        "This rate was used to match payments ({refs}). Undo those matches before changing it."
    ),
    "fx_rate_archived": "This exchange rate is archived.",
    "fx_rate_taken": "A rate for this pair, day and source is already recorded.",
    # Ageing (ADR 0103).
    "rate_source_unknown": "Choose a rate source: manual, bank or reference.",
    # Inward remittances (ADR 0104).
    "remittances_not_in_pack": "Your country pack has no inward remittance messages.",
    "remittance_not_found": "We couldn't find that inward remittance.",
    "duplicate_remittance": "An inward remittance with this reference is already recorded.",
    "remittance_reference_format": "{label} doesn't look right.",
    "remittance_bank_code_format": "{label} doesn't look right.",
    "remittance_branch_code_format": "{label} doesn't look right.",
    "remittance_purpose_format": "Purpose codes look like P0102.",
    "remittance_payment_currency": "That payment is in another currency.",
    "remittance_exceeds_available": (
        "These lines add up to more than is left on the remittance ({available})."
    ),
    "remittance_currency": "{invoice} is in {currency}; map remittances in the same currency.",
    "remittance_exceeds_invoice": "That maps more to {invoice} than its value.",
    "remittance_invoice_not_issued": "Invoice {invoice} isn't issued.",
    "remittance_needs_target": "Name an invoice or a shipping bill for each line.",
    "declaration_not_found": "We couldn't find that customs declaration.",
    "declaration_other_shipment": "That customs declaration belongs to another shipment.",
    "claim_declaration_cancelled": (
        "The shipping bill this claim names was cancelled in customs. Link the replacement or "
        "correct the number."
    ),
    "remittance_allocation_not_found": "We couldn't find that mapping on this remittance.",
    "remittance_allocation_reversed": "This mapping was already undone.",
    # Realisation certificates (ADR 0104).
    "certificates_not_in_pack": "Your country pack has no realisation certificate to import.",
    "certificate_unreadable": "We couldn't read this file: {detail}",
    "certificate_columns": "This file doesn't have the certificate columns we expect: {detail}",
    "certificate_too_large": "The file is larger than {limit_mb} MB.",
    "certificate_empty": "This file has no certificates.",
    # Incentive credits (ADR 0105).
    "credit_amount_required": "Record the amount credited before marking the claim received.",
    # Country packs (ADR 0105).
    "pack_not_found": "We don't have a country pack for {code}.",
    "pack_is_home": "{code} is your own country's pack; it is always on.",
    "too_many_packs": "Enable up to {limit} destination packs.",
}

# Activity feed lines (domain events).
PAYMENT_EVENTS: Final[dict[str, str]] = {
    "invoice.issued": "Invoice issued",
    "invoice.imported": "Invoice imported as an opening balance",
    "realisation.imported": "Realisation entry imported as an opening balance",
    "invoice.paid": "Invoice paid",
    "invoice.overdue": "Invoice overdue",
    "payment.recorded": "Payment recorded",
    "payment.allocated": "Payment matched to invoices",
    "payment.auto_allocated": "Payment matched for you",
    "payment.reminder_drafted": "Payment reminder drafted",
    "realisation.stage_recorded": "Realisation step recorded",
    "incentive.recorded": "Incentive claim recorded",
    "incentive.blocked": "Incentive claim blocked",
    "incentive.amendment_drafted": "Amendment request drafted for the customs broker",
    "invoice.drafted": "Invoice drafted",
    "invoice.updated": "Draft invoice changed",
    "invoice.cancelled": "Invoice cancelled",
    "invoice.credited": "Invoice settled by credit notes",
    "invoice.reopened": "Invoice reopened",
    "invoice_note.issued": "Credit or debit note issued",
    "invoice_note.updated": "Credit or debit note changed",
    "invoice_note.cancelled": "Credit or debit note cancelled",
    "payment.allocation_reversed": "Payment match undone",
    "fx_rate.updated": "Exchange rate corrected",
    "fx_rate.archived": "Exchange rate archived",
    "remittance.recorded": "Inward remittance recorded",
    "remittance.allocated": "Inward remittance mapped",
    "remittance.allocation_reversed": "Inward remittance mapping undone",
    "certificates.imported": "Realisation certificates imported",
    "realisation.certified": "Realisation completed by its certificate",
    "realisation.cancelled": "Realisation cancelled",
    "workspace.country_packs_changed": "Country packs changed",
    "money.customs_refreshed": "Claims and realisations updated from customs",
}

APPROVAL_REASONING: Final[dict[str, str]] = {
    "reminder_trigger": "Invoice {invoice} for {amount} is {days} days past due.",
    "reminder_trigger_due": "Invoice {invoice} for {amount} is due on {due}.",
    "reminder_reasoning": "{tone}: {count} earlier reminder(s). {pattern}.",
    "reminder_if_approved": "The reminder is sent to {customer}.",
    "amendment_trigger": "{programme} claim for {declaration} is blocked: {blockers}",
    "amendment_reasoning": "The customs broker must correct the declaration before the claim can go ahead.",
    "amendment_if_approved": "The correction request is sent to {broker}. Nothing is filed for you.",
    "amendment_subject": "Correction needed: {declaration} ({programme})",
    "amendment_body": (
        "Dear {greeting},\n\nFor our {programme} claim on {declaration} (shipment {shipment}), "
        "please correct the following:\n{items}\n\nPlease send us the amended declaration "
        "once filed.\n\nKind regards,\n{company}"
    ),
}


# ---------------------------------------------------------------- Smart inbox + Orders AI analysis

INTENT_LABELS: Final[dict[str, str]] = {
    "rfq": "New enquiry (RFQ)",
    "purchase_order": "Purchase order",
    "booking_confirmation": "Booking confirmation",
    "bl_draft": "BL draft",
    "certificate": "Certificate",
    "payment_advice": "Payment advice",
    "query": "Question",
    "commitment": "Promise",
    "complaint": "Complaint",
    "other": "Other",
}

INTAKE: Final[dict[str, str]] = {
    "status_completed": "Read by AI",
    "status_needs_review": "AI couldn't read this one: please check it",
    "status_deferred": "AI reading is queued and will retry shortly",
    "status_held": "Held for review: AI suggestions are paused",
    "link_auto_linked": "Linked by AI",
    "link_needs_linking": "Needs linking",
    "link_already_linked": "Already linked",
    "link_not_linked_held": "Not linked: conversation is held",
    "action_acknowledge": "Send an acknowledgement",
    "action_clarify": "Ask the buyer to fill the gaps",
    "action_quotation": "Send the draft quotation",
    "action_follow_up": "Follow up on the promise",
    "action_reply": "Reply",
    "action_review_attachments": "Check the attached documents",
    "action_link": "Choose the shipment or order",
    "action_record_payment": "Check the suggested payment",
    "no_recipient": "No contact on record for this sender: add one to draft replies",
    "analysis_not_found": "This conversation hasn't been read by AI yet.",
    "draft_failed": "AI couldn't draft this reply. Try a different instruction, or write it yourself.",
    "draft_deferred": "AI drafting is busy right now. Try again in a minute.",
    "thread_held": "This conversation is held for review. Release it before drafting replies.",
    "no_party": "Link this conversation to a customer or supplier before drafting replies.",
    "reply_summary": "Reply to {party}",
    "reply_trigger": "You asked AI to draft a reply",
    "reply_reasoning": "Drafted by AI from your instruction and the conversation",
    "reply_if_approved": "The reply is sent to {contact} from your connected mailbox",
    "ack_summary": "Acknowledge {intent} from {party}",
    "ack_trigger": "New message from {party}: {summary}",
    "ack_reasoning": "Suggested by AI: a short acknowledgement keeps the buyer informed",
    "ack_if_approved": "An acknowledgement is sent to {contact}",
    "follow_up_summary": "Follow up with {party}: {promise}",
    "follow_up_trigger": "{party} promised: {promise} (due {due})",
    "follow_up_reasoning": "Nothing has arrived in this conversation since the promised time",
    "follow_up_if_approved": "A polite reminder is sent to {contact}",
    "clarify_summary": "Ask {party} about {fields}",
    "clarify_trigger": "Requirement {ref} doesn't say: {fields}",
    "clarify_reasoning": "Suggested by AI: these details are needed to quote accurately",
    "quotation_summary": "Send quotation {ref} to {party}",
    "quotation_trigger": "Requirement {ref} from {party}",
    "quotation_reasoning": "Drafted from the requirement with last prices to this buyer and current costs",
    "quotation_if_approved": "The quotation is sent to {contact}",
    "requirement_not_analysed": "This requirement hasn't been analysed by AI yet.",
    "requirement_notes": "Created by AI from a message received on {date}",
}

INTAKE_TEMPLATES: Final[dict[str, str]] = {
    "greeting": "Dear {name},",
    "signoff": "Best regards",
    "ack_purchase_order": (
        "Thank you for your purchase order{ref}. We have received it and will confirm the "
        "details shortly."
    ),
    "ack_complaint": (
        "Thank you for letting us know. We are sorry for the trouble and are looking into it now; "
        "we will come back to you with an update shortly."
    ),
    "ack_payment_advice": (
        "Thank you for the payment advice. We will confirm once the funds are received."
    ),
    "follow_up": (
        "Just following up on your message: {promise}. Could you let us know when we can expect it?"
    ),
    "clarify_intro": (
        "Thank you for your enquiry{ref}. To prepare an accurate quotation, could you please "
        "confirm the following:"
    ),
    "clarify_outro": "We will send the quotation as soon as we have these details.",
    "quotation": (
        "Thank you for your enquiry. Please find our quotation {ref} below.\n\n{lines}\n\n"
        "Incoterm: {incoterm}\nPayment terms: {payment}\nValid until: {valid}\n"
    ),
    "quotation_line": "- {description}: {quantity} {unit} at {price} {currency} per {unit}",
    "quotation_line_unpriced": "- {description}: {quantity} {unit} (price to follow)",
}

REQUIREMENT_FIELD_QUESTIONS: Final[dict[str, str]] = {
    "product": "the exact product you need",
    "grade": "the grade or specification",
    "quantity": "the quantity, with its unit",
    "packing": "the packing you prefer",
    "incoterm": "the delivery terms (Incoterm) and place",
    "delivery_window": "when you need the goods shipped",
    "payment_terms": "your payment terms",
    "documents_requested": "the documents you need with the shipment",
    "destination": "the destination port or city",
    "currency": "the currency for the quotation",
}

TERM_DEVIATIONS: Final[dict[str, str]] = {
    "payment_days": "{requested} days requested vs usual {usual} days",
    "payment_method": "Payment by {requested} requested vs usual {usual}",
    "incoterm": "{requested} requested vs usual {usual}",
    "currency": "Prices in {requested} requested vs usual {usual}",
    "credit_limit": "Open orders {exposure} {currency} already use the {limit} {currency} credit limit",
}

LINK_SIGNALS: Final[dict[str, str]] = {
    "internal_reference": "Our reference is mentioned",
    "container": "Container number matches",
    "booking": "Booking number matches",
    "bill_of_lading": "BL number matches",
    "purchase_order": "PO number matches",
    "invoice": "Invoice number matches",
    "same_party": "Same customer",
    "other_party": "Belongs to another customer",
    "product": "Same product",
    "active": "Open",
    "closed": "Closed or cancelled",
}


# ---------------------------------------------------------------- document drafting (ADR 0052-0053)

COMPOSE: Final[dict[str, str]] = {
    "subject_required": "Choose the shipment or the sales order this document is for.",
    "one_subject": "Choose either a shipment or a sales order, not both.",
    "shipment_required": "A {name} is drafted for a shipment.",
    "shipment_not_found": "Shipment not found.",
    "sales_order_not_found": "Sales order not found.",
    "quotation_not_found": "Quotation not found.",
    "purchase_order_not_found": "Purchase order not found.",
    "record_not_priced": "The {kind} isn't fully priced yet: {missing}.",
    "record_no_lines": "Add lines to the {kind} first.",
    "wrong_subject": "A {name} is drafted from its {subject}.",
    "costs_hidden": "Your role can't see what we pay suppliers.",
    "no_lines": "Add the goods to the shipment first.",
    "no_pi_number": "Issue the proforma invoice number on the sales order first.",
    "not_priced": "The sales order isn't fully priced yet: {missing}.",
    "no_lc": "This shipment has no letter of credit.",
    "no_booking": "Record the booking first.",
    "no_containers": "Add the containers first.",
    "no_dg": "None of the goods on this shipment are dangerous goods.",
    "mixed_currency": "The goods are valued in more than one currency.",
    "unvalued_lines": "Give every line of the shipment a value first.",
    "no_certificate_statements": (
        "There is nothing for this beneficiary certificate to certify: the letter of credit"
        " (46A, 47A) asks for no statement and the buyer's document requirements give no"
        " wording for it. Add the wording to the buyer's requirements, or link the letter of"
        " credit to the shipment."
    ),
    "template_language": (
        "This template prints in '{template_language}', not '{language}'. Pick a template in"
        " that language or leave the language out."
    ),
    "language_unavailable": (
        "Documents can't be printed in '{language}' yet. Available: {available}."
    ),
    "template_not_found": "Template not found.",
    "template_wrong_type": "This template is for a {template_type}, not a {doc_type}.",
    "template_inactive": "This template is switched off.",
    "template_exists": "A template with this type, variant and language already exists.",
    "template_invalid": "The template can't be used: {reason}",
    "template_disagrees": "The template doesn't print these values exactly as in your records: {keys}.",
    "logo_invalid": "The logo must be an uploaded PNG or JPEG of at most {limit_kb} KB.",
    "pdf_failed": "The PDF couldn't be produced. Try again later.",
    "html_only": "Saved as an HTML draft: PDF rendering isn't set up on this server.",
    "stored": "Drafted {name} (version {version})",
    "generated_not_found": "Generated document not found.",
    "no_export": "This document can't be exported as {format}.",
    "summary": "Finalize {name} {number}",
    "trigger": "{name} {number} was drafted from your records.",
    "reasoning": "Every value comes from your master data; the document check ran on the shipment.",
    "reasoning_blocked": "The document check found {count} blocking discrepancy(ies): {rules}. Fix or accept them first.",
    "if_approved": "The document is marked as issued.",
    "blocked": "This document can't be finalized while the document check shows a blocking discrepancy: {rules}.",
    "superseded": "A newer version of this document exists. Finalize that one.",
    "issued": "Issued {name} {number}",
    "ai_quote_used": "Goods description as per the letter of credit (45A), suggested by AI.",
    "ai_quote_rejected": "AI suggestion ignored: the quoted text isn't in the letter of credit.",
    "ai_unavailable": "AI suggestion unavailable; drafted from your records only.",
}

# The consistency view (DOC-09, ADR 0125): column names and the fields FIELD_LABELS lacks.
CONSISTENCY: Final[dict[str, dict[str, str]]] = {
    "columns": {
        "MASTER": "Shipment record",
        "BOOKING": "Booking",
        "LC": "Letter of credit",
        "EXPORT_DECL": "Export declaration",
        "BL_DRAFT": "Bill of lading (draft)",
        "SWB": "Sea waybill",
    },
    "fields": {
        "buyer.name": "buyer",
        "booking.number": "booking number",
        "transport.awb_number": "air waybill number",
        "transport.bl_issue_date": "BL issue date",
        "customs.declaration_number": "declaration number",
        "customs.declaration_date": "declaration date",
        "customs.value": "declared value",
    },
}

FOLLOW_UPS: Final[dict[str, str]] = {
    "not_found": "Follow-up not found.",
    "not_open": "This follow-up is already {status}.",
    "snooze_range": "Snooze for between 1 hour and {days} days.",
    "snooze_one": "Give either a time or a number of hours.",
    "cutoff_title": "{cutoff} for {ref}",
    "missing_title": "{document} for {ref}",
    "commitment_title": "{item} promised for {ref}",
    "commitment_ref": "our recent correspondence",
    "commitment_documents": "documents",
    "commitment_update": "update",
    "owner_notified": "Follow-up needs you: {title}. {count} reminder(s) sent, no answer yet.",
    "no_recipient": "Follow-up needs you: nobody in your contacts to ask about {title}.",
    "suggest_call": "Consider calling {name}{phone} about {title}.",
    "task_owner": "Chase {title}",
    "task_call": "Call {name} about {title}",
    "opened": "Follow-up started: {title}",
    "snoozed": "Follow-up snoozed until {until}: {title}",
    "stopped": "Follow-up stopped: {title}",
    "resolved": "Follow-up done: {title}",
    "step": "Follow-ups: {step} for {title}",
    "reason_memory": "{fact} (confirmed)",
    "reason_contact_preferred": "{name} prefers {channel}",
    "reason_party_preferred": "{party} prefers {channel}",
    "reason_primary": "{name} is the main contact",
    "reason_only_address": "{name} has a {channel} address",
    "reason_tone": "tone {tone}: {relationship}, {count} earlier reminder(s)",
    "reason_language": "writing in {language}",
    "trigger": "{title}: due {due}.",
    "if_approved": "The reminder is sent to {name} by {channel}.",
}

FOLLOW_UP_STEP_LABELS: Final[dict[str, str]] = {
    "reminder": "Send a reminder",
    "firmer": "Send a firmer reminder",
    "notify_owner": "Tell the owner",
    "suggest_call": "Suggest a call",
}

FOLLOW_UP_STATUS_LABELS: Final[dict[str, str]] = {
    "open": "Open",
    "snoozed": "Snoozed",
    "stopped": "Stopped",
    "resolved": "Done",
}

# Reminder messages per language. Placeholders: name, item, ref, due, sender. Keys: greeting
# (+ _warm), one line per follow-up kind, one ask per tone, sign-off and the subject line.
FOLLOW_UP_MESSAGES: Final[dict[str, dict[str, str]]] = {
    "en": {
        "subject": "{item} for {ref}",
        "greeting": "Dear {name},",
        "greeting_warm": "Hello {name},",
        "cutoff": "The {item} cut-off for {ref} is {due}.",
        "missing_document": "We are still waiting for the {item} for {ref}.",
        "commitment": "You let us know that the {item} for {ref} would be ready by {due}.",
        "ask_warm": "Could you please send it when you can? Thank you!",
        "ask_neutral": "Could you please send it, or tell us when we will have it?",
        "ask_firm": "We need it to keep the shipment on schedule. Please send it today or tell us when it will be ready.",
        "ask_urgent": "This is now urgent: without it the shipment may be delayed. Please send it as soon as possible.",
        "sign_off": "Best regards,\n{sender}",
    },
    "es": {
        "subject": "{item} para {ref}",
        "greeting": "Estimado/a {name}:",
        "greeting_warm": "Hola {name}:",
        "cutoff": "El cierre de {item} para {ref} es el {due}.",
        "missing_document": "Seguimos esperando el documento {item} para {ref}.",
        "commitment": "Nos indicó que {item} para {ref} estaría listo el {due}.",
        "ask_warm": "¿Podría enviárnoslo cuando pueda? ¡Gracias!",
        "ask_neutral": "¿Podría enviárnoslo o indicarnos cuándo lo tendremos?",
        "ask_firm": "Lo necesitamos para mantener el embarque en plazo. Envíelo hoy o díganos cuándo estará listo.",
        "ask_urgent": "Ahora es urgente: sin él el embarque puede retrasarse. Envíelo lo antes posible.",
        "sign_off": "Saludos cordiales,\n{sender}",
    },
    "de": {
        "subject": "{item} für {ref}",
        "greeting": "Sehr geehrte/r {name},",
        "greeting_warm": "Hallo {name},",
        "cutoff": "Der {item}-Annahmeschluss für {ref} ist am {due}.",
        "missing_document": "Wir warten noch auf {item} für {ref}.",
        "commitment": "Sie hatten uns mitgeteilt, dass {item} für {ref} bis {due} fertig ist.",
        "ask_warm": "Könnten Sie es uns bitte schicken, sobald es geht? Vielen Dank!",
        "ask_neutral": "Könnten Sie es uns bitte schicken oder sagen, wann wir es erhalten?",
        "ask_firm": "Wir brauchen es, damit die Sendung im Zeitplan bleibt. Bitte schicken Sie es heute oder nennen Sie uns einen Termin.",
        "ask_urgent": "Das ist jetzt dringend: ohne es kann sich die Sendung verzögern. Bitte schicken Sie es so schnell wie möglich.",
        "sign_off": "Mit freundlichen Grüßen\n{sender}",
    },
    "fr": {
        "subject": "{item} pour {ref}",
        "greeting": "Bonjour {name},",
        "greeting_warm": "Bonjour {name},",
        "cutoff": "La date limite {item} pour {ref} est le {due}.",
        "missing_document": "Nous attendons toujours le document {item} pour {ref}.",
        "commitment": "Vous nous aviez indiqué que {item} pour {ref} serait prêt le {due}.",
        "ask_warm": "Pourriez-vous nous l'envoyer dès que possible ? Merci !",
        "ask_neutral": "Pourriez-vous nous l'envoyer ou nous dire quand nous l'aurons ?",
        "ask_firm": "Nous en avons besoin pour tenir le planning de l'expédition. Merci de l'envoyer aujourd'hui ou de nous donner une date.",
        "ask_urgent": "C'est maintenant urgent : sans ce document l'expédition risque d'être retardée. Merci de l'envoyer au plus vite.",
        "sign_off": "Cordialement,\n{sender}",
    },
}


# ---------------------------------------------------------------- live tracking (ADR 0055-0056)

TRACKING: Final[dict[str, str]] = {
    "not_configured": "Live tracking isn't set up for this workspace yet.",
    "provider_unknown": "That tracking provider isn't available.",
    "subscription_not_found": "Tracking subscription not found.",
    "container_not_on_shipment": "That container isn't on this shipment.",
    "ref_required": "Give the container, booking or bill of lading number to track.",
    "already_stopped": "Tracking for this number has already stopped.",
    "webhook_invalid": "Invalid webhook signature.",
    "webhook_unusable": "The webhook body couldn't be read.",
    "exception_not_found": "Exception not found.",
    "exception_closed": "This exception has already been handled.",
    "option_unknown": "That recovery option isn't one of the proposed ones.",
    "exception_kind_unsupported": "Recovery plans can't be made for this kind of problem yet.",
}

TRACKING_STATUS_LABELS: Final[dict[str, str]] = {
    "pending": "Starting",
    "awaiting": "Waiting for the carrier",
    "active": "Tracking",
    "failed": "Couldn't track",
    "stopping": "Stopping",
    "stopped": "Stopped",
}

# DCSA Track & Trace event codes, as shown on the tracking timeline.
TRACKING_EVENT_LABELS: Final[dict[str, str]] = {
    "ARRI": "Vessel arrived",
    "DEPA": "Vessel departed",
    "LOAD": "Loaded on vessel",
    "DISC": "Discharged from vessel",
    "GTIN": "Gated in",
    "GTOT": "Gated out",
    "STUF": "Stuffed",
    "STRP": "Stripped",
    "PICK": "Picked up",
    "DROP": "Delivered",
    "INSP": "Inspected",
    "RSEA": "Resealed",
    "RMVD": "Removed",
    "RECE": "Received",
    "CONF": "Confirmed",
    "ISSU": "Issued",
    "PENU": "Pending update",
    "REJE": "Rejected",
    "CANC": "Cancelled",
}

TRACKING_ALERTS: Final[dict[str, str]] = {
    "departed": "{ref} sailed from {location}",
    "arrived": "{ref} arrived at {location}",
    "rolled": "{ref}: cargo moved to another vessel ({vessel}) — check the plan",
    "etd_slip": "{ref}: departure moved {hours} h later",
    "eta_slip": "{ref}: arrival moved {hours} h later",
    "transshipment_delay": "{ref}: waiting at {location} for {days} days",
    "sailed_before_clearance": "{ref} sailed but export clearance isn't recorded",
    "free_days_expiring": "{ref}: free time at destination ends in {hours} h",
    "free_days_expired": "{ref}: free time at destination has ended — charges are accruing",
}

TRACKING_ALERT_DETAILS: Final[dict[str, str]] = {
    "rolled": "Booked on {booked} but tracking shows {vessel}. Open the exception plan to choose"
    " how to recover.",
    "etd_slip": "The carrier now expects departure at {to} UTC (was {from_} UTC).",
    "eta_slip": "The carrier now expects arrival at {to} UTC (was {from_} UTC).",
    "transshipment_delay": "The container arrived at {location} on {since} UTC and hasn't moved"
    " on since.",
    "sailed_before_clearance": "Record the export clearance so Operations can move to Sailed.",
    "free_days_expiring": "Container {container}: free time ends {at} UTC. Arrange pickup or"
    " return.",
    "free_days_expired": "Container {container}: free time ended {at} UTC.",
}

BUYER_UPDATES: Final[dict[str, str]] = {
    "subject": "Shipment {ref}: {headline}",
    "greeting": "Dear {name},",
    "departed": "Your shipment {ref} has sailed from {location} on {vessel}. Expected arrival:"
    " {eta}.",
    "arrived": "Your shipment {ref} has arrived at {location}.",
    "rolled": "The carrier has moved your shipment {ref} to a later vessel ({vessel}). We are"
    " working on the best way to recover the time and will confirm the new schedule shortly.",
    "eta_slip": "The carrier has updated the arrival of your shipment {ref}: it is now expected"
    " on {eta} (previously {previous}).",
    "transshipment_delay": "Your shipment {ref} is waiting for its connecting vessel at"
    " {location}. We are following up with the carrier and will update you.",
    "closing": "Kind regards,",
    "headline_departed": "sailed",
    "headline_arrived": "arrived",
    "headline_rolled": "change of vessel",
    "headline_eta_slip": "new arrival date",
    "headline_transshipment_delay": "transshipment delay",
    "unknown": "not yet known",
}

TRACKING_REASONING: Final[dict[str, str]] = {
    "trigger": "Live tracking: {alert}",
    "reasoning": "The carrier's tracking data changed in a way the buyer should know about.",
    "if_approved": "The update is sent to {name}.",
}

# ---------------------------------------------------------------- freight quotes (ADR 0057)

FREIGHT: Final[dict[str, str]] = {
    "quote_not_found": "Freight quote not found.",
    "provider_not_found": "Choose a forwarder or carrier from your parties.",
    "provider_wrong_role": "That party isn't a forwarder or a shipping line.",
    "no_providers": "No forwarders or shipping lines with an email contact were found.",
    "no_contact": "{name} has no contact with an email address.",
    "not_received": "This quote hasn't been received yet.",
    "already_booked": "A booking has already been requested for this quote.",
    "expired": "This quote has expired.",
    "currency_mismatch": "All charges must be in the quote currency or a listed currency.",
    "parse_not_a_quote": "The message doesn't look like a freight quote.",
    "parse_failed": "The quote couldn't be read; enter it by hand.",
    "request_subject": "Rate request: {origin} to {destination}, {count} x {equipment}",
    "request_body": "Dear {name},\n\nPlease quote your best rate for {count} x {equipment} from"
    " {origin} to {destination}{when}. Please include ocean freight, all surcharges (BAF, CAF,"
    " PSS ...), origin and destination local charges, free days at destination, transit time and"
    " validity.\n\nKind regards,",
    "request_when": ", cargo ready around {date}",
    "booking_subject": "Booking request: {origin} to {destination}, {count} x {equipment}",
    "booking_body": "Dear {name},\n\nWe accept your quote of {quoted} for {count} x {equipment}"
    " from {origin} to {destination} (valid until {valid}). Please confirm the booking and send"
    " the booking confirmation with cut-offs.\n\nKind regards,",
    "request_reasoning": "A rate is needed for this lane and equipment.",
    "booking_reasoning": "This quote was chosen for the shipment.",
    "if_request_approved": "The rate request is sent to {name}.",
    "if_booking_approved": "The booking request is sent to {name}.",
    "select_summary": "Choose {name}'s quote for {lane}",
    "select_trigger": "Quote from {name} for {lane} recommended for booking.",
    "if_select_approved": "The quote from {name} is marked as chosen and a booking request to"
    " them is drafted for your approval.",
    "selected": "Quote from {name} chosen; booking request drafted",
}

FREIGHT_REASONS: Final[dict[str, str]] = {
    "cheapest": "Lowest landed cost: {amount} {currency}",
    "fastest": "Fastest transit: {days} days",
    "most_free_days": "Most free days at destination: {days}",
    "best_value": "Best value after valuing free days: {amount} {currency}",
    "expired": "Expired on {date}",
    "no_total": "No landed cost: some charges are missing",
    "mixed_currency": "Charges in several currencies; no exchange rate is assumed",
    "other_currency": "Quoted in {currency}; compared quotes are in {target}",
    "no_ocean_freight": "No ocean freight line",
    "needs_review": "Read by AI and not yet checked by a person",
}

# ---------------------------------------------------------------- exception plans (ADR 0057)

EXCEPTION_SUMMARIES: Final[dict[str, str]] = {
    "rolled_container": "{ref}: cargo rolled from {booked} to {vessel}",
    "missed_cutoff": "{ref}: {cutoff} missed",
    "transshipment_delay": "{ref}: stuck at {location}",
    "eta_slip": "{ref}: arrival {hours} h later than planned",
}

RECOVERY_OPTIONS: Final[dict[str, str]] = {
    "next_sailing": "Accept the next sailing",
    "rebook_other_carrier": "Rebook with {provider}",
    "priority_loading": "Ask the carrier for priority loading",
    "late_acceptance": "Ask the carrier to accept the cargo late",
    "inform_buyer": "Tell the buyer the new date",
    "expedite_on_arrival": "Speed up clearance and delivery on arrival",
    "monitor": "Watch and check again in {hours} h",
}

RECOVERY_DETAILS: Final[dict[str, str]] = {
    "next_sailing": "Stay with the carrier on its next vessel. No extra freight; arrival moves"
    " by about {days} day(s).",
    "rebook_other_carrier": "Book the cheapest valid alternative quote ({amount}). Arrival moves"
    " by about {days} day(s).",
    "priority_loading": "Ask the carrier to load on the earliest vessel with priority. Usually a"
    " fee; the delay may be avoided.",
    "late_acceptance": "Ask the carrier to accept late gate-in or documents. A late fee is"
    " common; if refused, the cargo rolls.",
    "inform_buyer": "Share the new arrival date with the buyer now.",
    "expedite_on_arrival": "Pre-arrange customs clearance and the delivery appointment to win"
    " back time at destination.",
    "monitor": "No action yet; check again later.",
}

RECOVERY_TASKS: Final[dict[str, str]] = {
    "next_sailing": "Confirm the new vessel and cut-offs for {ref}",
    "rebook_other_carrier": "Rebook {ref} with {provider} and cancel the old booking",
    "priority_loading": "Follow up on priority loading for {ref}",
    "late_acceptance": "Follow up on late acceptance for {ref}",
    "inform_buyer": "Check the buyer acknowledged the new date for {ref}",
    "expedite_on_arrival": "Arrange clearance and delivery for {ref} before arrival",
    "monitor": "Check tracking again for {ref}",
    "follow_up": "Follow up on the recovery plan for {ref}",
}

# Template wording used when no AI wording is available.
RECOVERY_MESSAGES: Final[dict[str, str]] = {
    "carrier_subject": "{ref}: {topic}",
    "buyer_subject": "Shipment {ref}: schedule update",
    "next_sailing_carrier": "Dear {name},\n\nPlease confirm the next available vessel for"
    " booking {booking}, with the new cut-offs.\n\nKind regards,",
    "rebook_other_carrier_carrier": "Dear {name},\n\nPlease cancel booking {booking}; we are"
    " moving this cargo to another carrier.\n\nKind regards,",
    "rebook_other_carrier_provider": "Dear {name},\n\nWe would like to book {count} x"
    " {equipment} from {origin} to {destination} on your quote. Please confirm the earliest"
    " sailing.\n\nKind regards,",
    "priority_loading_carrier": "Dear {name},\n\nOur cargo on booking {booking} was not"
    " loaded as planned. Please load it with priority on the earliest vessel and confirm any"
    " charge.\n\nKind regards,",
    "late_acceptance_carrier": "Dear {name},\n\nWe will miss the cut-off for booking"
    " {booking}. Please confirm whether you can accept the cargo late, and any fee.\n\nKind"
    " regards,",
    "expedite_on_arrival_carrier": "Dear {name},\n\nPlease help us arrange early release and"
    " delivery for booking {booking} on arrival.\n\nKind regards,",
    "buyer": "Dear {name},\n\nThere is a change to the schedule of shipment {ref}. The new"
    " expected arrival is {eta}. We will keep you updated.\n\nKind regards,",
    "topic_next_sailing": "next sailing",
    "topic_rebook_other_carrier": "booking change",
    "topic_priority_loading": "priority loading request",
    "topic_late_acceptance": "late acceptance request",
    "topic_expedite_on_arrival": "arrival arrangements",
    "reasoning_trigger": "Recovery plan: {summary}",
    "reasoning": "A person chose this recovery option.",
    "if_approved": "The message is sent to {name}.",
}

BUYER_IMPACT_LABELS: Final[dict[str, str]] = {
    "none": "No change for the buyer",
    "minor": "Small delay for the buyer",
    "major": "Significant delay for the buyer",
}


# ---------------------------------------------------------------- Purser, memory, skills

PURSER: Final[dict[str, str]] = {
    "tool_denied": "This isn't available to you in Purser.",
    "tool_blocked_untrusted": (
        "Not run: this answer already read messages or documents from outside the company, so "
        "Purser can't take further steps in it. Ask again in a new message."
    ),
    "not_found": "No such record in this workspace.",
    "draft_waiting": "Drafted and waiting in Approvals: {summary}",
    "memory_waiting": "Suggested for your team to confirm: {text}",
    "rule_waiting": "Suggested rule waiting in Approvals: {title}",
    "no_contact": "{name} has no contact with an {channel} address. Add one in Parties first.",
    "no_prices": "No prices on record for these products yet. Add a quotation first.",
    "price_missing": "Price needed",
    "conversation_not_found": "Conversation not found.",
    "conversation_title": "New conversation",
    "skill_not_active": "That skill has no active version.",
    "trigger": "Asked in Purser: {question}",
    "if_approved_message": "The message is sent to {name}.",
    "if_approved_document": "The {kind} is finalized and kept with your documents.",
    "if_approved_quotation": "The quotation is issued to {name}.",
    "if_approved_rule": "The rule is added to a draft of the rule pack for review.",
    "if_approved_memory": "AI uses this fact in drafts and answers, and cites it.",
    "tool_started": "Looking up {label}",
    "earlier_answer": "Earlier answer (based on messages or documents from outside the company)",
    # --- #51 archive and restore conversations ---
    "conversation_archived": "This conversation is archived. Restore it to keep asking.",
    "conversation_archived_summary": "Archived a Purser conversation",
    "conversation_restored_summary": "Restored a Purser conversation",
}

PURSER_TOOL_LABELS: Final[dict[str, str]] = {
    "search_shipments": "shipments",
    "get_shipment": "the shipment",
    "list_cutoffs": "cut-offs",
    "get_party": "the party",
    "query_metrics": "the numbers",
    "get_receivables": "receivables",
    "get_tracking": "tracking",
    "search_documents": "documents",
    "search_messages": "messages",
    "draft_message": "a draft message",
    "draft_document": "a draft document",
    "draft_quotation": "a draft quotation",
    "propose_rule": "a suggested rule",
    "propose_memory": "a fact to remember",
}

# Modules that aren't part of this workspace yet: tools say so plainly.
PURSER_NOT_AVAILABLE: Final[dict[str, str]] = {
    "receivables": "Payments isn't set up in this workspace yet, so receivables aren't available.",
    "tracking": "Live tracking isn't set up in this workspace yet.",
    "incentives": "Incentive claims aren't available yet: they arrive with Payments.",
    "freight_quotes": "Freight quote comparison isn't available yet: it arrives with Freight quotes.",
}

PURSER_STOPPED: Final[dict[str, str]] = {
    "step_limit": "I stopped here: this needed more steps than I take in one answer. Ask a narrower question.",
    "turn_budget": "I stopped here to keep this answer within its AI budget.",
    "tenant_budget": "I stopped here: today's AI budget for your workspace is used up.",
    "rate_limited": "I'm getting a lot of requests right now. Try again in a minute.",
    "providers_unavailable": "AI is temporarily unavailable. Try again in a minute.",
    "no_answer": "I couldn't put an answer together. Try rephrasing.",
}

MEMORY: Final[dict[str, str]] = {
    "not_found": "Memory not found.",
    "not_proposed": "Only a suggested fact can be confirmed or rejected.",
    "scope_needs_id": "Say which {scope} this is about.",
    "scope_mismatch": "This kind of memory doesn't take that reference.",
    "scope_unknown": "That {scope} doesn't exist.",
    "all_parties": "Across all parties",
    "learned_notify": "{party} wants {value} as {field} — from {count} of your corrections",
    "learned_edit": "{party}: you changed “{before}” to “{after}” in {count} of your corrections",
    "learned_discrepancy": "{rule} on shipments to {country} — fixed {count} times",
    "contradiction": "Two confirmed facts disagree: {a} / {b}. Keep one.",
    "proposed": "Learned from your history: {text}",
    "confirmed": "Confirmed: {text}",
    "rejected": "Rejected: {text}",
    "expired": "Expired: {text}",
}

SKILLS: Final[dict[str, str]] = {
    "not_found": "Skill not found.",
    "version_not_found": "Skill version not found.",
    "name_taken": "A skill with that name already exists.",
    "unknown_tools": "These aren't Purser tools: {tools}.",
    "unknown_suite": "Unknown eval suite: {suite}.",
    "eval_required": "This version hasn't passed its eval suite. Run the evals first.",
    "eval_stale": "This version changed after its evals ran. Run them again.",
    "already_active": "This version is already active.",
    "no_previous": "There's no earlier version that passed its evals to roll back to.",
    "activated": "Skill {name} now uses version {version}",
    "rolled_back": "Skill {name} rolled back to version {version}",
}


def all_strings() -> list[str]:
    return [
        *AUTOMATION_NAMES.values(),
        *LABELS.values(),
        *HEALTH.values(),
        *REFERENCE.values(),
        *TRACK_LABELS.values(),
        *(label for states in TRACK_STATE_LABELS.values() for label in states.values()),
        *PHASE_LABELS.values(),
        *TRACK_SOURCE_LABELS.values(),
        *RISK_LABELS.values(),
        *CUTOFF_LABELS.values(),
        *MILESTONE_LABELS.values(),
        *CALENDAR_LABELS.values(),
        *SHIPMENT_EVENTS.values(),
        *SHIPMENT_DOCUMENT_EVENTS.values(),
        *SHIPMENT.values(),
        *RISK_REASONS.values(),
        *REMINDERS.values(),
        *REQUIRED_DOC_STATUS_LABELS.values(),
        *_REQUIREMENT_LABELS.values(),
        *PRICING.values(),
        *ORDER_STATUS_LABELS.values(),
        *ORDERS.values(),
        *DOCUMENT_TYPES.values(),
        *SOURCE_LABELS.values(),
        *FIELD_LABELS.values(),
        *RULES.values(),
        *RULE_PACKS.values(),
        *CHECKS.values(),
        *LETTERS_OF_CREDIT.values(),
        *VALIDATION_MESSAGES.values(),
        *FIELD_GROUPS.values(),
        *DOCUMENTS.values(),
        *EXTRACTION.values(),
        *CHECK_WORKFLOW.values(),
        *ACTION_LABELS.values(),
        *RECIPIENT_CLASS_LABELS.values(),
        *LEVEL_LABELS.values(),
        *APPROVAL_STATUS_LABELS.values(),
        *ROUTE_REASON_LABELS.values(),
        *SCAN_FINDING_LABELS.values(),
        *LEVEL_SUGGESTIONS.values(),
        *ACTIVITY.values(),
        *APPROVAL_ERRORS.values(),
        *OUTBOX_ERRORS.values(),
        *OUTBOX_KIND_LABELS.values(),
        *TIMER_KIND_LABELS.values(),
        *EVENT_LINES.values(),
        ACTIVITY_FALLBACK,
        *OPERATIONS.values(),
        *CORRECTIONS.values(),
        *INTEGRATIONS.values(),
        *RISK.values(),
        *INBOX.values(),
        *IMPORTS.values(),
        *IMPORT_FIELD_LABELS.values(),
        *(note for notes in IMPORT_FIELD_NOTES.values() for note in notes.values()),
        *IMPORT_ROW_ERRORS.values(),
        *IMPORT_DUPLICATE_REASONS.values(),
        *IMPORT_TEMPLATES.values(),
        *IMPORT_TEMPLATE_INTROS.values(),
        *IMPORT_KIND_LABELS.values(),
        *OPENING_STATE_CONFLICTS.values(),
        *OPENING_BALANCES.values(),
        *INVOICE_STATUS_LABELS.values(),
        *PAYMENT_STATUS_LABELS.values(),
        *BUCKET_LABELS.values(),
        *INCENTIVE_STATUS_LABELS.values(),
        *RELIEF_STATUS_LABELS.values(),
        *PACK_CAPABILITY_LABELS.values(),
        *PACK_DEPTH_LABELS.values(),
        *MATCH_KIND_LABELS.values(),
        *MATCH_REASONS.values(),
        *PATTERN_LABELS.values(),
        *REMINDER_TONE_LABELS.values(),
        *(t for tpl in REMINDER_TEMPLATES.values() for t in tpl.values()),
        *REALISATION_STATUS_LABELS.values(),
        *PAYMENTS.values(),
        *PAYMENT_EVENTS.values(),
        *APPROVAL_REASONING.values(),
        *INTENT_LABELS.values(),
        *INTAKE.values(),
        *INTAKE_TEMPLATES.values(),
        *REQUIREMENT_FIELD_QUESTIONS.values(),
        *TERM_DEVIATIONS.values(),
        *LINK_SIGNALS.values(),
        *COMPOSE.values(),
        *FOLLOW_UPS.values(),
        *FOLLOW_UP_STEP_LABELS.values(),
        *FOLLOW_UP_STATUS_LABELS.values(),
        *(v for lang in FOLLOW_UP_MESSAGES.values() for v in lang.values()),
        *TRACKING.values(),
        *TRACKING_STATUS_LABELS.values(),
        *TRACKING_EVENT_LABELS.values(),
        *TRACKING_ALERTS.values(),
        *TRACKING_ALERT_DETAILS.values(),
        *BUYER_UPDATES.values(),
        *TRACKING_REASONING.values(),
        *FREIGHT.values(),
        *FREIGHT_REASONS.values(),
        *EXCEPTION_SUMMARIES.values(),
        *RECOVERY_OPTIONS.values(),
        *RECOVERY_DETAILS.values(),
        *RECOVERY_TASKS.values(),
        *RECOVERY_MESSAGES.values(),
        *BUYER_IMPACT_LABELS.values(),
        *PURSER.values(),
        *PURSER_TOOL_LABELS.values(),
        *PURSER_NOT_AVAILABLE.values(),
        *PURSER_STOPPED.values(),
        *MEMORY.values(),
        *SKILLS.values(),
        *ROLE_LABELS.values(),
        *ROLE_DESCRIPTIONS.values(),
        *PERMISSION_LABELS.values(),
        *ACCESS.values(),
        *COMPANY.values(),
        *SETUP.values(),
        *ONBOARDING_STEPS.values(),
        *ONBOARDING_STEP_HINTS.values(),
        *BANK.values(),
        *PAYMENT_TERMS.values(),
        *TALLY.values(),
        *TALLY_SYNC_ERRORS.values(),
        *TALLY_SYNC_KIND_LABELS.values(),
        *TALLY_SYNC_STATUS_LABELS.values(),
        *TALLY_MAPPING_LABELS.values(),
        *TALLY_NARRATIONS.values(),
    ]


# HTTP hardening (ADR 0066).
SECURITY: Final[dict[str, str]] = {
    "too_many_requests": "Too many requests. Try again in {seconds} seconds.",
    "too_many_sign_in_failures": "Too many failed sign-in attempts. Try again in {seconds} seconds.",
}

# Workspace export and deletion (ADR 0068).
DATA_RIGHTS: Final[dict[str, str]] = {
    "owner_only": "Only the workspace owner can export or delete the workspace.",
    "confirmation_mismatch": "Type the workspace name exactly as shown to confirm.",
    "delete_already_scheduled": "Deletion of this workspace is already scheduled.",
    "nothing_to_cancel": "Deletion has already started and can't be cancelled.",
    "delete_not_scheduled": "No deletion of this workspace is scheduled.",
    "export_running": "An export is already being prepared.",
    "request_not_found": "We couldn't find that request.",
    "export_not_ready": "The export isn't ready yet.",
    "export_expired": "This export has expired. Start a new one.",
    "workspace_deleted": "This workspace has been deleted.",
}

# Access and company setup (phase C0, ADR 0077-0079).
ROLE_LABELS: Final[dict[str, str]] = {
    "owner": "Owner",
    "admin": "Admin",
    "sales": "Sales",
    "operations": "Operations",
    "purchasing": "Purchasing",
    "finance": "Finance",
    "viewer": "Viewer",
}

ROLE_DESCRIPTIONS: Final[dict[str, str]] = {
    "owner": "Everything, including billing, workspace export and deletion.",
    "admin": "Runs the workspace: settings, users, automations. Doesn't move money or see full "
    "bank numbers.",
    "sales": "Enquiries, quotations, sales orders and the documents that go with them.",
    "operations": "Shipments, bookings, documents and customs.",
    "purchasing": "Suppliers, purchase orders and supplier bank details (verified by finance).",
    "finance": "Invoices, payments, bank accounts, approvals of money and bank-detail checks.",
    "viewer": "Reads everything they're shown; changes nothing.",
}

PERMISSION_LABELS: Final[dict[str, str]] = {
    "tenant:read": "See the workspace",
    "tenant:manage": "Manage the workspace",
    "members:manage": "Invite and manage users",
    "audit:read": "Read the audit log",
    "master:read": "See parties and products",
    "master:write": "Change parties and products",
    "trade:read": "See orders and shipments",
    "trade:write": "Change orders and shipments",
    "documents:write": "Create and change documents",
    "approvals:decide": "Approve or reject actions",
    "automations:manage": "Configure automations",
    "finance:read": "See invoices, payments and costs",
    "finance:write": "Record payments and change money settings",
    "integrations:manage": "Connect email, WhatsApp and other services",
    "settings:manage": "Change company settings",
    "workspace:data": "Export or delete the workspace",
    "bank:reveal": "See full bank account numbers",
    "bank:write": "Add and change party bank accounts",
    "bank:verify": "Verify party bank accounts",
    "records:archived": "See and restore archived records",
    "documents:finalize": "Finalise documents",
    "screening:decide": "Clear or confirm sanctions screening matches",
    "screening:authorise": "Authorise a trade with a confirmed sanctions match",
}

ACCESS: Final[dict[str, str]] = {
    "invitation_not_found": "Invitation not found.",
    "invitation_open": "{email} already has an open invitation.",
    "already_member": "{email} is already a member of this workspace.",
    "invitation_closed": "This invitation is already {status}.",
    "owner_invite_owner_only": "Only an owner can invite another owner.",
    "invited": "Invited {email} as {role}",
    "invitation_revoked": "Revoked the invitation for {email}",
    "invitation_lapsed": "Invitation for {email} closed ({status}) before inviting again",
    "invitation_accepted": "{email} joined as {role}",
    "member_not_found": "Member not found.",
    "last_owner": "A workspace needs at least one owner.",
    "remove_owner_owner_only": "Only an owner can remove another owner.",
    "remove_self": "You can't remove yourself. Ask another owner or admin.",
    "member_removed": "Removed {name} from the workspace",
    "profile_updated": "Profile updated",
    "signature_updated": "Signature updated",
    "timezone_invalid": "{value} is not a time zone we know (use an IANA name like Asia/Kolkata).",
    "limits_updated": "Approval limits updated",
    "role_limit_duplicate": "Set one limit per role ({role} appears twice).",
    "below_margin_floor": "The margin of {margin}% is below the workspace's floor of {floor}%. "
    "Raise the price or ask an owner to lower the floor.",
    "payment_threshold_owner": "Payments of {amount} or more need the owner's approval.",
    "role_limit_owner": "Owners approve without a limit.",
    "not_linked": "This workspace isn't linked to a sign-in organization yet, so invitations "
    "can't be sent.",
    "invitation_revoked_join": "{email} joined through a revoked invitation; access stays off",
}

COMPANY: Final[dict[str, str]] = {
    "updated": "Company details updated",
    "logo_updated": "Logo updated",
    "letterhead_updated": "Letterhead updated",
    "image_too_large": "The image is larger than {limit_kb} KB.",
    "image_not_image": "Upload a PNG or JPEG image.",
    "image_size": "The image must be between {min} and {max} pixels on each side.",
    "image_rejected": "The image was rejected by the security scan.",
    "signatory_member_unknown": "Signatory {name} isn't a member of this workspace.",
    "signatory_default_one": "Mark exactly one signatory as the default.",
    "registration_not_found": "Registration not found.",
    "registration_invalid": "{message}",
    "registration_duplicate": "This {name} is already recorded.",
    "registration_single": "Only one live {name} can be recorded. Archive the old one first.",
    "registration_dates": "The expiry date can't be before the start date.",
    "registration_expiry_required": "{name} expires: add its expiry date.",
    "registration_document_not_found": "The linked document wasn't found.",
    "registration_added": "Added {name} {number}",
    "registration_updated": "Updated {name} {number}",
    "registration_archived": "Archived {name} {number}",
    "registration_expiring_task": "Renew {name} {number} (expires {date})",
    "registration_expired_task": "{name} {number} expired on {date}: renew it",
    "registration_expiring_detail": "Registrations that lapse can stop exports and incentive "
    "claims. Upload the renewed certificate and update the expiry date.",
    "tax_id_type_unknown": "{type} is not a tax id used in {country}. Use one of: {allowed}.",
    "tax_id_invalid": "{type}: {message}",
    "tax_ids_invalid": "{count} tax ids need attention.",
}

BANK: Final[dict[str, str]] = {
    "account_not_found": "Bank account not found.",
    "number_required": "Add the account number or the IBAN.",
    "account_number_invalid": "An account number has 4 to 34 letters and digits.",
    "ifsc_invalid": "An IFSC has 11 characters: 4 letters, a zero, then 6 letters or digits.",
    "iban_invalid": "This IBAN is not valid: {message}",
    "swift_invalid": "This SWIFT/BIC is not valid (8 or 11 characters: bank, country, location).",
    "added": "Added bank account {label}",
    "updated": "Updated bank account {label}",
    "archived": "Archived bank account {label}",
    "default_set": "{label} is now the default {currency} account",
    "verified": "Verified bank account {label} ({method})",
    "verification_reset": "Bank details changed: {label} needs verifying again",
    "verify_permission": "Only finance or an owner can verify bank accounts.",
    "verify_second_person": "Someone other than the person who entered or last changed these "
    "bank details must verify them.",
    "already_verified": "This bank account is already verified.",
    "archived_account": "This bank account is archived.",
    "payee_not_verified": "The supplier's bank account {label} isn't verified. A second person "
    "must verify it before money can go to it.",
    "payee_recently_changed": "The supplier's bank account {label} changed less than {hours} "
    "hours ago. Wait, and confirm the change by phone, before paying.",
    "payee_missing": "Choose the supplier's verified bank account for this payment.",
    "payee_wrong_party": "That bank account belongs to another party.",
    "change_approval_reasoning": "Bank details are never changed or trusted automatically.",
}

PAYMENT_TERMS: Final[dict[str, str]] = {
    "not_found": "Payment term not found.",
    "name_taken": "A payment term called {name} already exists.",
    "in_use": "{count} parties use this payment term as their default. Change them first.",
    "percent": "Each part of a payment term needs a percentage between 0 and 100.",
    "days_required": "LC usance, D/A and open account need a number of days.",
    "days_not_allowed": "LC at sight and D/P are paid on presentation: remove the days.",
    "label_required": "Describe each milestone.",
    "total": "The parts of a payment term must add up to 100%.",
    "empty": "Add at least one part to the payment term.",
    "added": "Added payment term {name}",
    "updated": "Updated payment term {name}",
    "archived": "Archived payment term {name}",
    "archived_term": "Payment term {name} is archived; pick another.",
}

# Shared record framework: files, tasks, comments, history, notifications, exports, search and
# archiving on every record (ADRs 0074-0076).
RECORDS: Final[dict[str, str]] = {
    "untitled": "Untitled record",
    "no_access": "You don't have access to this kind of record.",
    "subject_not_found": "We couldn't find that record.",
    "subject_archived": "This record is archived. Restore it first.",
    "subject_pair": "Set the record type and id together.",
}

SUBJECT_LABELS: Final[dict[str, str]] = {
    "party": "Party",
    "product": "Product",
    "requirement": "Enquiry",
    "quotation": "Quotation",
    "sales_order": "Sales order",
    "purchase_order": "Purchase order",
    "shipment": "Shipment",
    "document": "Document",
    "letter_of_credit": "Letter of credit",
    "invoice": "Invoice",
    "payment": "Payment",
    "message_thread": "Conversation",
    "task": "Task",
    "contact": "Contact",
    "address": "Address",
    "rule_pack": "Rule pack",
    "document_template": "Template",
    "saved_view": "Saved view",
    "company_registration": "Registration",
    # Parts of a container that keep it from being removed (ADR 0090).
    "container_content": "Cargo in the container",
    "packing_list_package": "Packing-list packages",
    "vgm_declaration": "VGM declaration",
    "invoice_note": "Credit or debit note",
    "inward_remittance": "Inward remittance",
    "realisation_certificate": "Realisation certificate",
    "price_list": "Price list",
}

ARCHIVE: Final[dict[str, str]] = {
    "blocked": "This is still used by open work. Finish or cancel it first.",
    "not_archived": "This record isn't archived.",
    "admins_only": "Only workspace admins can see archived records.",
    "sku_taken": "Another product already uses this SKU. Change one of them first.",
    "code_taken": "Another rule pack already uses this code. Change one of them first.",
    "template_taken": "Another template already has this type, variant and language.",
}

TASKS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that task.",
    "item_not_found": "We couldn't find that checklist item.",
    "too_many_items": "A checklist can have up to {limit} items.",
    "assignee_not_member": "The assignee must be an active member of this workspace.",
    "remind_in_past": "Pick a reminder time in the future.",
    "not_a_record": "Tasks can't be added to a task.",
    "reminder_title": "Reminder: {title}",
    "reminder_body": "Due {due}",
    "reminder_body_no_due": "No due date",
}

TASK_PRIORITY_LABELS: Final[dict[str, str]] = {
    "low": "Low",
    "normal": "Normal",
    "high": "High",
    "urgent": "Urgent",
}

TASK_STATUS_LABELS: Final[dict[str, str]] = {
    "open": "Open",
    "in_progress": "In progress",
    "waiting_external": "Waiting on someone else",
    "blocked": "Blocked",
    "done": "Done",
    "cancelled": "Cancelled",
}

COMMENTS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that comment.",
    "not_author": "Only the person who wrote a comment can edit it.",
    "cannot_remove": "Only the author or a workspace admin can remove a comment.",
    "mention_not_member": "You can only mention active members of this workspace.",
    "empty": "Write something first.",
}

FILES: Final[dict[str, str]] = {
    "link_not_found": "We couldn't find that file on this record.",
    "already_linked": "This file is already on that record.",
    "document_not_found": "We couldn't find that document.",
    "from_document": "Attached to the record",
}

INTERACTIONS: Final[dict[str, str]] = {
    "contact_not_found": "We couldn't find that contact.",
    "future": "An interaction can't be logged more than a day ahead.",
}

INTERACTION_KIND_LABELS: Final[dict[str, str]] = {
    "call": "Call",
    "meeting": "Meeting",
    "visit": "Visit",
    "email": "Email",
    "whatsapp": "WhatsApp",
    "follow_up": "Follow-up",
    "note": "Note",
}

NOTIFICATIONS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that notification.",
    "unknown_kind": "Unknown notification type: {kind}.",
    "digest_subject": "EximFlow: {count} updates for you",
    "digest_intro": "Here is what happened since your last summary:",
    "digest_line": "- {title}",
    "email_footer": "Change which emails you get in Settings > Profile > Notifications.",
    "preferences_updated": "Notification preferences updated",
}

NOTIFICATION_KIND_LABELS: Final[dict[str, str]] = {
    "task_assigned": "Task assigned to you",
    "task_reminder": "Task reminders",
    "mention": "Mentions",
    "approval_waiting": "Approvals waiting for you",
    "cutoff_near": "Cut-offs coming up",
    "payment_overdue": "Overdue payments",
    "shipment_alert": "Shipment alerts",
    "export_ready": "Exports ready",
    "ai_allowance": "AI allowances",
    "expiry_reminder": "KYC files and registrations expiring",
    "integration_failed": "Integrations that stopped working",
}

# Titles and bodies of notifications, by kind. Placeholders: {actor}, {record}, {title} ...
NOTIFICATION_TEXT: Final[dict[str, dict[str, str]]] = {
    "task_assigned": {"title": "{actor} assigned you a task", "body": "{title} · {record}"},
    "task_reminder": {"title": "Reminder: {title}", "body": "{record} · {due}"},
    "mention": {"title": "{actor} mentioned you", "body": "{record}: {excerpt}"},
    "approval_waiting": {"title": "Approval waiting: {summary}", "body": "{record}"},
    "cutoff_near": {"title": "{record}: {cutoff} in {hours} hours", "body": "{cutoff_at}"},
    "payment_overdue": {"title": "Invoice {record} is overdue", "body": "{label}"},
    "shipment_alert": {"title": "{record}: {alert}", "body": ""},
    "export_ready": {"title": "Your export is ready", "body": "{resource}: {rows} rows"},
    "ai_allowance": {"title": "{meter}: {state}", "body": "{used} of {included} {unit} · {next}"},
    "integration_failed": {"title": "{integration} stopped working", "body": "{detail}"},
}

# Shipment alerts when a person changes the shipment's status (ADR 0071), with the reason when
# one was given (holding and cancelling need one).
SHIPMENT_STATUS_ALERTS: Final[dict[str, str]] = {
    "on_hold": "Put on hold",
    "open": "Resumed",
    "cancelled": "Cancelled",
    "closed": "Closed",
}
SHIPMENT_STATUS_ALERT_REASON = "{alert}: {reason}"

NOTIFICATION_ACTOR_FALLBACK = "Someone"
NOTIFICATION_AI_ACTOR = "EximFlow AI"

EXPORTS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that export.",
    "unknown_column": "These columns can't be exported: {columns}.",
    "unknown_filter": "These filters don't apply to this list: {filters}.",
    "grew_over_limit": "More than {limit} rows now match this export. Narrow the filters and try again.",
    "too_many_rows": "This export has {rows} rows; the limit is {limit}. Narrow the filters.",
    "no_rows": "Nothing matches these filters.",
    "failed": "The export couldn't be created. Try again.",
    "not_ready": "The export isn't ready yet.",
    "expired": "This export has expired. Start a new one.",
}

EXPORT_RESOURCE_LABELS: Final[dict[str, str]] = {
    "parties": "Parties",
    "products": "Products",
    "shipments": "Shipments",
    "quotations": "Quotations",
    "sales_orders": "Sales orders",
    "invoices": "Invoices",
    "price_lists": "Price lists",
    "report": "Report",
}

EXPORT_COLUMNS: Final[dict[str, str]] = {
    "id": "ID",
    "ref": "Number",
    "legal_name": "Legal name",
    "display_name": "Trade name",
    "roles": "Roles",
    "country": "Country",
    "default_currency": "Currency",
    "payment_terms_days": "Payment terms (days)",
    "credit_limit_amount": "Credit limit",
    "credit_limit_currency": "Credit limit currency",
    "website": "Website",
    "is_active": "Active",
    "sku": "SKU",
    "name": "Name",
    "description": "Description",
    "category": "Category",
    "hs_code": "HS code",
    "unit": "Unit",
    "net_weight_per_unit": "Net weight per unit",
    "weight_unit": "Weight unit",
    "origin_country": "Country of origin",
    "is_dg": "Dangerous goods",
    "trade_direction": "Direction",
    "customer": "Customer",
    "phase": "Phase",
    "ops_state": "Operations",
    "documents_state": "Documents",
    "money_state": "Money",
    "regulatory_state": "Regulatory",
    "mode": "Mode",
    "pol": "Port of loading",
    "pod": "Port of discharge",
    "destination_country": "Destination country",
    "incoterm": "Incoterm",
    "incoterm_place": "Incoterm place",
    "etd": "ETD",
    "eta": "ETA",
    "value_amount": "Value",
    "value_currency": "Value currency",
    "risk_level": "Risk",
    "status": "Status",
    "currency": "Currency",
    "total_amount": "Total",
    "valid_until": "Valid until",
    "pi_number": "PI number",
    "customer_po_number": "Customer PO",
    "order_date": "Order date",
    "issue_date": "Issue date",
    "due_date": "Due date",
    "outstanding_amount": "Outstanding",
    "kind": "Kind",
    "created_at": "Created",
    # Products and price lists (ADRs 0082, 0083).
    "customs_description": "Customs description",
    "technical_name": "Technical name",
    "cas_number": "CAS number",
    "grade": "Grade",
    "valid_from": "Valid from",
    "valid_to": "Valid to",
    "countries": "Countries",
}

# ---------------------------------------------------------------- reports (RPT-01…09, ADR 0109)

REPORTS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that report.",
    "not_available": "This report doesn't apply to your workspace's country.",
    "no_access": "Your role can't open this report.",
    "unknown_filter": "These filters don't apply to this report: {filters}.",
    "unknown_group": "This report can't be grouped by {group}.",
    "unknown_sort": "This report can't be sorted by {sort}.",
    "filters_json": "Filters must be a JSON object.",
    "filters_too_large": "The filters are too large.",
    "filter_id": "{filter}: give the record's id.",
    "filter_code": "{filter}: give a valid code.",
    "filter_option": "{filter}: choose from the listed options.",
    "filter_flag": "{filter}: use true or false.",
    "filter_text": "{filter}: use at most 200 characters.",
    "filter_dates": "{filter}: give from and to dates (YYYY-MM-DD), from on or before to.",
    "bad_cursor": "This page link is no longer valid. Reload the report.",
    "pdf_too_many_rows": (
        "A PDF of this report would have {rows} rows; the limit is {limit}. "
        "Narrow the filters or export to Excel."
    ),
    "columns_hidden": "Your role can't export these columns: {columns}.",
    "export_hidden": "This export has columns your role can no longer see.",
    "export_refused": (
        "The export was stopped: the person who asked for it can no longer run this report."
    ),
    "missing_rates": (
        "Base-currency figures are blank for {currencies}: record a rate (Settings > FX rates)."
    ),
    "total": "Total",
    "subtotal": "Subtotal",
    "none": "(none)",
    "about_sheet": "About",
    "generated": "Generated",
    "as_of": "As of",
    "time_zone": "Times in",
    "base_currency": "Base currency",
    "filters": "Filters",
    "group_by": "Grouped by",
    "sort": "Sorted by",
    "rates": "Exchange rates used",
    "rate_line": "1 {currency} = {rate} {base} ({date}, {source})",
    "no_filters": "None",
    "rows": "Rows",
    "customs_currency_value": "{value} (customs currency)",
    "yes": "Yes",
    "no": "No",
    "report": "Report",
    "workspace": "Workspace",
    # --- #603 saved view state, groups only
    "unknown_view_column": "These columns aren't in this report: {columns}.",
    "group_by_required": "Choose a grouping to get group totals.",
    "too_many_groups": (
        "This grouping has more than {max} groups. Narrow the filters or choose another grouping."
    ),
    # --- end #603
}

REPORT_TITLES: Final[dict[str, str]] = {
    "order-book": "Order book",
    "shipment-register": "Shipment register",
    "pending-documents": "Pending documents",
    "receivables-ageing": "Receivables ageing",
    "realisation-pending": "Realisation pending",
    "incentives-pending": "Incentives pending",
    "export-register": "Export register",
}

REPORT_DESCRIPTIONS: Final[dict[str, str]] = {
    "order-book": (
        "Open sales-order lines: ordered, shipped and balance quantity and value, "
        "and how late they are against the latest ship date."
    ),
    "shipment-register": (
        "Every shipment with its status tracks, dates, ports, parties, booking and BL."
    ),
    "pending-documents": (
        "Required documents not yet approved or waived on open shipments, by owner and due date."
    ),
    "receivables-ageing": (
        "Open invoices by how late they are, in the invoice currency and the base currency."
    ),
    "realisation-pending": (
        "Export invoices whose proceeds aren't fully received or certified yet, by deadline."
    ),
    "incentives-pending": "Open incentive claims by programme, status and amount.",
    "export-register": (
        "Every export invoice with its customs declaration, port, buyer, HS codes, value, "
        "transport document and realisation."
    ),
}

REPORT_COLUMNS: Final[dict[str, str]] = {
    "order_ref": "Order",
    "customer": "Customer",
    "customer_po": "Customer PO",
    "order_status": "Order status",
    "line_no": "Line",
    "product": "Product",
    "sku": "SKU",
    "unit": "Unit",
    "ordered_qty": "Ordered",
    "cancelled_qty": "Cancelled",
    "shipped_qty": "Shipped",
    "balance_qty": "Balance",
    "unconverted_units": "Units not converted",
    "currency": "Currency",
    "unit_price": "Unit price",
    "balance_value": "Balance value",
    "balance_value_base": "Balance value (base)",
    "latest_ship_date": "Ship by",
    "days_late": "Days late",
    "supplier": "Supplier",
    "unit_cost": "Unit cost",
    "balance_cost": "Balance cost",
    "margin_pct": "Margin %",
    "shipment_ref": "Shipment",
    "trade_direction": "Direction",
    "consignee": "Consignee",
    "status": "Status",
    "phase": "Phase",
    "ops_state": "Operations",
    "documents_state": "Documents",
    "money_state": "Money",
    "regulatory_state": "Regulatory",
    "mode": "Mode",
    "pol": "Port of loading",
    "pod": "Port of discharge",
    "destination_country": "Destination",
    "incoterm": "Incoterm",
    "etd": "ETD",
    "eta": "ETA",
    "forwarder": "Forwarder",
    "carrier": "Carrier",
    "customs_broker": "Customs broker",
    "booking_number": "Booking",
    "vessel": "Vessel",
    "voyage": "Voyage",
    "bl_number": "BL / AWB",
    "containers": "Containers",
    "risk_level": "Risk",
    "delay_hours": "Delay (hours)",
    "value_currency": "Value currency",
    "value": "Value",
    "owner": "Owner",
    "document": "Document",
    "document_type": "Document type",
    "provider": "Provided by",
    "stage": "Needed by",
    "level": "Level",
    "due_at": "Due",
    "overdue": "Overdue",
    "days_to_due": "Days to due",
    "doc_cutoff": "Documents cut-off",
    "note": "Note",
    "invoice_ref": "Invoice",
    "customer_country": "Country",
    "issue_date": "Invoice date",
    "due_date": "Due date",
    "days_overdue": "Days overdue",
    "bucket": "Ageing",
    "outstanding": "Outstanding",
    "bucket_current": "Not due yet",
    "bucket_1_30": "1-30 days",
    "bucket_31_60": "31-60 days",
    "bucket_61_90": "61-90 days",
    "bucket_90_plus": "Over 90 days",
    "lc_secured": "Under LC",
    "outstanding_base": "Outstanding (base)",
    "base_rate": "Rate to base",
    "base_rate_date": "Rate date",
    "invoice_date": "Invoice date",
    "declaration_number": "Declaration number",
    "declaration_date": "Declaration date",
    "port": "Customs office",
    "invoice_value": "Invoice value",
    "received": "Received",
    "awaiting_certificate": "Awaiting certificate",
    "deadline": "Deadline",
    "days_left": "Days left",
    "progress": "Realisation",
    "programme": "Programme",
    "blockers": "Blockers",
    "blocker": "First blocker",
    "expected": "Expected",
    "claimed": "Claimed",
    "pending": "Pending",
    "claim_deadline": "Claim by",
    "scrip_ref": "Credit reference",
    "broker": "Customs broker",
    "buyer_country": "Buyer country",
    "cleared_on": "Cleared on",
    "hs_codes": "HS codes",
    "fob_currency": "Declared currency",
    "fob_value": "Declared value",
    "fob_base_currency": "Customs currency",
    "fob_base": "Declared value (customs currency)",
    "fob_rate": "Customs exchange rate",
    "bl_date": "BL date",
    "realised": "Realised",
    "realisation": "Realisation",
    "certificate_number": "Realisation certificate",
    "certificate_date": "Certificate date",
}

REPORT_FILTERS: Final[dict[str, str]] = {
    "customer_id": "Customer",
    "product_id": "Product",
    "supplier_id": "Supplier",
    "shipment_id": "Shipment",
    "owner_id": "Owner",
    "currency": "Currency",
    "order_status": "Order status",
    "latest_ship_date": "Ship by",
    "late_only": "Late only",
    "trade_direction": "Direction",
    "status": "Status",
    "phase": "Phase",
    "ops_state": "Operations",
    "documents_state": "Documents",
    "money_state": "Money",
    "regulatory_state": "Regulatory",
    "mode": "Mode",
    "pol": "Port of loading",
    "pod": "Port of discharge",
    "destination_country": "Destination",
    "etd": "ETD",
    "eta": "ETA",
    "risk_level": "Risk",
    "provider": "Provided by",
    "stage": "Needed by",
    "level": "Level",
    "overdue_only": "Overdue only",
    "due_at": "Due",
    "bucket": "Ageing",
    "due_date": "Due date",
    "lc_secured": "Under LC only",
    "rate_source": "Rate source",
    "progress": "Realisation",
    "deadline": "Deadline",
    "invoice_date": "Invoice date",
    "programme": "Programme",
    "claim_deadline": "Claim by",
    "blocked_only": "Blocked only",
    "declaration_date": "Declaration date",
    "port": "Customs office",
    "realisation": "Realisation",
    "missing_declaration": "Without a customs declaration",
    "q": "Search",
}

REPORT_GROUPS: Final[dict[str, str]] = {
    "customer": "Customer",
    "product": "Product",
    "order": "Order",
    "currency": "Currency",
    "ship_month": "Ship-by month",
    "order_status": "Order status",
    "supplier": "Supplier",
    "phase": "Phase",
    "status": "Status",
    "ops_state": "Operations",
    "documents_state": "Documents",
    "money_state": "Money",
    "regulatory_state": "Regulatory",
    "pol": "Port of loading",
    "pod": "Port of discharge",
    "destination_country": "Destination",
    "etd_month": "ETD month",
    "risk_level": "Risk",
    "mode": "Mode",
    "forwarder": "Forwarder",
    "carrier": "Carrier",
    "owner": "Owner",
    "shipment": "Shipment",
    "provider": "Provided by",
    "stage": "Needed by",
    "document_type": "Document",
    "bucket": "Ageing",
    "due_month": "Due month",
    "customer_country": "Country",
    "progress": "Realisation",
    "deadline_month": "Deadline month",
    "port": "Customs office",
    "programme": "Programme",
    "invoice_month": "Invoice month",
    "realisation": "Realisation",
}

REPORT_OPTIONS: Final[dict[str, dict[str, str]]] = {
    "trade_direction": {"export": "Export", "import": "Import"},
    "mode": {
        "sea": "Sea",
        "air": "Air",
        "road": "Road",
        "rail": "Rail",
        "multimodal": "Multimodal",
    },
    "provider": {
        "us": "Us",
        "supplier": "Supplier",
        "buyer": "Buyer",
        "forwarder": "Forwarder",
        "carrier": "Carrier",
        "broker": "Customs broker",
        "authority": "Authority",
        "inspection_agency": "Inspection agency",
        "insurer": "Insurer",
        "bank": "Bank",
    },
    "stage": {
        "planning": "Planning",
        "booking": "Booking",
        "docs": "Documents",
        "customs": "Customs",
        "at_sea": "Sailing",
        "arrived": "Arrival",
        "payment": "Payment",
    },
    "level": {"mandatory": "Mandatory", "conditional": "Conditional"},
    "progress": {
        "not_received": "Nothing received",
        "part_received": "Part received",
        "awaiting_certificate": "Awaiting certificate",
        "complete": "Complete",
    },
    "rate_source": {"reference": "Reference", "bank": "Bank", "manual": "Manual"},
}

SEARCH: Final[dict[str, str]] = {
    "too_short": "Type at least 2 characters.",
    "no_match": "Nothing has that number.",
}

MATCHED_ON_LABELS: Final[dict[str, str]] = {
    "ref": "Number",
    "name": "Name",
    "trade_name": "Trade name",
    "sku": "SKU",
    "pi_number": "PI number",
    "customer_po_number": "Customer PO",
    "booking_number": "Booking number",
    "container_number": "Container number",
    "bl_number": "BL number",
    "transport_document_number": "BL / AWB number",
    "doc_number": "Document number",
    "original_filename": "File name",
    "lc_number": "LC number",
    "buyer_reference": "Buyer reference",
    "bank_reference": "Bank reference",
}

# History (W-06): field labels for audit changes not named elsewhere.
HISTORY_FIELD_LABELS: Final[dict[str, str]] = {
    "archived_at": "Archived",
    "assignee_user_id": "Assignee",
    "due_at": "Due",
    "remind_at": "Reminder",
    "priority": "Priority",
    "status": "Status",
    "title": "Title",
    "detail": "Details",
    "label": "Label",
    "body": "Text",
    "legal_name": "Legal name",
    "display_name": "Trade name",
    "name": "Name",
    "email": "Email",
    "phone": "Phone",
    "is_primary": "Primary",
    "is_default": "Default",
    "kind": "Kind",
    "line1": "Address line 1",
    "line2": "Address line 2",
    "city": "City",
    "region": "Region",
    "postal_code": "Postal code",
    "country": "Country",
}

RECORD_EVENT_LINES: Final[dict[str, str]] = {
    "task.created": "Task added: {title}",
    "task.updated": "Task updated: {title}",
    "task.archived": "Task removed: {title}",
    "task.restored": "Task restored: {title}",
    "task.reminder_due": "Task reminder: {title}",
    "comment.created": "Comment added",
    "comment.updated": "Comment edited",
    "comment.archived": "Comment removed",
    "file.linked": "File attached: {file_name}",
    "file.unlinked": "File removed: {file_name}",
    "file.updated": "File label changed: {file_name}",
    "interaction.logged": "Logged: {kind_label}",
    "export.requested": "Export requested: {resource_label}",
    "export.completed": "Export ready: {resource_label}",
    "export.failed": "Export failed: {resource_label}",
    "party.archived": "Party archived",
    "party.restored": "Party restored",
    "product.archived": "Product archived",
    "product.restored": "Product restored",
    "contact.archived": "Contact archived",
    "contact.restored": "Contact restored",
    "rule_pack.archived": "Rule pack archived",
    "rule_pack.restored": "Rule pack restored",
    "document_template.archived": "Template archived",
    "document_template.restored": "Template restored",
}
EVENT_LINES.update(RECORD_EVENT_LINES)


# ---------------------------------------------------------------- documents as records (ADR 0094/0095)

DOCUMENT_RECORDS: Final[dict[str, str]] = {
    "locked": "This document is finalised. Revise it to make a new version.",
    "not_current": "A newer version of this document exists. Open the latest one.",
    "generated_field": (
        "This is a generated document: change {fields} through its data or its record."
    ),
    "duplicate": "This record already has a current {name}. Archive or replace that one first.",
    "link_missing": "We couldn't find the {what} to link this document to.",
    "issuer_missing": "We couldn't find that issuer among your parties.",
    "updated": "Changed the details of {name}",
    "archived": "Archived {name}",
    "archived_cancel": "The document was archived.",
    "queued_message": "A message waiting to be sent attaches this document. Undo it or wait.",
    "subject_conflict": "Choose either a record (subject) or a shipment, order or purchase order.",
    "finalized": "Finalised {name} {number}",
    "finalize_received_blocked": "Resolve or accept the blocking findings first: {rules}.",
    "revised": "Revised {name} {number} (version {version}): {reason}",
    "revise_upload": (
        "This document was received, not generated. Upload the corrected file as a new version."
    ),
    "revise_not_final": "Only a finalised document is revised. Edit this draft's data instead.",
    "not_generated": "Only documents generated here have data behind them.",
    "data_saved": "Changed the data of {name} {number}",
    "override_path": "{path} can't be changed here.",
    "override_unknown": "{path} isn't part of this document's data.",
    "override_invalid": "These values don't fit the document: {paths}.",
    "override_reverted": "Back to master data",
    "against_other": "Compare versions of the same document.",
    "against_missing": "This document has no earlier version to compare with.",
    "dropped_overrides": "Dropped changes that no longer apply: {paths}.",
}

# ---------------------------------------------------------------- messages from records (ADR 0096)

MESSAGES: Final[dict[str, str]] = {
    "sent_by_person": "Sent by a person",
    "first_contact": (
        "This is the first message to {names}. Confirm that you want to write to them."
    ),
    "contact_missing": "That contact isn't one of {party}'s contacts.",
    "party_missing": "We couldn't find that party.",
    "no_address": "{name} has no {channel} in your contacts.",
    "whatsapp_one": "A WhatsApp message goes to one contact at a time.",
    "whatsapp_one_file": "A WhatsApp message carries one file. Send the others by email.",
    "whatsapp_window_file": (
        "{name} hasn't written to you on WhatsApp in the last 24 hours, so files can't be sent "
        "there now. Send them by email."
    ),
    "whatsapp_file_type": (
        "WhatsApp takes PDF, Word, Excel and PowerPoint files and JPEG or PNG images. Send "
        "{name} by email."
    ),
    "whatsapp_file_too_large": "{name} is too large for WhatsApp ({limit_mb} MB at most).",
    "whatsapp_caption": "With a file, a WhatsApp message is at most {limit} characters.",
    "whatsapp_window": (
        "{name} hasn't written to you on WhatsApp in the last 24 hours. Use a message template "
        "that WhatsApp has approved."
    ),
    "whatsapp_no_subject": "WhatsApp messages have no subject.",
    "attachment_missing": "We couldn't find one of the attached documents.",
    "attachment_superseded": "{name} has a newer version. Attach the latest one.",
    "attachment_archived": "{name} is archived and can't be sent.",
    "attachments_too_large": "The attachments are larger than {limit_mb} MB in total.",
    "body_required": "Write the message or choose a template.",
    "missing_fields": "The message still needs: {fields}.",
    "send_at_past": "Choose a time in the future.",
    "send_at_far": "Messages can be scheduled up to {days} days ahead.",
    "template_channel": "This template is for {channel} messages.",
    "summary_record": "{channel} to {party} from {record}",
    "summary": "{channel} to {party}",
    "trigger": "{name} wrote this message from {record}.",
    "reasoning": "Written and checked by a person; sent from the record.",
    "if_approved": "It goes to {contacts} after the undo window.",
    "queued": "Queued a message to {party}",
    "thread_no_party": "Link this conversation to a party first, so the reply goes to its contacts.",
    "thread_no_contact": "None of {party}'s contacts can be reached on {channel}.",
    "reply_subject": "Re: {subject}",
    "log_subject_kind": "The communication log covers records, not {kind}.",
    "channel_email": "Email",
    "channel_whatsapp": "WhatsApp",
    "bad_cursor": "This page link is no longer valid. Reload the list.",
}

MESSAGE_STATUS_LABELS: Final[dict[str, str]] = {
    "scheduled": "Scheduled",
    "queued": "Waiting to send",
    "sending": "Sending",
    "sent": "Sent",
    "failed": "Not sent",
    "cancelled": "Undone",
    "received": "Received",
}

MESSAGE_TEMPLATES: Final[dict[str, str]] = {
    "not_found": "Message template not found.",
    "name_taken": "Another message template already has this name.",
    "invalid": "The template can't be used: {reason}",
    "unknown_fields": "These merge fields don't exist: {fields}.",
    "whatsapp_needs_language": "Give the WhatsApp template's language too.",
    "email_only_subject": "Only email templates have a subject.",
    "wrong_subject": "This template is for {kinds}.",
    "created": "Added message template {name}",
    "updated": "Changed message template {name}",
    "archived": "Archived message template {name}",
    "missing": "[missing: {field}]",
}

MESSAGE_PURPOSE_LABELS: Final[dict[str, str]] = {
    "quote_cover": "Quotation cover",
    "si_to_forwarder": "Shipping instructions to forwarder",
    "shipment_advice": "Shipment advice",
    "payment_reminder": "Payment reminder",
    "document_cover": "Documents cover",
    "general": "General",
}

INBOX_ACTIONS: Final[dict[str, str]] = {
    "assignee_not_member": "Assign the conversation to an active member who can see it.",
    "assigned": "Assigned the conversation to {name}",
    "unassigned": "Unassigned the conversation",
    "archived": "Archived the conversation",
    "unarchived": "Moved the conversation back to the inbox",
    "read": "Marked the conversation as read",
    "unread": "Marked the conversation as unread",
    "attachment_not_found": "Attachment not found.",
    "attachment_not_stored": "This attachment hasn't been downloaded yet. Try again shortly.",
    "attachment_risky": "This attachment was flagged as unsafe and can't be saved.",
    "attachment_saved": "Saved {name} from a message",
}
# ---------------------------------------------------------------- customs, LC and bank (C4)

SUBJECT_LABELS.update(
    {"customs_declaration": "Customs declaration", "bank_submission": "Bank submission"}
)
MATCHED_ON_LABELS.update({"declaration_number": "Declaration number"})

# Declaration validation (ADR 0098). Pack-specific messages live in the pack.
CUSTOMS_ISSUES: Final[dict[str, str]] = {
    "line_duplicate": "Two lines have the same line number.",
    "number_and_date": "Give the declaration number and its date together.",
    "number_format": "{label} doesn't look right: {hint}.",
    "number_unusual": "{label} is unusual ({hint}); check it against the filed copy.",
    "office_required": "{label} is needed once the declaration is filed.",
    "office_format": "{label} doesn't look right: {hint}.",
    "rate_required": "Give the exchange rate used on the declaration.",
    "base_value_mismatch": (
        "Value times rate is {expected} {currency}; the value in {currency} doesn't match."
    ),
    "lines_total_mismatch": "The lines add up to {total}; the declaration says {value}.",
    "field_unknown": "{key} isn't a field of this declaration.",
    "field_required": "{label} is required.",
    "field_invalid": "{label} must be {hint}.",
}

CUSTOMS: Final[dict[str, str]] = {
    # customs job and checklist (CUS-02/03)
    "job_saved": "{ref}: customs broker job saved",
    "document_not_found": "One of those documents doesn't exist in this workspace.",
    "broker_not_found": "Choose a customs broker from your parties.",
    "broker_role": "That party isn't marked as a customs broker; add the role to it first.",
    "checklist_source": "Upload the checklist file or choose a document we already hold (one).",
    "checklist_duplicate": "This file is already checklist version {version}.",
    "checklist_added": "{ref}: customs checklist version {version} received",
    "checklist_not_found": "Checklist version not found.",
    "checklist_decided": "This checklist version has already been decided.",
    "checklist_not_latest": "A newer checklist version exists; review that one.",
    "checklist_approved": "{ref}: customs checklist version {version} approved",
    "checklist_returned": (
        "{ref}: customs checklist version {version} returned with {count} correction(s)"
    ),
    # declarations (CUS-01/04/05)
    "declaration_not_found": "Customs declaration not found.",
    "shipment_not_found": "Choose a shipment from this workspace.",
    "declaration_type_unknown": "{code} isn't a declaration type for {country}.",
    "declaration_direction": "A {name} isn't used on {direction} shipments.",
    "declaration_invalid": "Some fields of the {name} need attention.",
    "number_taken": "Declaration {number} of that date is already recorded.",
    "product_not_found": "One of those products doesn't exist in this workspace.",
    "declaration_added": "{label} recorded for {ref}",
    "declaration_updated": "{label} updated ({ref})",
    "declaration_cleared": (
        "This declaration is cleared: its number, date and type can't change. Record an "
        "amendment instead."
    ),
    "declaration_cancelled_closed": "This declaration is cancelled and can't be changed.",
    "declaration_not_filed": "Record the declaration's number and date before its events.",
    "event_kind_unknown": "{kind} isn't an event of a {name}.",
    "event_ref_required": "Give the {label}.",
    "event_before_declaration": "The event can't be dated before the declaration.",
    "event_before_clearance": "The goods can't exit before customs cleared them.",
    "event_in_future": "The event can't be dated in the future.",
    "already_cleared": "Clearance is already recorded for this declaration.",
    "not_cleared": "Record the clearance before the exit.",
    "already_exited": "The exit is already recorded for this declaration.",
    "event_recorded": "{event}: {label} ({ref})",
    "cancel_after_clearance": (
        "A cleared declaration can't be cancelled here; record an amendment with customs."
    ),
    "declaration_cancelled": "{label} cancelled: {reason}",
}
_REQUIREMENT_LABELS.update(
    {
        "customs:filed": "a customs declaration filed",
        "customs:cleared": "customs clearance recorded on the declaration",
        "bank:lodged": "the documents lodged with a bank",
    }
)

LC_STATUS_LABELS: Final[dict[str, str]] = {
    "draft_received": "Draft received",
    "received": "Received",
    "under_review": "Under review",
    "amendment_requested": "Amendment requested",
    "accepted": "Accepted",
    "utilized": "Utilised",
    "expired": "Expired",
    "closed": "Closed",
    "cancelled": "Cancelled",
}

LC_LIFECYCLE: Final[dict[str, str]] = {
    "updated": "LC {number}: terms edited",
    "moved": "LC {number}: {status}",
    "lc_closed": "LC {number} is {status}; it can't be changed.",
    "dates": "The latest shipment and issue dates can't be after the expiry date.",
    "illegal_transition": "An LC that is {status} can't move to {to}.",
    "reason_required": "Give a reason to cancel the LC.",
    "has_drawings": "Bank submissions are drawn under this LC; cancel or refuse them first.",
    "open_drawings": (
        "Bank submissions under this LC are still open; settle or refuse them before closing."
    ),
    "not_expired": "This LC hasn't reached its expiry date yet.",
    "clause_unknown": "These clauses aren't on this LC: {keys}.",
    "clause_twice": "Each clause can be decided once.",
    "amend_needs_wording": "Say what the clause should say (or why) when asking for an amendment.",
    "risk_needs_comment": "Say why the risk is acceptable.",
    "scrutiny_saved": (
        "LC {number}: scrutiny saved ({ok} OK, {amend} to amend, {accept_risk} risk accepted)"
    ),
    "link_target_not_found": "Choose a sales order or shipment from this workspace.",
    "link_exists": "This LC is already linked to that record.",
    "link_not_found": "Link not found.",
    "link_in_use": (
        "Bank submissions under this LC cover that shipment; cancel or refuse them first."
    ),
    "linked": "LC {number}: linked to a {kind}",
    "unlinked": "LC {number}: unlinked from a {kind}",
}

LC_SCRUTINY_FLAGS: Final[dict[str, str]] = {
    "soft_clause": "Controlled by the applicant (a soft clause): consider an amendment",
    "presentation_period_short": "Presentation period shorter than 21 days (UCP 600 art. 14(c))",
    "presentation_window_short": (
        "Less time between the latest shipment date and expiry than the presentation period"
    ),
    "expiry_passed": "The expiry date has passed",
    "latest_shipment_passed": "The latest shipment date has passed",
    "transhipment_prohibited": "Transhipment not allowed: check the routing with the carrier",
}

BANK_ROUTE_LABELS: Final[dict[str, str]] = {
    "lc": "Under LC",
    "dp": "D/P (documents against payment)",
    "da": "D/A (documents against acceptance)",
    "direct": "Direct to buyer",
}

BANK_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "submitted": "Submitted to bank",
    "forwarded": "Forwarded by bank",
    "accepted": "Accepted",
    "settled": "Settled",
    "refused": "Refused",
    "cancelled": "Cancelled",
}

DISCREPANCY_RESOLUTION_LABELS: Final[dict[str, str]] = {
    "open": "Open",
    "waiver_sought": "Waiver sought",
    "corrected": "Corrected",
    "waived": "Waived",
    "refused": "Refused",
}

BANK_SUBMISSIONS: Final[dict[str, str]] = {
    "not_found": "Bank submission not found.",
    "created": "Bank submission {ref} recorded ({route})",
    "updated": "Bank submission {ref} updated",
    "moved": "Bank submission {ref}: {status}",
    "accepted": "Bank submission {ref}: accepted, matures {maturity}",
    "locked": (
        "This bill is with the bank: only its reference, the counterparty bank, notes and "
        "documents can change."
    ),
    "required": "{field} can be changed but not removed.",
    "illegal_transition": "A bill that is {status} can't move to {to}.",
    "use_acceptance": "Record the acceptance with its date and maturity.",
    "reason_required": "Give a reason.",
    "date_required": "Give the date.",
    "future_date": "The date can't be in the future.",
    "acceptance_not_applicable": (
        "Only usance bills (D/A, or a tenor after sight) that are with the bank are accepted."
    ),
    "acceptance_before_submission": "The bill can't be accepted before it was submitted.",
    "open_discrepancies": "{count} discrepancy(ies) are still open; resolve them first.",
    "bank_not_found": "Choose the bank from your parties.",
    "bank_role": "That party isn't marked as a bank; add the role to it first.",
    "drawee_not_found": "Choose the drawee from your parties.",
    "account_not_found": "Choose one of the company's bank accounts.",
    "shipment_not_found": "Choose shipments from this workspace.",
    "document_not_found": "One of those documents doesn't exist in this workspace.",
    "document_twice": "Each document once.",
    "lc_not_found": "Choose a letter of credit from this workspace.",
    "lc_currency": "A bill under this LC is drawn in {currency}.",
    "lc_amount_exceeded": "This LC has {available} {currency} left to draw.",
    "discrepancy_not_found": "Discrepancy not found.",
    "discrepancy_not_presented": (
        "Discrepancies are recorded once the documents are with the bank."
    ),
    "discrepancy_before_submission": "A discrepancy can't be dated before the submission.",
    "discrepancy_added": "Bank submission {ref}: discrepancy recorded",
    "discrepancy_updated": "Bank submission {ref}: discrepancy {status}",
    "discrepancy_resolved": "This discrepancy is resolved and can't change.",
    "fee_currency": "A discrepancy fee needs its currency (and a currency its amount).",
    "resolved_before_raised": "A discrepancy can't be resolved before it was raised.",
    "resolved_on_open": "An open discrepancy has no resolution date.",
    "presented_after_expiry": "Presented after the LC expired on {expiry} (UCP 600 art. 6(e)).",
    "late_presentation": (
        "Presented later than {days} days after shipment ({deadline}, UCP 600 art. 14(c))."
    ),
    "maturity_task": "{ref} matures today: check the proceeds with the bank",
    "maturity_detail": "The bill was accepted; follow up with the bank if the proceeds aren't in.",
}
TIMER_KIND_LABELS.update({"bank_submission.maturity": "a bank bill reaching maturity"})

# Sanctions and denied-party screening (ADRs 0234, 0235).
SCREENING: Final[dict[str, str]] = {
    "unresolved": (
        "{names} may match a sanctions or denied-party list. An owner or finance person must "
        "review the match and clear or confirm it with a reason before you {action}."
    ),
    "confirmed_hold": (
        "{names} is confirmed as a match on a sanctions or denied-party list. You can't "
        "{action} unless an owner authorises the trade with its licence or legal basis."
    ),
    "action_confirm_order": "confirm this order",
    "action_finalize_document": "finalise this document",
    "action_finalize_invoice": "finalise this invoice",
    "match_not_found": "Screening match not found.",
    "screening_not_found": "Screening not found.",
    "match_superseded": (
        "A newer screening of this party replaced this match. Review the party's latest screening."
    ),
    "reason_short": "Give a reason of at least {min} characters; it is kept with the decision.",
    "no_lists": "No sanctions list is loaded yet, so nothing was screened.",
    "partial": "Incomplete screening. Lists not checked: {lists}.",
    "screened_clear": "Screened {name} against {lists}: no match",
    "screened_hits": "Screened {name} against {lists}: {count} possible match(es) to review",
    "decided_cleared": "Cleared {list} entry {ref} ({listed}) for {name}: {reason}",
    "decided_confirmed": "Confirmed {list} entry {ref} ({listed}) as {name}: {reason}",
    "decided_authorised": (
        "Authorised trade with {name}, confirmed as {list} entry {ref} ({listed}), under "
        "{reference}: {reason}"
    ),
    "authorise_owner_only": "Only an owner can authorise a trade with a confirmed listed party.",
    "authorisation_reference_required": (
        "Name the licence, general licence or legal basis that permits this trade."
    ),
    "check_official": (
        "Lists are copies of the publishers' files. Check the official publication before "
        "acting on a match."
    ),
}
TIMER_KIND_LABELS.update({"screening.rescreen": "a sanctions re-screen after a list update"})
EVENT_LINES.update(
    {
        "party.screened": "Sanctions screening: {match_count} possible match(es)",
        "screening_match.decided": "Sanctions match {decision}",
    }
)

# Workspace setup (ADRs 0119-0120): tax-id review, onboarding, two-factor policy, screening.
SETUP: Final[dict[str, str]] = {
    "tax_ids_flagged": "Tax ids flagged for review: {types}",
    "tax_ids_rechecked": "Tax ids rechecked",
    "onboarding_step_unknown": "{step} is not an onboarding step.",
    "onboarding_step_required": "{label} can't be skipped: documents need the company's details.",
    "onboarding_step_incomplete": "{label} isn't finished yet: {missing}",
    "onboarding_completed": "Onboarding step completed: {label}",
    "onboarding_skipped": "Onboarding step skipped: {label}",
    "two_factor_required": (
        "This workspace requires two-factor sign-in. Turn on two-factor authentication in your "
        "account security settings, then sign in again."
    ),
    "two_factor_enable_first": (
        "Turn on two-factor authentication for your own account and sign in with it before "
        "requiring it for everyone."
    ),
    "security_updated": "Sign-in security changed",
    "sso_note": (
        "Single sign-on (SAML or OIDC) is set up for your company's email domain by EximFlow "
        "support in the sign-in provider; contact support to connect your identity provider."
    ),
    "jurisdiction_restricted": (
        "EximFlow can't be offered to companies in {jurisdiction} because of international "
        "sanctions. If this is wrong, contact support."
    ),
    "jurisdiction_review": "Workspace flagged for a sanctions review: {jurisdiction}",
    "workspace_refused": (
        "This workspace couldn't be opened because of international sanctions. If this is wrong, "
        "contact support."
    ),
}

ONBOARDING_STEPS: Final[dict[str, str]] = {
    "company": "Company details",
    "registrations": "Registrations",
    "bank": "Bank account",
    "team": "Team",
    "data_import": "Import data",
    "channels": "Email and WhatsApp",
    "trade_lanes": "Trade lanes",
}

# What a step still needs (shown when it isn't done, and in 409 onboarding_step_incomplete).
ONBOARDING_STEP_HINTS: Final[dict[str, str]] = {
    "company.legal_name": "add the company's legal name",
    "company.address": "add the registered address",
    "company.country": "choose the company's country",
    "company.currency": "choose the base currency",
    "registrations": "add at least one registration (tax id, export licence...)",
    "bank": "add the bank account buyers pay into",
    "team": "invite a colleague",
    "data_import": "import or add your parties and products",
    "channels": "connect an email or WhatsApp account",
    "trade_lanes": "install the document rules for your trade lanes",
}

EVENT_LINES.update(
    {
        "party.tax_ids_flagged": "Tax ids flagged for review",
        "onboarding.step_completed": "Onboarding: {label} done",
        "onboarding.step_skipped": "Onboarding: {label} skipped",
        "workspace.security_updated": "Sign-in security changed",
    }
)
# ---------------------------------------------------------------- desks (ADR 0210 §4, ADR 0211)

DESK_NAMES: Final[dict[str, str]] = {
    "documentation": "Documentation desk",
    "logistics": "Logistics desk",
    "collections": "Collections desk",
    "sales": "Sales desk",
}

DESK_CASE_STATUS_LABELS: Final[dict[str, str]] = {
    "active": "Working",
    "paused": "Paused",
    "closed": "Closed",
}

DESK_TURN_STATUS_LABELS: Final[dict[str, str]] = {
    "completed": "Done",
    "stale": "Record changed meanwhile: planned again",
    "deferred": "Waiting to try again",
    "failed": "Something went wrong",
    "skipped": "Nothing done",
    "needs_review": "Needs a person to look",
}

DESK_TRIGGER_LABELS: Final[dict[str, str]] = {
    "opened": "Record created",
    "event": "Something changed on the record",
    "timer": "Planned check",
    "person": "Asked by a person",
    "replan": "Planned again after a change",
    "handoff": "Handed over by another desk",
}

DESK_PROVENANCE_LABELS: Final[dict[str, str]] = {
    "person": "Entered by a person",
    "master_data": "From your master data",
    "deterministic": "Worked out from your records",
    "external_system": "From a carrier or bank system",
    "ai_trusted_input": "Suggested by AI from your records",
    "ai_untrusted_input": "Read by AI from an outside message or document",
}

DESK_OUTCOME_LABELS: Final[dict[str, str]] = {
    "done": "Done",
    "unchanged": "Already done",
    "proposed": "Sent to Approvals",
    "enqueued": "Started",
    "waiting": "Waiting",
    "deferred": "Later",
    "not_selected": "Not now",
    "refused": "Refused",
    "failed": "Failed",
    "rolled_back": "Undone: the record changed meanwhile",
}

DESK_REASONS: Final[dict[str, str]] = {
    "daily_cap": "Reached today's limit of {limit} looks at this record; it continues tomorrow.",
    "paused": "Paused by a person.",
    "closed": "Nothing left to do on this record.",
    "feature_off": "This desk is turned off.",
    "desk_unavailable": "This desk isn't available here.",
    "over_budget": "This record's AI budget for the month is used up; working in the default order.",
    "snapshot_too_large": "Too much to weigh at once; working in the default order.",
    "no_selector": "Working in the default order.",
    "stale_record": "The record changed while AI was planning; it planned again.",
    "unknown_candidate": "AI picked a step that wasn't offered; nothing was done.",
    "duplicate_choice": "AI picked the same step twice; nothing was done.",
    "two_for_one_item": "AI picked two steps for one item; nothing was done.",
    "deferred_past_deadline": "AI tried to put a step off past its deadline; nothing was done.",
    "no_valid_output": "AI's answer couldn't be used; nothing was done.",
    "providers_unavailable": "AI couldn't be reached; it tries again shortly.",
    "plan_failed": "Something went wrong while planning; it tries again on the next change.",
}

DESK_ERRORS: Final[dict[str, str]] = {
    "not_found": "Nothing found for this desk and record.",
    "command_not_allowed": "AI isn't allowed to make this change.",
    "command_refused_line": "{actor} was refused: {command}",
    "bad_command": "AI asked for a change that isn't valid.",
    "version_unknown": "AI tried to change a record it hadn't read.",
    "stale_record": "The record changed after AI read it. AI will look again.",
    "record_changed": "The record changed after AI suggested this. Reject it; AI suggests again "
    "if it's still needed.",
    "record_change_not_allowed": "AI can't suggest this kind of change.",
    "already_paused": "AI is already paused on this record.",
    "not_paused": "AI isn't paused on this record.",
    "closed": "Nothing is left for AI on this record.",
    "desk_unavailable": "This desk isn't available in this workspace.",
    "handoff_to_itself": "A desk can't hand work to itself.",
}

DESK_ACTIVITY: Final[dict[str, str]] = {
    "opened": "{desk} started working on this record",
    "paused": "{desk} paused",
    "resumed": "{desk} resumed",
    "woken": "{desk} asked to look now",
    "closed": "{desk} finished: nothing left to do",
    "turn": "{desk}: {status}",
    "handoff": "{source} handed this to the {target}",
}
# ---------------------------------------------------------------- money gaps (ADR 0121-0123)

MONEY: Final[dict[str, str]] = {
    # Advances against orders (ADR 0121).
    "advance_not_found": "We couldn't find that advance.",
    "advance_order_not_agreed": (
        "Hold an advance for an order once its proforma is issued or it is confirmed (not a "
        "draft, closed or cancelled order)."
    ),
    "advance_other_customer": "This payment came from another customer than the order's.",
    "advance_exceeds_payment": "That is more than is left on the payment ({left}).",
    "advance_proforma_invalid": "Choose an issued proforma invoice of this order.",
    "advance_proforma_currency": "Proforma {invoice} is in {currency}; answer it with a {currency} advance.",
    "advance_proforma_exceeds": "That is more than is still due on proforma {invoice}.",
    "proforma_takes_advance": (
        "{invoice} is a proforma invoice: hold the payment as an advance for its order instead."
    ),
    "advance_released": "This advance was released.",
    "advance_nothing_left": "Everything on this advance is already applied.",
    "advance_exceeds_left": "These lines add up to more than is left on the advance ({left}).",
    "advance_other_order": (
        "{invoice} belongs to another order. Release the advance and hold it for that order "
        "instead."
    ),
    "advance_needs_commercial": "Apply an advance to commercial invoices; {invoice} is a proforma.",
    "advance_applied": "Undo the applications of this advance before releasing it.",
    "application_not_found": "We couldn't find that application of the advance.",
    "application_reversed": "This application is already undone.",
    "use_advance_undo": "Undo this application from its advance.",
    # Payments out (ADR 0122).
    "outgoing_payment_not_found": "We couldn't find that payment.",
    "payee_not_found": "Choose the payee from your parties.",
    "payee_role": (
        "Payments out go to suppliers and service providers; {party} is only on the buyer side."
    ),
    "purchase_order_not_found": "Choose a purchase order from this workspace.",
    "purchase_order_not_issued": (
        "Pay against a purchase order once it is issued (not a draft or cancelled order)."
    ),
    "payee_not_supplier": "That purchase order is with another supplier.",
    "exceeds_purchase_order": (
        "That would pay more than the purchase order total ({left} left to pay)."
    ),
    "outgoing_payment_locked": (
        "This payment is recorded: only its notes and references can change. Cancel it and "
        "record it again to change the rest."
    ),
    "outgoing_payment_cancelled": "This payment is cancelled.",
    "outgoing_illegal_transition": "A {status} payment can't become {to}.",
    "nothing_changed": "Nothing to change.",
    "party_not_found": "We couldn't find that party.",
    # Realised FX (ADR 0123).
    "range_order": "The start date must be on or before the end date.",
    "range_too_large": "Too many matches in that period; choose a shorter one.",
}

MONEY_LABELS: Final[dict[str, str]] = {
    "no_shipment": "Not on a shipment",
    "payment_of": "Payment of {date}",
}

ADVANCE_STATUS_LABELS: Final[dict[str, str]] = {
    "held": "Held",
    "partially_applied": "Partly applied",
    "applied": "Applied",
    "released": "Released",
}

OUTGOING_PAYMENT_STATUS_LABELS: Final[dict[str, str]] = {
    "drafted": "Draft",
    "recorded": "Recorded",
    "cancelled": "Cancelled",
}

OUTGOING_PAYMENT_KIND_LABELS: Final[dict[str, str]] = {
    "advance": "Advance",
    "payment": "Payment",
}

OUTGOING_PAYMENT_METHOD_LABELS: Final[dict[str, str]] = {
    "bank_transfer": "Bank transfer",
    "cheque": "Cheque",
    "card": "Card",
    "cash": "Cash",
    "other": "Other",
}

STATEMENT_LINE_LABELS: Final[dict[str, str]] = {
    "invoice": "Invoice {ref}",
    "debit_note": "Debit note {ref}",
    "credit_note": "Credit note {ref}",
    "receipt": "Payment received for {ref}",
    "bank_charges": "Bank charges allowed on {ref}",
    "advance_received": "Advance received for {ref}",
    "advance_applied": "Advance applied to {ref}",
    "unmatched_receipt": "Payment received, not yet matched",
}

FX_BASIS_LABELS: Final[dict[str, str]] = {
    "base": "Base currency",
    "stored": "Rate the invoice was booked at",
    "rate_table": "Recorded exchange rate",
    "bank_conversion": "The bank's conversion",
}

REALISED_FX_STATUS_LABELS: Final[dict[str, str]] = {
    "computed": "Computed",
    "booked_rate_missing": "Add the rate on the invoice date",
    "realised_rate_missing": "Add the rate on the payment date",
}

REALISED_FX_KIND_LABELS: Final[dict[str, str]] = {
    "receipt": "Payment",
    "advance": "Advance applied (no gain or loss)",
}

DASHBOARD_PERIOD_LABELS: Final[dict[str, str]] = {
    "month": "This month",
    "quarter": "This quarter",
    "year": "This financial year",
}

PROCEEDS_SOURCE_LABELS: Final[dict[str, str]] = {
    "invoice": "Not paid yet",
    "realisation": "Paid; realisation not complete",
}

ALERT_SEVERITY_LABELS: Final[dict[str, str]] = {
    "critical": "Act now",
    "warning": "Needs attention",
    "info": "For information",
}

ALERTS: Final[dict[str, str]] = {
    "overdue_90_plus": "{count} invoice(s) more than 90 days overdue",
    "overdue": "{count} invoice(s) overdue",
    "shipment_blocking": "{ref}: {reason}",
    "shipment_blocking_no_reason": "{ref} is blocked",
    "proceeds_deadline_passed": "{count} export(s) past the deadline to realise proceeds",
    "proceeds_deadline_near": "{count} export(s) must realise proceeds within {days} days",
    "approvals_waiting": "{count} approval(s) waiting more than a day",
    "fx_rates_missing": "Add exchange rates to {base} for {currencies} to see totals in {base}",
    "receipts_unmatched": "{count} payment(s) received but not matched to invoices",
    "advance_on_closed_order": "{count} advance(s) held on closed or cancelled orders",
}

PAYMENT_EVENTS.update(
    {
        "advance.held": "Payment held as an advance for an order",
        "advance.applied": "Advance applied to invoices",
        "advance.application_reversed": "Advance application undone",
        "advance.released": "Advance released",
        "outgoing_payment.drafted": "Payment out drafted",
        "outgoing_payment.updated": "Payment out changed",
        "outgoing_payment.recorded": "Payment out recorded",
        "outgoing_payment.cancelled": "Payment out cancelled",
    }
)
SUBJECT_LABELS.update({"outgoing_payment": "Payment out"})


# ---------------------------------------------------------------- sell extras (ADRs 0136-0138)

SUBJECT_LABELS.update({"sample": "Sample"})
MATCHED_ON_LABELS.update({"tracking_number": "Tracking number"})
DOCUMENT_TYPES.update({"LC_TERMS": "LC terms sheet"})
TIMER_KIND_LABELS.update({"sample.feedback_due": "asking a buyer for feedback on a sample"})
LC_SCRUTINY_FLAGS.update(
    {
        "terms_sheet_deviation": "Differs from the terms sheet we sent the buyer",
        "not_in_terms_sheet": "Not in the terms sheet we sent the buyer: check we can comply",
    }
)

# One line per difference between a buyer's PO and the quotation (ADR 0136).
BUYER_PO_DIFFERENCES: Final[dict[str, str]] = {
    "currency": "The PO is in {ordered}; we quoted in {quoted}.",
    "incoterm": "The PO says {ordered}; we quoted {quoted}.",
    "payment_method": "The PO's payment method is {ordered}; we quoted {quoted}.",
    "incoterm_place": "The PO names the place as “{ordered}”; we quoted “{quoted}”.",
    "payment_terms": "The PO's payment terms read “{ordered}”; we quoted “{quoted}”.",
    "ship_date_new": "The PO asks for shipment by {ordered}; the order has no latest date yet.",
    "ship_date_earlier": "The PO asks for shipment by {ordered}, before the order's {quoted}.",
    "partial_shipment_allowed": "The PO doesn't allow partial shipments; the order does.",
    "transhipment_allowed": "The PO doesn't allow transhipment; the order does.",
    "line_not_quoted": "PO line {n} isn't on {ref}.",
    "line_not_ordered": "Quoted line {q} ({description}) isn't on the PO.",
    "matched_by_position": "PO line {n} names no product or code; it was matched to line {q} by position.",
    "line_product": "PO line {n} names a different product from quoted line {q}.",
    "unit_incompatible": "PO line {n} is in {ordered}, which can't be compared with {quoted}.",
    "unit_converted": "PO line {n} is in {ordered}; compared with the quoted {quoted} after conversion.",
    "quantity": "PO line {n} orders {ordered}; we quoted {quoted}.",
    "price_lower": "PO line {n} pays {ordered}, less than the quoted {quoted}.",
    "price_higher": "PO line {n} pays {ordered}, more than the quoted {quoted}.",
    "line_amount": "PO line {n}'s amount isn't the quantity times the price ({expected}).",
    "total": "The PO's total isn't the sum of its lines ({expected}).",
    "document_not_planned": "The PO asks for “{name}”, which isn't among the documents planned.",
    "document_unknown": "The PO asks for “{name}”: check what it is and that we can provide it.",
    "marking": "The PO gives marking instructions: follow them on the packing.",
    "quotation_expired": "The PO is dated after the quotation's validity ({until}).",
}

BUYER_PO_DECISION_LABELS: Final[dict[str, str]] = {
    "pending": "Waiting for a decision",
    "accepted": "Accepted as in the PO",
    "rejected": "Buyer asked to amend the PO",
}

BUYER_PO: Final[dict[str, str]] = {
    "not_found": "Buyer PO not found.",
    "none": "No buyer PO has been captured on this order.",
    "superseded": "A newer capture of the buyer's PO replaced this one.",
    "order_closed": "The sales order is {status}: its buyer PO can't change.",
    "document_not_found": "That document isn't on this sales order.",
    "document_archived": "That document is archived.",
    "document_not_ready": "The document is still being prepared. Try again in a moment.",
    "document_no_text": "No text could be read from this document. Type the PO's terms instead.",
    "read_failed": "The PO couldn't be read. Type its terms instead.",
    "not_a_po": "This document doesn't look like a purchase order.",
    "difference_unknown": "Difference {id} isn't on this buyer PO.",
    "difference_resolved": "That difference no longer applies.",
    "difference_info": "Information only: no decision is needed for this difference.",
    "difference_twice": "Decide each difference once.",
    "reject_needs_note": "Say what the buyer must change.",
    "differences_open": (
        "The buyer's PO differs from the quotation: decide each difference before confirming "
        "({pending} waiting, {rejected} sent back to the buyer)."
    ),
    "not_reviewed": "The PO was read by AI: check its values before confirming the order.",
    "product_unknown": "Line {n}: that product isn't in your catalogue.",
    "lines_twice": "Each PO line number can be used once.",
    "captured": "Buyer PO {po} captured on sales order {ref} (revision {rev})",
    "read_by_ai": "Buyer PO read by AI on sales order {ref} (revision {rev})",
    "updated": "Buyer PO on sales order {ref} corrected (revision {rev})",
    "decided": "Sales order {ref}: {accepted} PO differences accepted, {rejected} sent back",
}

SAMPLES: Final[dict[str, str]] = {
    "not_found": "Sample not found.",
    "customer_not_found": "Choose a customer from your parties.",
    "not_a_customer": "{name} isn't marked as a customer.",
    "requirement_not_found": "That enquiry isn't in this workspace.",
    "requirement_other_customer": "That enquiry is from another customer.",
    "product_not_found": "Line {n}: that product isn't in your catalogue.",
    "bad_transition": "A {current} sample can't become {target}.",
    "reason_required": "Give a reason for cancelling the sample.",
    "not_editable": "A {status} sample can't change its request or lines.",
    "not_a_draft": "Only a requested sample can be archived. Cancel it instead, with a reason.",
    "dispatch_status": "Only a requested or prepared sample can be dispatched.",
    "dispatch_future": "The dispatch date can't be in the future.",
    "dispatch_before_request": "The dispatch date can't be before the request.",
    "feedback_due_before_dispatch": "Ask for feedback after the sample is dispatched.",
    "feedback_status": "Feedback is recorded on a dispatched sample.",
    "feedback_before_dispatch": "Feedback can't be dated before the dispatch.",
    "feedback_future": "The feedback date can't be in the future.",
    "feedback_needs_notes": "Say why the buyer rejected the sample.",
    "required_before_request": "The required-by date can't be before the request.",
    "convert_status": "Only a sample the buyer approved becomes a quotation.",
    "convert_line_unknown": "Line {line} isn't on this sample.",
    "convert_needs_product": "Line {line} has no catalogued product to quote.",
    "costs_currency": "Give the currency of the sample's costs.",
    "created": "Sample {ref} requested",
    "updated": "Sample {ref} updated",
    "moved": "Sample {ref}: {status}",
    "dispatched": "Sample {ref} dispatched by {courier} ({tracking})",
    "feedback": "Sample {ref}: buyer feedback {outcome}",
    "converted": "Sample {ref} converted to quotation {quotation}",
    "archived": "Sample {ref} archived",
    "feedback_task": "Ask {customer} for feedback on sample {ref}",
    "feedback_detail": "Sample {ref} was dispatched on {dispatched}; no feedback recorded yet.",
}

SAMPLE_STATUS_LABELS: Final[dict[str, str]] = {
    "requested": "Requested",
    "prepared": "Prepared",
    "dispatched": "Dispatched",
    "approved": "Approved by the buyer",
    "rejected": "Rejected by the buyer",
    "converted": "Converted to a quotation",
    "cancelled": "Cancelled",
}

LC_TERMS: Final[dict[str, str]] = {
    "not_found": "LC terms sheet not found.",
    "not_priced": "Price the sales order before preparing LC terms ({missing}).",
    "order_closed": "The sales order is {status}: no LC terms can be prepared.",
    "not_draft": "Only a draft terms sheet can be edited. Prepare a new revision instead.",
    "already_sent": "This terms sheet is already marked as sent.",
    "superseded": "A newer terms sheet replaced this one.",
    "sent_before_created": "A terms sheet can't be sent before it was prepared.",
    "expiry_before_shipment": "The expiry date must be after the latest shipment date.",
    "none_for_lc": "No LC terms sheet is linked to this letter of credit's orders.",
    "created": "LC terms sheet {ref} (revision {rev}) prepared for sales order {order}",
    "updated": "LC terms sheet {ref} (revision {rev}) edited",
    "sent": "LC terms sheet {ref} (revision {rev}) marked as sent",
    "default_expiry_place": "In {country}, at the counters of the nominated bank",
    "default_available": "Any bank, by negotiation",
    "default_confirmation": "May add",
    "default_charges": (
        "All bank charges outside the issuing bank's country for the applicant's account"
    ),
    "default_rules": "UCP latest version",
    "any_port_in": "Any port in {country}",
    "condition_third_party": "Third-party documents acceptable, except drafts and invoices.",
    "condition_dated_before": "Documents dated before the LC issue date are acceptable.",
    "condition_short_form": "Short-form and blank-back bills of lading are acceptable.",
}

LC_TERMS_FIELD_LABELS: Final[dict[str, str]] = {
    "32B": "Currency and amount",
    "39A": "Amount tolerance",
    "31D": "Expiry date and place",
    "40E": "Applicable rules",
    "41A": "Available with / by",
    "42C": "Drafts at",
    "43P": "Partial shipments",
    "43T": "Transhipment",
    "44E": "Port of loading",
    "44F": "Port of discharge",
    "44C": "Latest shipment date",
    "45A": "Description of goods",
    "46A": "Documents required",
    "47A": "Additional conditions",
    "48": "Presentation period",
    "49": "Confirmation",
    "71D": "Charges",
}

# One line per deviation of a received LC from our terms sheet (ADR 0137).
LC_TERMS_DEVIATIONS: Final[dict[str, str]] = {
    "currency": "The LC is in {found}; the terms sheet asked for {expected}.",
    "amount": "The LC is for {found}, less than the {expected} on the terms sheet.",
    "tolerance": "The LC's tolerance is {found}; the terms sheet asked for {expected}.",
    "expiry_date": "The LC expires on {found}, before the {expected} on the terms sheet.",
    "expiry_place": "The LC expires “{found}”; the terms sheet asked for “{expected}”.",
    "latest_shipment_date": (
        "The latest shipment date is {found}, before the {expected} on the terms sheet."
    ),
    "presentation_days": (
        "The LC allows {found} days to present; the terms sheet asked for {expected}."
    ),
    "partial_shipments": "The LC says partial shipments are {found}; the terms sheet: {expected}.",
    "transhipment": "The LC says transhipment is {found}; the terms sheet: {expected}.",
    "port_of_loading": "Port of loading “{found}”; the terms sheet: “{expected}”.",
    "port_of_discharge": "Port of discharge “{found}”; the terms sheet: “{expected}”.",
    "draft_terms": "Drafts at “{found}”; the terms sheet: “{expected}”.",
    "available_with_by": "Available “{found}”; the terms sheet: “{expected}”.",
    "goods_description": "The goods description differs from the terms sheet.",
    "document_not_in_sheet": "The LC asks for a document the terms sheet didn't offer.",
}


# ---------------------------------------------------------------- buying and stock (ADRs 0139-0141)

SUBJECT_LABELS.update(
    {"goods_receipt": "Goods receipt", "lot": "Lot", "vendor_bill": "Supplier bill"}
)
MATCHED_ON_LABELS.update(
    {
        "delivery_reference": "Delivery reference",
        "batch_number": "Batch number",
        "supplier_bill_number": "Supplier bill number",
    }
)
TIMER_KIND_LABELS.update({"lot.expiry": "a lot expiry alert"})

BUYING: Final[dict[str, str]] = {
    # Import purchase orders (ADR 0139 §1)
    "origin_required": (
        "An import needs the country the goods come from: set it, or the supplier's country."
    ),
    "destination_required": (
        "An import needs the country the goods go to: set it, or the workspace's country."
    ),
    "not_an_import": "An import comes from another country: origin and destination are the same.",
    "incoterm_required": "Set the Incoterm before issuing an import purchase order.",
    "only_imports": "Requirements are listed for import purchase orders.",
    "duty_currency": "Expected duty needs an amount and its currency together.",
    "po_has_receipts": (
        "Goods were received against this purchase order; reverse the receipts first."
    ),
    "po_has_bills": "This purchase order has supplier bills; cancel them first.",
    # Goods receipts (ADR 0139 §2-3)
    "receipt_not_found": "Goods receipt not found.",
    "po_not_found": "Choose a purchase order from this workspace.",
    "po_not_receivable": "Goods are received against an issued, open purchase order.",
    "po_line_not_found": "Line {n}: choose a line of this purchase order.",
    "quantities_dont_add_up": "Line {n}: received must equal accepted plus rejected.",
    "rejection_reason": "Line {n}: say why goods were rejected.",
    "unit_not_convertible": "{from_unit} doesn't convert to {to_unit} for this product.",
    "quantity_not_exact": (
        "{quantity} {from_unit} isn't a whole number of 0.0001 {to_unit}; enter it in {to_unit}."
    ),
    "over_receipt": (
        "Line {n}: {received} {unit} would be accepted against {ordered} ordered "
        "(allowance {pct}%)."
    ),
    "future_date": "The date can't be in the future.",
    "location_required": "Choose the warehouse location the goods went to.",
    "container_not_found": "Choose a container of a live shipment in this workspace.",
    "expired_on_receipt": (
        "Line {n}: these goods expired on {date}; record them as rejected, not accepted."
    ),
    "already_reversed": "This goods receipt was reversed already.",
    "receipt_reversed": "This goods receipt was reversed; it can't change.",
    "lots_in_use": "Lots from this receipt are allocated or have moved: {refs}.",
    "receipt_billed": (
        "An approved supplier bill covers these goods ({refs}); cancel or reopen it first."
    ),
    "receipt_posted": "Goods receipt {ref} posted against {po}",
    "receipt_updated": "Goods receipt {ref} updated",
    "receipt_reversed_summary": "Goods receipt {ref} reversed: {reason}",
    # Lots and stock (ADR 0140)
    "lot_not_found": "Lot not found.",
    "product_not_found": "Choose a product from this workspace.",
    "supplier_not_found": "Choose a supplier from this workspace.",
    "dates_in_order": "The manufacture date can't be after the expiry date.",
    "lot_reversed": "This lot's receipt was reversed; it can't change.",
    "lot_on_hold": "Lot {ref} is on hold: {reason}",
    "lot_expired": "Lot {ref} expired on {date}.",
    "hold_reason": "Say why the lot is on hold.",
    "insufficient_stock": "Lot {ref} has {available} {unit} free.",
    "allocation_not_found": "Allocation not found on this lot.",
    "allocation_not_active": "This allocation was released or used up already.",
    "allocation_too_large": "The allocation has {remaining} {unit} left to issue.",
    "target_required": "Allocate to one sales-order line or one shipment line.",
    "order_line_not_found": "Choose a line of a sales order in this workspace.",
    "shipment_line_not_found": "Choose a line of a live shipment in this workspace.",
    "order_not_open": "Stock is allocated to open orders (not shipped, closed or cancelled).",
    "shipment_not_open": "Stock is allocated to live shipments (not closed or cancelled).",
    "product_mismatch": "This lot is {lot_product}; the line is for another product.",
    "over_allocation": ("The line needs {needed} {unit}; {allocated} {unit} is allocated already."),
    "target_unit": "The line's unit {unit} doesn't convert to the lot's unit {lot_unit}.",
    "movement_quantity": "Issues and write-offs are positive; an adjustment can't be zero.",
    "negative_stock": "Lot {ref} has {available} {unit} free; it can't go below zero.",
    "allocation_for_issue": "Only an issue is recorded against an allocation.",
    "lot_created": "Lot {ref} recorded: {quantity} {unit}",
    "lot_updated": "Lot {ref} updated",
    "allocated": "Lot {ref}: {quantity} {unit} allocated to {target}",
    "released": "Lot {ref}: allocation to {target} released",
    "moved": "Lot {ref}: {kind} {quantity} {unit}",
    "expiring_task": "Lot {ref} ({product}) expires on {date}",
    "expired_task": "Lot {ref} ({product}) expired on {date}",
    "expiry_detail": "Use, sell or write off what is left ({quantity} {unit} on hand).",
    "fefo_quantity": "Give the quantity to cover.",
    # Supplier bills (ADR 0141)
    "bill_not_found": "Supplier bill not found.",
    "po_not_billable": "Bills are recorded against an issued, non-cancelled purchase order.",
    "supplier_mismatch": "The bill's supplier must be the purchase order's.",
    "currency_mismatch": "This purchase order is in {currency}; bill it in {currency}.",
    "duplicate_bill": "Bill {number} from this supplier is recorded already ({ref}).",
    "bill_line_not_found": "Line {n}: choose a line of this purchase order.",
    "too_precise": "Line {n}: {currency} amounts have {digits} decimals at most.",
    "amount_too_precise": "{field}: {currency} amounts have {digits} decimals at most.",
    "bill_not_draft": "Only a draft bill can be changed; reopen it first.",
    "bill_mismatch": "This bill doesn't match its purchase order: give a reason to approve it.",
    "bill_settled": "Payments are recorded against this bill; it can't change.",
    "bill_cancelled": "This bill was cancelled.",
    "bill_transition": "A {status} bill can't move to {to}.",
    "reason_required": "Give a reason.",
    "bill_created": "Supplier bill {ref} ({number}) recorded: {status}",
    "bill_updated": "Supplier bill {ref} updated: {status}",
    "bill_matched": "Supplier bill {ref} matched: {status}",
    "bill_moved": "Supplier bill {ref}: {from_} → {to}",
    "settings_changed": "Purchasing settings changed",
}

RECEIPT_STATUS_LABELS: Final[dict[str, str]] = {
    "not_received": "Not received",
    "partially_received": "Partly received",
    "received": "Received",
}
LOT_STATUS_LABELS: Final[dict[str, str]] = {
    "available": "Available",
    "on_hold": "On hold",
    "reversed": "Reversed",
}
EXPIRY_STATE_LABELS: Final[dict[str, str]] = {
    "no_expiry": "No expiry",
    "ok": "In date",
    "expiring": "Expiring soon",
    "expired": "Expired",
}
MOVEMENT_LABELS: Final[dict[str, str]] = {
    "receipt": "Received",
    "receipt_reversal": "Receipt reversed",
    "opening": "Opening stock",
    "issue": "Issued",
    "adjustment": "Adjusted",
    "write_off": "Written off",
}
MATCH_STATUS_LABELS: Final[dict[str, str]] = {
    "matched": "Matched",
    "within_tolerance": "Within tolerance",
    "mismatch": "Mismatch",
}
MATCH_ISSUE_LABELS: Final[dict[str, str]] = {
    "price_over": "Billed above the order price",
    "price_under": "Billed below the order price",
    "qty_over_ordered": "Billed more than ordered",
    "qty_over_received": "Billed more than was accepted",
    "not_received": "Nothing accepted yet",
    "unit_not_convertible": "Unit doesn't convert to the order's",
    "no_price_on_order": "The order line has no price",
    "charges_over": "Charges above the order's",
    "stated_total_differs": "The supplier's total differs from the lines",
}
VENDOR_BILL_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "approved": "Approved",
    "partially_paid": "Partly paid",
    "paid": "Paid",
    "cancelled": "Cancelled",
}
FEFO_SKIP_LABELS: Final[dict[str, str]] = {
    "on_hold": "On hold",
    "expired": "Expired",
    "expires_too_soon": "Expires before the date needed",
    "nothing_free": "Nothing free",
}


# ---------------------------------------------------------------- product quality (P1, ADRs 0133-0135)

SUBJECT_LABELS.update(
    {
        "product_certificate": "Product certificate",
        "inspection": "Quality check",
        "product_spec": "Specification",
    }
)
MATCHED_ON_LABELS.update(
    {"certificate_number": "Certificate number", "batch_number": "Batch number"}
)
DOCUMENT_TYPES.update(
    {
        "KOSHER_CERT": "Kosher certificate",
        "ISO_CERT": "ISO management system certificate",
        "ORGANIC_CERT": "Organic certificate",
        "FDA_REG": "FDA registration",
        "CE_DOC": "CE declaration of conformity",
        "MSDS": "Safety data sheet",
    }
)
TIMER_KIND_LABELS.update({"product_certificate.expiry": "a product certificate renewal reminder"})
EVENT_LINES.update(
    {
        "product.spec_added": "Specification added",
        "product.spec_updated": "Specification updated",
        "product.spec_activated": "Specification put in force",
        "product.spec_archived": "Specification archived",
        "product.certificate_added": "Certificate added",
        "product.certificate_updated": "Certificate updated",
        "product.certificate_archived": "Certificate archived",
        "product_certificate.expiring": "A product certificate is about to expire",
        "product_certificate.expired": "A product certificate has expired",
        "product.supplier_added": "Supplier added to a product",
        "product.supplier_updated": "Product supplier updated",
        "product.supplier_archived": "Supplier removed from a product",
        "inspection.created": "Quality check recorded",
        "inspection.updated": "Quality check updated",
        "inspection.completed": "Quality check completed",
        "inspection.cancelled": "Quality check cancelled",
        "inspection.results_read": "Supplier certificate of analysis read by AI",
    }
)

CERTIFICATE_TYPE_LABELS: Final[dict[str, str]] = {
    "halal": "Halal",
    "kosher": "Kosher",
    "gmp": "GMP",
    "iso": "ISO",
    "organic": "Organic",
    "reach_registration": "REACH registration",
    "fda_registration": "FDA registration",
    "kc": "KC certification",
    "ce": "CE declaration",
    "sds": "Safety data sheet",
    "other": "Other certificate",
}
PRODUCT_CERTIFICATE_STATUS_LABELS: Final[dict[str, str]] = {
    "active": "Valid",
    "expiring": "Expiring soon",
    "expired": "Expired",
    "not_yet_valid": "Not yet valid",
}
SUPPLIER_APPROVAL_LABELS: Final[dict[str, str]] = {
    "pending": "Awaiting approval",
    "approved": "Approved",
    "conditional": "Approved with conditions",
    "suspended": "Suspended",
    "rejected": "Rejected",
}
SPEC_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "active": "In force",
    "superseded": "Superseded",
}
INSPECTION_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "In progress",
    "completed": "Completed",
    "cancelled": "Cancelled",
}
INSPECTION_OUTCOME_LABELS: Final[dict[str, str]] = {
    "pass": "Passed",
    "fail": "Failed",
    "incomplete": "Incomplete",
}
RESULT_OUTCOME_LABELS: Final[dict[str, str]] = {
    "pass": "Within specification",
    "fail": "Out of specification",
    "reported": "Reported",
    "not_evaluated": "Needs a decision",
}
# Why a result failed or couldn't be judged (ADR 0133 §3).
RESULT_REASONS: Final[dict[str, str]] = {
    "below_min": "Below the minimum.",
    "above_max": "Above the maximum.",
    "not_accepted": "Not one of the accepted answers.",
    "unreadable": "Not a number we can read (write it like 0.05 or < 0.05).",
    "unit_conflict": "The value's unit and the unit given don't match.",
    "unit_not_convertible": "This unit doesn't convert to the specification's unit.",
    "straddles_limit": "The reported range lies on both sides of a limit.",
}

QUALITY: Final[dict[str, str]] = {
    # specifications
    "spec_not_found": "Specification not found.",
    "spec_frozen": (
        "This specification version is in force or was superseded, so inspections rely on it. "
        "Create a new version to change it."
    ),
    "spec_no_parameters": "Add at least one parameter before putting the specification in force.",
    "spec_effective_from_required": "Give the date the specification applies from.",
    "spec_effective_order": "The specification can't end before it starts.",
    "spec_effective_before_current": (
        "The new version must apply after {date}, when the version in force started."
    ),
    "spec_based_on_other_product": "Copy a specification of the same product.",
    "spec_draft_only": "Only a draft can be put in force.",
    "spec_in_use": "Inspections were judged against this specification.",
    "spec_none_on_date": "No specification of this product applies on {date}.",
    "spec_not_in_force": "Inspections are judged against a version in force (or superseded).",
    "spec_status_change": "A specification only moves from draft to in force.",
    "spec_added": "Specification {grade} v{revision} added to {sku}",
    "spec_updated": "Specification {grade} v{revision} of {sku} updated",
    "spec_activated": "Specification {grade} v{revision} of {sku} in force from {date}",
    "spec_archived": "Specification {grade} v{revision} of {sku} archived",
    "parameter_duplicate": "Each parameter once: {name} is listed twice.",
    "parameter_limits_text": "A text parameter has accepted answers, not limits.",
    "parameter_answers_numeric": "A numeric parameter has limits, not accepted answers.",
    "parameter_limits_order": "{name}: the minimum is above the maximum.",
    # certificates
    "certificate_not_found": "Certificate not found.",
    "certificate_validity_order": "A certificate can't expire before it becomes valid.",
    "certificate_document_not_found": "That document isn't in this workspace.",
    "certificate_issuer_not_found": "Choose the issuer from your parties.",
    "certificate_market_invalid": "Markets are country codes (AE) or regions (EU, GCC, ASEAN, USMCA).",
    "certificate_added": "{name} added to {sku}",
    "certificate_updated": "{name} of {sku} updated",
    "certificate_archived": "{name} of {sku} archived",
    "certificate_expiring_task": "Renew {name} for {sku} (expires {date})",
    "certificate_expired_task": "{name} for {sku} expired on {date}: renew it",
    "certificate_expiring_detail": (
        "Shipments whose destination asks for this certificate can't count it once it expires."
    ),
    # suppliers
    "supplier_not_found": "Supplier not found on this product.",
    "supplier_party_not_found": "Choose the supplier from your parties.",
    "supplier_role": "That party isn't marked as a supplier; add the role to it first.",
    "supplier_exists": "This supplier is already listed for the product.",
    "supplier_not_approved": "Only an approved supplier can be the preferred one.",
    "supplier_price_currency": "Give the last price with its currency and unit.",
    "supplier_moq_unit": "Give the minimum order quantity with its unit.",
    "supplier_unit_not_convertible": "{unit} doesn't convert to the product's unit ({base}).",
    "supplier_added": "{supplier} added as a supplier of {sku}",
    "supplier_updated": "Supplier {supplier} of {sku} updated",
    "supplier_archived": "Supplier {supplier} removed from {sku}",
    # inspections
    "inspection_not_found": "Quality check not found.",
    "inspection_closed": "This quality check is {status}; it can't change.",
    "inspection_product_mismatch": "The {what} is for another product.",
    "inspection_line_not_found": "That {what} line doesn't belong to the {what}.",
    "inspection_po_not_found": "Purchase order not found.",
    "inspection_shipment_not_found": "Shipment not found.",
    "inspection_agency_not_found": "Choose the laboratory or inspection agency from your parties.",
    "inspection_document_not_found": "That document isn't in this workspace.",
    "inspection_parameter_unknown": "That parameter isn't in the specification version used.",
    "inspection_parameter_twice": "Give each parameter's result once.",
    "inspection_unreviewed": (
        "{count} result(s) read by AI still need a person to check them before completing."
    ),
    "inspection_no_results": "Enter the results before completing the quality check.",
    "inspection_reason_required": "Give a reason.",
    "inspection_concession": (
        "Accepting goods that failed the specification needs a reason (a concession)."
    ),
    "inspection_status_change": "A quality check moves from in progress to completed or cancelled.",
    "inspection_spec_change": "The specification can only change while no results are entered.",
    "inspection_quantity_unit": "Give the quantity with its unit.",
    "inspection_shelf_life": "The batch can't expire before it was made.",
    "spec_choose": "Several grades of this product apply on that date: choose the specification.",
    "inspection_lot_unlinked": "Quality check {ref} removed from this lot",
    "inspection_lot_changed": "Quality check {ref}: {status}, {outcome}",
    "inspection_created": "Quality check {ref} recorded for {sku}",
    "inspection_updated": "Quality check {ref} updated",
    "inspection_completed": "Quality check {ref} completed: {outcome}",
    "inspection_cancelled": "Quality check {ref} cancelled: {reason}",
    "coa_not_completed": "Complete the quality check before drafting its certificate of analysis.",
    "coa_failed": (
        "The batch failed its specification. Accept it under a concession before issuing a "
        "certificate of analysis."
    ),
    "coa_wrong_subject": "A certificate of analysis is drafted from a quality check.",
    "supplier_coa_required": "Attach the supplier's certificate of analysis first.",
    "supplier_coa_type": "Attach a certificate of analysis (or an inspection certificate).",
    "supplier_coa_unreadable": (
        "AI couldn't read this certificate of analysis. Enter the results by hand."
    ),
    "supplier_coa_no_text": (
        "This document's pages aren't ready to read yet. Try again shortly, or enter the results "
        "by hand."
    ),
    "supplier_coa_read": "{count} result(s) read by AI from {name}",
}


# Tally sync (ADR 0115-0118). Never "agent": the Windows program is "the Tally bridge".
TALLY: Final[dict[str, str]] = {
    "key_not_found": "Bridge key not found.",
    "key_revoked": "This key is already revoked.",
    "key_expired": "This key has expired; create a new one instead.",
    "key_unauthorized": (
        "This Tally bridge key isn't valid. Create a new key in Integrations → Tally and put it "
        "in the bridge's settings."
    ),
    "key_created": "Tally bridge key {hint} created",
    "key_rotated": "Tally bridge key {hint} replaced; the old key works until {until}",
    "key_revoked_summary": "Tally bridge key {hint} revoked",
    "bridge_registered": "Tally bridge on {machine} connected",
    "mappings_updated": "Tally settings updated",
    "company_required": "Name the Tally company to post into before turning sync on.",
    "template_tokens": "A ledger name can use only these fields: {tokens}.",
    "template_needs_name": "A ledger name must include the customer's legal or display name.",
    "template_braces": "Write fields in a ledger name as {example}.",
    "party_not_found": "Choose customers from this workspace.",
    "bank_account_not_found": "Choose bank accounts of your own company.",
    "item_not_found": "Sync entry not found.",
    "not_retryable": "Only entries that failed or need attention can be retried.",
    "not_in_doubt": "Only an entry whose outcome is unknown can be marked as already in Tally.",
    "retried": "Tally sync of {what} queued again",
    "confirmed_in_tally": "{what} marked as already in Tally",
    "masters_refresh": "Reading ledger and voucher type names from Tally",
    # --- #29 sync now
    "not_mapped": (
        "Save the Tally mapping and turn sync on before syncing. Integrations → Tally → Mapping."
    ),
    "sync_requested": "Tally sync requested: {count} records not yet in Tally",
    # --- end #29
    "bridge_not_registered": "The bridge must register before it asks for work.",
    "job_not_found": "Job not found.",
    "job_already_reported": "This job's result was already recorded, and differently.",
    "item_not_in_job": "Item {id} isn't part of this job.",
    "outcome_mismatch": "Item {id}: “{outcome}” doesn't fit what was asked of it.",
    "masters_missing": "Item {id}: an export result needs the names Tally sent.",
    "job_reported": "Tally bridge reported {done} done and {failed} not done",
}

# What a sync entry is waiting for or why it stopped, in words a finance person acts on.
TALLY_SYNC_ERRORS: Final[dict[str, str]] = {
    "mapping_missing": "Choose the {field} in Tally settings, then this is sent by itself.",
    "rate_missing": (
        "Add the {currency} to {base} exchange rate for {date} (or up to {days} days before) "
        "to book {ref} in Tally."
    ),
    "dependency_failed": "Waiting for {what}, which did not reach Tally. Fix and retry that first.",
    "invoice_not_synced": (
        "{ref} is dated before Tally sync starts ({date}), so it isn't in Tally from EximFlow. "
        "Post this by hand in Tally."
    ),
    "source_missing": "The record behind this entry no longer exists.",
    "tally_rejected": "Tally refused this: {detail}",
    "ledger_missing": (
        "Tally has no ledger named “{name}”. Create it in Tally or choose another one in Tally "
        "settings, then retry."
    ),
    "voucher_type_missing": (
        "Tally has no voucher type named “{name}”. Create it in Tally or choose another one in "
        "Tally settings, then retry."
    ),
    "totals_mismatch": "Tally says the debit and credit totals differ ({detail}).",
    "duplicate_ledger": (
        "A ledger with this name already exists in Tally. Link the customer to it under party "
        "ledgers in Tally settings, then retry."
    ),
    "company_not_open": (
        "The company isn't open in Tally. Open it on the Tally computer, then retry."
    ),
    "tally_unreachable": (
        "The bridge couldn't reach Tally after {attempts} tries. Check that Tally is running "
        "with its XML server switched on, then retry."
    ),
    "in_doubt": (
        "The bridge sent {what} to Tally but never got an answer. Look for it in Tally's Day "
        "Book: if it's there, mark it as already in Tally; if not, retry."
    ),
    "lease_expired": (
        "The bridge took this {attempts} times without reporting back. Check the bridge's log, "
        "then retry."
    ),
    "cancelled_before_sent": "Cancelled in EximFlow before it reached Tally.",
    "superseded": "Replaced by a newer change to the same record.",
    "nothing_to_cancel": "The original never reached Tally, so there was nothing to cancel.",
    "matched_existing_ledger": "Linked to the existing Tally ledger “{name}”.",
    "ledger_unchanged": "Nothing Tally shows for this customer changed, so nothing was sent.",
    "unsupported_by_bridge": "The bridge on the Tally computer is too old for this; update it.",
}

TALLY_SYNC_KIND_LABELS: Final[dict[str, str]] = {
    "ledger": "Customer ledger",
    "sales_voucher": "Sales voucher",
    "receipt_voucher": "Receipt voucher",
    "credit_note_voucher": "Credit note voucher",
    "debit_note_voucher": "Debit note voucher",
    "cancel_voucher": "Voucher cancellation",
    "export_masters": "Names from Tally",
}

TALLY_SYNC_STATUS_LABELS: Final[dict[str, str]] = {
    "pending": "Waiting",
    "leased": "With the bridge",
    "succeeded": "In Tally",
    "failed": "Failed",
    "needs_attention": "Needs attention",
    "cancelled": "Not sent",
    "superseded": "Replaced",
}

# Mapping fields named in "Choose the … in Tally settings".
TALLY_MAPPING_LABELS: Final[dict[str, str]] = {
    "company_name": "Tally company",
    "sales_ledger": "sales ledger",
    "credit_note_ledger": "credit note ledger",
    "debit_note_ledger": "debit note ledger",
    "bank_ledger": "bank ledger",
    "bank_charges_ledger": "bank charges ledger",
    "forex_gain_loss_ledger": "forex gain/loss ledger",
    "round_off_ledger": "round-off ledger",
    "tax_ledger": "{tax} ledger",
}

# Voucher narrations: what a person reading Tally's Day Book sees.
TALLY_NARRATIONS: Final[dict[str, str]] = {
    "sales": "EximFlow invoice {ref}",
    "credit_note": "EximFlow credit note {ref} against {invoice}: {reason}",
    "debit_note": "EximFlow debit note {ref} against {invoice}: {reason}",
    "receipt": "EximFlow receipt against {invoice}",
    "bank_reference": "bank ref {reference}",
    "foreign": "{amount} at {rate} {base} ({source} rate of {rate_date})",
    "cancel": "Cancelled in EximFlow: {reason}",
    "cancel_default": "Cancelled in EximFlow",
}
TIMER_KIND_LABELS.update({"tally.reconcile": "a Tally sync update"})

# ---------------------------------------------------------------- masters-ext (ADRs 0130-0132)

ENTITIES: Final[dict[str, str]] = {
    "not_found": "We couldn't find that entity.",
    "forbidden": "You don't have access to that entity.",
    "header_invalid": "X-Entity-Id must be an entity id.",
    "restricted": "Only members who work across every entity can do that.",
    "archived": "That entity is archived. Choose a live entity.",
    "code_taken": "Another entity already uses the code {code}.",
    "default_archive": "The default entity can't be archived. Make another entity the default first.",
    "default_unset": "Make another entity the default instead; a workspace always has one.",
    "party_taken": "That party already stands for the entity {code}.",
    "party_not_found": "We couldn't find that party.",
    "owner_unrestricted": "Owners always work across every entity.",
    "member_not_found": "We couldn't find that member.",
    "numbering_template_taken": "Another series already uses this template for {key}. "
    "Give this entity's numbers their own prefix so references stay unique.",
    "intercompany_not": "This order's customer isn't one of your entities.",
    "intercompany_same": "The customer is the same entity that sells. Choose another customer.",
    "intercompany_status": "Raise the inter-company purchase order once the order is agreed "
    "(PI issued, confirmed or partly shipped).",
    "intercompany_exists": "This order already has an inter-company purchase order ({ref}).",
    "intercompany_no_party": "Link the selling entity {code} to a party first, so the purchase "
    "order can name it as the supplier.",
    "intercompany_unpriced": "Price every line before raising the inter-company purchase order.",
    "created": "Entity {code} added",
    "updated": "Entity {code} updated",
    "archived_summary": "Entity {code} archived",
    "default_set": "Entity {code} is now the default",
    "members_set": "Entities for {name}: {entities}",
    "members_all": "every entity",
    "intercompany_summary": "Inter-company purchase order {po} raised for sales order {so}",
}

LOCATIONS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that location.",
    "code_taken": "Another location already uses the code {code}.",
    "timezone_invalid": "{zone} isn't a time zone we know. Use a name like Asia/Kolkata.",
    "invalid": "That location can't be used here: it must be live and belong to the record's "
    "entity.",
    "created": "Location {code} added",
    "updated": "Location {code} updated",
    "archived": "Location {code} archived",
}

LOCATION_KIND_LABELS: Final[dict[str, str]] = {
    "head_office": "Head office",
    "branch": "Branch",
    "plant": "Plant",
    "warehouse": "Warehouse",
    "other": "Other",
}

PARTY_MERGE: Final[dict[str, str]] = {
    "same": "Choose two different parties to merge.",
    "merged": "This party was merged into another one. Open that one instead.",
    "archived": "Restore the party before merging it.",
    "entities": "Both parties stand for your own entities; they can't be merged.",
    "bank_reverify": "{count} verified bank account(s) would move to {target}. Merge with "
    "re-verification: a second person then checks them again before any payment.",
    "field_unknown": "These fields can't be chosen in a merge: {fields}.",
    "restore_merged": "A merged party can't be restored.",
    "summary_source": "Merged into {target}",
    "summary_target": "Merged {source} into this party",
    "field_note_union": "Combined from both",
    "field_note_target": "Kept",
    "field_note_source": "Taken from the duplicate",
    "conflict_primary_contact": "{name} stops being a primary contact (the survivor has one)",
    "conflict_default_address": "A {kind} address stops being the default (the survivor has one)",
    "conflict_document_rule": "The duplicate's rule for {type} is archived (the survivor has one)",
    "conflict_price_list": "The duplicate's link to price list {ref} is dropped (already linked)",
    "conflict_bank_duplicate": "Bank account {label} is archived (the survivor has the same one)",
    "conflict_bank_reverify": "Bank account {label} must be verified again",
    "conflict_file_link": "{count} file(s) on both parties stay once on the survivor",
    "conflict_credit_limit": "The duplicate's {source} credit limit is archived (the survivor "
    "has one for the same period)",
}

KYC: Final[dict[str, str]] = {
    "not_found": "We couldn't find that KYC file.",
    "expiry_required": "A {kind} needs an expiry date.",
    "dates": "The expiry date can't be before the issue date.",
    "document_not_found": "We couldn't find that file. Upload it to the party first.",
    "added": "KYC file added: {kind}",
    "updated": "KYC file updated: {kind}",
    "archived": "KYC file archived: {kind}",
    "expiring_task": "{party}: {kind} expires on {date}",
    "expired_task": "{party}: {kind} expired on {date}",
    "expiring_detail": "Ask the party for the renewed document and add it to their KYC files.",
}

KYC_KIND_LABELS: Final[dict[str, str]] = {
    "trade_licence": "Trade licence",
    "company_registration": "Company registration",
    "tax_registration": "Tax registration",
    "import_export_licence": "Import/export licence",
    "bank_letter": "Bank letter",
    "beneficial_ownership": "Beneficial ownership declaration",
    "identity_document": "Identity document",
    "address_proof": "Proof of address",
    "sanctions_declaration": "Sanctions declaration",
    "credit_report": "Credit report",
    "other": "Other KYC file",
}

KYC_STATUS_LABELS: Final[dict[str, str]] = {
    "none": "No KYC files",
    "valid": "Valid",
    "expiring": "Expiring soon",
    "expired": "Expired",
}

CREDIT: Final[dict[str, str]] = {
    "not_found": "We couldn't find that credit limit.",
    "overlap": "This party already has a {source} limit for part of that period. End it first "
    "or choose other dates.",
    "dates": "The limit can't end before it starts.",
    "insurer_required": "Name the credit insurer for an insurer's limit.",
    "added": "Credit limit added: {source} {currency} {amount}",
    "updated": "Credit limit updated: {source}",
    "archived": "Credit limit archived: {source}",
    "hold_summary": "Sales order {ref} is over the customer's credit limit and waits for a credit "
    "approval",
    "hold_fx_summary": "Sales order {ref} waits for a credit approval: an amount couldn't be "
    "converted to {currency}",
    "not_requested": "This order isn't waiting for a credit approval.",
    "cannot_decide": "You don't have permission to decide credit approvals.",
    "self": "Someone other than the person who prepared the order or asked to confirm it must "
    "decide the credit approval.",
    "no_limit": "You don't have an approval limit. Ask an owner to set one.",
    "over_limit": "This order ({amount}) is above your approval limit ({limit}).",
    "needs_rate": "Record a {base}/{quote} exchange rate first: the order is compared with your "
    "approval limit in {quote}.",
    "status": "Only orders waiting to be confirmed can be approved (this one is {status}).",
    "approved_summary": "Credit approved for sales order {ref}",
    "rejected_summary": "Credit refused for sales order {ref}",
}

CREDIT_SOURCE_LABELS: Final[dict[str, str]] = {
    "internal": "Internal",
    "credit_insurer": "Credit insurer",
}

EXPOSURE_STATUS_LABELS: Final[dict[str, str]] = {
    "no_limit": "No credit limit",
    "within_limit": "Within limit",
    "over_limit": "Over limit",
    "unknown": "Can't tell: an amount couldn't be converted",
}

CREDIT_HOLD_LABELS: Final[dict[str, str]] = {
    "pending": "Waiting for credit approval",
    "approved": "Credit approved",
    "rejected": "Credit refused",
}

NOTIFICATION_TEXT.update(
    {"expiry_reminder": {"title": "{record}: {what} {when}", "body": "{detail}"}}
)
SUBJECT_LABELS.update(
    {
        "legal_entity": "Entity",
        "location": "Location",
        "party_kyc_document": "KYC file",
        "party_credit_limit": "Credit limit",
    }
)
TIMER_KIND_LABELS.update({"party_kyc.expiry": "a KYC file reaching its expiry date"})
EXPIRY_WHEN: Final[dict[str, str]] = {
    "expiring": "expires in {days} days ({date})",
    "expired": "expired on {date}",
}
MERGE_MOVE_LABELS: Final[dict[str, str]] = {
    "contacts": "Contacts",
    "party_addresses": "Addresses",
    "party_bank_accounts": "Bank accounts",
    "party_kyc_documents": "KYC files",
    "party_credit_limits": "Credit limits",
    "party_document_requirements": "Document rules",
    "price_list_buyers": "Price lists",
    "requirements": "Enquiries",
    "quotations": "Quotations",
    "quotation_lines": "Quotation lines (supplier)",
    "sales_orders": "Sales orders",
    "sales_order_lines": "Sales order lines (supplier)",
    "purchase_orders": "Purchase orders",
    "shipments": "Shipments",
    "bookings": "Bookings",
    "transport_documents": "Transport documents",
    "invoices": "Invoices",
    "payments_received": "Payments",
    "inward_remittances": "Inward remittances",
    "incentive_claims": "Incentive claims",
    "documents": "Documents",
    "message_threads": "Conversations",
    "outbound_messages": "Messages",
    "approvals": "Approvals",
    "follow_ups": "Follow-ups",
    "customs_jobs": "Customs jobs",
    "bank_submissions": "Bank submissions",
    "freight_quotes": "Freight quotes",
    "comments": "Notes",
    "file_links": "Files",
    "interactions": "Calls and meetings",
    "tasks": "Tasks",
    "notifications": "Notifications",
    "feedback": "Feedback",
    "memory_items": "Learned facts",
    "commitments": "Promises from messages",
    "legal_entities": "Legal entity",
    "sales_order_credit_holds": "Credit holds",
}
MATCHED_ON_LABELS.update({"former_name": "Former name (merged)"})

# Custom roles, workspace API keys and outbound webhooks (P1, ADR 0145-0147).
FIELD_CLASS_LABELS: Final[dict[str, str]] = {
    "cost": "Costs (what we pay suppliers)",
    "margin": "Margins",
    "supplier": "Supplier names",
    "bank": "Full bank details",
}

SENSITIVE_RESOURCE_LABELS: Final[dict[str, str]] = {
    "quotation": "Quotations",
    "sales_order": "Sales orders",
    "purchase_order": "Purchase orders",
    "cost_sheet": "Cost sheets",
    "freight": "Freight quotes and landed cost",
    "customs_job": "Customs broker jobs",
    "document": "Documents",
    "approval": "Approvals",
    "bank_account": "Bank accounts",
    "vendor_bill": "Supplier bills",
    "outgoing_payment": "Payments to suppliers",
    "stock": "Lots and goods receipts",
    "sample": "Sample requests",
    "product_supplier": "Approved suppliers of products",
}

PLATFORM_ACCESS: Final[dict[str, str]] = {
    # custom roles
    "role_not_found": "Role not found.",
    "role_name_taken": "A role called {name} already exists.",
    "role_limit": "A workspace can have at most {limit} custom roles.",
    "role_permission_owner_only": "{permission} belongs to owners and can't be part of a role.",
    "role_rule_invalid": "{field_class} can't be hidden on {resource}.",
    "role_wider_than_you": "You can't create or give a role that can do or see more than you.",
    "role_in_use": "{members} member(s) and {hooks} webhook subscription(s) use this role. "
    "Move them to another role first.",
    "role_archived": "This role is archived.",
    "role_created": "Created role {name}",
    "role_updated": "Updated role {name}",
    "role_archived_log": "Archived role {name}",
    "owner_fixed_role": "Owners always have full access; they can't be given a custom role.",
    "self_lockout": "That would take away your own access to manage members. Ask another owner "
    "or admin.",
    "member_role_assigned": "{name} now has the role {role}",
    "member_role_cleared": "{name} is back on the {role} role",
    "cost_write_hidden": "Your role can't see supplier costs or names, so it can't enter them.",
    "hidden_costs_would_be_lost": "This record holds costs or suppliers your role can't see; "
    "replacing its lines would erase them. Ask someone who can see costs to change the lines.",
    "below_margin_floor_hidden": "The margin is below the workspace's floor. Ask someone who "
    "can see margins to review the price, or ask an owner for approval.",
    "history_hidden": "Hidden for your role",
    # API keys
    "key_unauthorized": "This API key isn't valid, has expired or was revoked.",
    "key_route_not_public": "API keys can't use this endpoint; it isn't part of the public API.",
    "key_scope_missing": "This API key doesn't have the {scope} scope.",
    "key_ip_denied": "This API key can't be used from your address.",
    "key_not_found": "API key not found.",
    "key_limit": "A workspace can have at most {limit} active API keys.",
    "key_revoked_already": "This API key is already revoked.",
    "key_member_inactive": "That member isn't active in this workspace.",
    "key_ip_invalid": "{value} isn't an IP address or network (use CIDR like 203.0.113.0/24).",
    "key_expiry_past": "The expiry must be in the future.",
    "key_created": "Created API key {name} ({hint})",
    "key_updated": "Updated API key {name}",
    "key_rotated": "Rotated API key {name}; the old key works until {until}",
    "key_revoked": "Revoked API key {name}",
    "key_rate_limited": "This API key made too many requests. Try again in {seconds} seconds.",
    "member_keys_revoked": "Revoked {count} API key(s) of {name}",
    # webhooks
    "hook_not_found": "Webhook subscription not found.",
    "hook_delivery_not_found": "Webhook delivery not found.",
    "hook_limit": "A workspace can have at most {limit} webhook subscriptions.",
    "hook_url_scheme": "Use an https:// address.",
    "hook_url_credentials": "Don't put a user name or password in the address.",
    "hook_url_private": "The address must be on the public internet.",
    "hook_url_invalid": "That isn't a valid web address.",
    "hook_event_unknown": "{event} isn't an event we send. See GET /webhook-events.",
    "hook_event_not_readable": "The subscription's role can't read {event} events.",
    "hook_role_owner": "A subscription can't act as an owner; pick another role.",
    "hook_disabled": "This subscription is disabled; enable it first.",
    "hook_archived": "This subscription is archived.",
    "hook_created": "Added webhook subscription to {url}",
    "hook_updated": "Updated webhook subscription to {url}",
    "hook_archived_log": "Archived webhook subscription to {url}",
    "hook_secret_rotated": "Rotated the signing secret of {url}",
    "hook_enabled": "Enabled webhook subscription to {url}",
    "hook_disabled_log": "Disabled webhook subscription to {url}",
    "hook_auto_disabled": "Webhook subscription to {url} turned off after {failures} failed "
    "deliveries",
    "hook_redelivered": "Queued a redelivery of {event}",
    "hook_test_queued": "Queued a test event for {url}",
}

WEBHOOK_EVENT_LABELS: Final[dict[str, str]] = {
    "shipment.created": "A shipment was created",
    "shipment.track_changed": "A shipment's status or one of its tracks changed",
    "document.finalized": "A document was finalised or issued",
    "invoice.finalized": "An invoice was finalised (issued)",
    "payment.received": "A payment received was recorded",
    "approval.decided": "An approval was approved or rejected",
    "goods_receipt.posted": "Goods were received against a purchase order",
    "party.created": "A party was created",
    "party.updated": "A party was changed",
    "quotation.created": "A quotation was created",
    "sales_order.created": "A sales order was created",
    "webhook.test": "A test event you sent yourself",
    # --- #111 buying-side webhook events
    "vendor_bill.created": "A supplier bill was recorded",
    "vendor_bill.matched": "A supplier bill's match status changed",
    "payment_out.created": "A payment to a supplier was created",
    "lot.allocated": "Stock from a lot was allocated",
    "lot.allocation_released": "A lot allocation was released",
    "advance.applied": "An advance was applied to invoices",
    "advance.released": "An advance was released",
    "sample.dispatched": "A sample was dispatched",
}

OUTBOX_ERRORS.update(
    {
        "webhook_disabled": "The webhook subscription is turned off.",
        "webhook_gone": "The webhook subscription was archived.",
        "webhook_failed": "The receiving endpoint didn't accept the event.",
        "webhook_blocked_target": "The address resolves to a private network.",
    }
)
OUTBOX_KIND_LABELS.update({"webhook.deliver": "Deliver a webhook event"})
WEBHOOK_SUMMARY = "Deliver {event} to {url}"
WEBHOOK_INTEGRATION_NAME = "A webhook"
WEBHOOK_DISABLED_DETAIL = (
    "Deliveries to {url} failed {failures} times in a row, so the subscription was turned off. "
    "Fix the endpoint, then enable it and redeliver what it missed."
)
EXPORT_COLUMNS.update(
    {"cost_total": "Cost total", "margin_amount": "Margin", "margin_pct": "Margin %"}
)


# copy.py wrapped every group defined before #338's block for localisation there; each of those
# modules wraps its own groups, so later modules import the wrapped objects (#799).
from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
