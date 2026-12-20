"""
The Celery worker and one-off scripts import a task or service module directly, never
app.main. Every model must still be registered, or the first query that touches a
relationship fails with "expression 'Customer' failed to locate a name".
"""

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent

ENTRY_POINTS = [
    "app.workers.webhook_tasks",
    "app.workers.settlement_tasks",
    "app.workers.notification_tasks",
    "app.workers.status_tasks",
    "app.services.notification_service",
]


def _tables_registered_after_importing(module: str) -> set[str]:
    # A fresh interpreter, so nothing this test process already imported can mask the problem
    code = (
        f"import {module}\n"
        "from app.core.database import Base\n"
        "from sqlalchemy.orm import configure_mappers\n"
        "configure_mappers()\n"
        "for table in Base.metadata.tables.values():\n"
        "    for fk in table.foreign_keys:\n"
        "        fk.column  # raises NoReferencedTableError if the target table's model never loaded\n"
        "print(' '.join(sorted(Base.metadata.tables)))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr.strip().splitlines()[-1]
    return set(result.stdout.split())


@pytest.mark.parametrize("module", ENTRY_POINTS)
def test_every_model_is_registered_without_importing_the_web_app(module):
    everything = _tables_registered_after_importing("app.main")
    missing = everything - _tables_registered_after_importing(module)
    assert not missing, f"importing {module} alone leaves these tables unregistered: {sorted(missing)}"
