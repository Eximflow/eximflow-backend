from __future__ import annotations

from importlib import import_module

from app.clients.queue.factory import get_task_queue
from app.core import clock, tenancy
from app.db.session import SessionFactory, SessionMaker
from app.services.timer_dispatch_service import TimerDispatchService
from app.workers.base import SystemTask, TenantTask
from app.workers.celery_app import celery_app
from app.workers.runner import run_async


@celery_app.task(base=TenantTask, name="eximflow.ping")
def ping() -> str:
    """Smoke test: proves a task runs with its tenant context."""
    return str(tenancy.current().tenant_id)


def session_factory() -> SessionMaker:
    """Overridden in tests."""
    return SessionFactory


@celery_app.task(base=SystemTask, name="eximflow.timers.scan")
def scan_due_timers() -> int:
    """Beat: fan out one `fire_due` task per tenant with due timers (tenant ids only)."""
    service = TimerDispatchService(session_factory())
    return run_async(service.scan(get_task_queue(), now=clock.now()))


@celery_app.task(base=TenantTask, name="eximflow.timers.fire_due")
def fire_due_timers() -> int:
    """Claim and fire this tenant's due timers. Returns how many fired."""
    service = TimerDispatchService(session_factory())
    report = run_async(service.fire_due(tenancy.current(), now=clock.now()))
    return report.fired


# Task modules beyond this file register themselves on import (Celery autodiscovery only loads
# `tasks`): documents rendering, approval/outbox dispatch (+ beat schedule), inbound ingest.
from app.workers import (  # noqa: E402
    ai_credit_tasks,  # noqa: F401  # --- #707 early access plan (isort keeps the list sorted)
    ai_usage_tasks,  # noqa: F401
    approval_tasks,  # noqa: F401
    data_rights,  # noqa: F401
    desks,  # noqa: F401
    documents,  # noqa: F401
    exports,  # noqa: F401
    extraction,  # noqa: F401
    ingest,  # noqa: F401
    intake,  # noqa: F401
    maintenance,  # noqa: F401
    memory_tasks,  # noqa: F401
    ops,  # noqa: F401
    screening_tasks,  # noqa: F401
    shadow,  # noqa: F401
    tally_sync,  # noqa: F401
    tracking_tasks,  # noqa: F401
)

# --- #329 accounting pushes (ADR 0395)
# isort: off
from app.workers import accounting_tasks  # noqa: E402, F401

# isort: on

# --- end #329

# --- #708 platform insights (registers its tasks and beat entry on import)
import_module("app.workers.ops_insights_tasks")

# --- end #708

# --- #712 operator emails (registers its task and beat entry on import)
import_module("app.workers.ops_digest_tasks")

# --- end #712


# --- #682 onboarding import (registers read_file and consolidate on import)
import_module("app.workers.onboarding")
# --- end #682


# --- #661 money at risk (registers its tasks and beat entry on import)
import_module("app.workers.money_at_risk_tasks")
# --- end #661

# --- #124 owner WhatsApp: inbound media copied to storage (registers its task on import)
import_module("app.workers.owner_channel")

# --- end #124
# --- #127 voice notes (registers its task on import)
import_module("app.workers.voice")

# --- end #127

# --- #130 owner Purser: WhatsApp answers and the daily brief (registers its tasks on import)
import_module("app.workers.daily_brief")
# --- end #130
# --- #169 regulatory watch (registers its tasks on import)
import_module("app.workers.regwatch")
# --- end #169
# --- #659 member WhatsApp: member messages into the inbox (registers its task on import)
import_module("app.workers.member_whatsapp")

# --- end #659
