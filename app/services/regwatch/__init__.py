"""Regulatory watch (#169, ADR 0269, plan AG6.2).

Operators list regulators' pages per country pack (`sources`). A timer per source
(`regwatch.check`, in the platform workspace) has a worker fetch the page through the guarded
`WebFetcher` (`fetch`): a copy that differs from the last one is stored with its hash and becomes
a "source changed" item for a person, AI on or off. With AI on (`AI_REGULATORY_WATCH_ENABLED`),
`extract` runs three batch steps from timers (`regwatch.collect`): `reg_relevance` filters the
change against the pack's datum paths (`targets`), `reg_change_extract` proposes values with
quotes, and a second reading from another model family is attached; code drops any proposal
whose quote is not verbatim in the stored page (`diff`). Proposals are `pack_change_proposals`
rows in status `proposed`; AI never edits a pack. Platform runs are never billed.
"""

from __future__ import annotations

from typing import Final

CHECK_TIMER: Final = "regwatch.check"
COLLECT_TIMER: Final = "regwatch.collect"
SOURCE_SUBJECT: Final = "reg_source"
SNAPSHOT_SUBJECT: Final = "reg_snapshot"
CHECK_TASK: Final = "eximflow.regwatch.check_source"
COLLECT_TASK: Final = "eximflow.regwatch.collect"
WORKFLOW: Final = "regulatory_watch"
RELEVANCE_TASK: Final = "reg_relevance"
EXTRACT_TASK: Final = "reg_change_extract"
