"""Exercise Celery autodiscovery before any other worker has been imported."""

import subprocess
import sys


def test_ingest_imports_first() -> None:
    subprocess.run(
        [sys.executable, "-c", "from app.workers.ingest import build_intake_service"],
        check=True,
        timeout=60,
    )
