"""
Test harness: the real app against a real, throwaway Postgres database and a dedicated
Redis DB. Concurrency bugs don't reproduce on SQLite or inside a single rolled-back
transaction, so tests make real commits and every test starts from empty tables.

Configure with TEST_DATABASE_URL and TEST_REDIS_URL. The defaults suit local development:
Postgres over the unix socket as the current OS user, and Redis DB 15.
"""

import os
from urllib.parse import urlparse

from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg2:///nothing_test?host=/var/run/postgresql")
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")

# Safety: this suite truncates every table and flushes Redis. Refuse anything that could be real data.
_db_name = make_url(TEST_DATABASE_URL).database or ""
if not _db_name.endswith("_test"):
    raise RuntimeError(f"Refusing to run tests against database {_db_name!r}: its name must end in '_test'")
if (urlparse(TEST_REDIS_URL).path.strip("/") or "0") == "0":
    raise RuntimeError("Refusing to run tests against Redis DB 0: point TEST_REDIS_URL at a spare DB, e.g. /15")

# Must run before anything imports app.core.config, because Settings() is built at import time.
# Real environment variables take precedence over backend/.env, so tests never see dev secrets.
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": TEST_DATABASE_URL,
        "REDIS_URL": TEST_REDIS_URL,
        "JWT_SECRET_KEY": "test-only-jwt-secret",
        "API_KEY_PEPPER": "test-only-pepper",
        # Unused: the email adapter is replaced below. Port 9 (discard) in case anything slips through.
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "9",
        "SMTP_USERNAME": "test",
        "SMTP_PASSWORD": "test",
        "SMTP_FROM_EMAIL": "noreply@example.com",
    }
)

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from app.core.database import engine  # noqa: E402
from app.core.redis import redis_client  # noqa: E402
from app.services import auth_service, notification_service, team_service  # noqa: E402
from app.services.email_adapter import EmailAdapter, EmailSendResult  # noqa: E402
from tests import support  # noqa: E402


def _create_database_if_missing():
    url = make_url(TEST_DATABASE_URL)
    admin_engine = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    """Rebuild the schema from the Alembic migrations once per run, so migrations are tested too."""
    _create_database_if_missing()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))

    support.migrate("upgrade", "head")
    _snapshot_seeded_rows()
    yield
    engine.dispose()


# Reference data the migrations seed, and which of its rows to keep: the platform's currencies
# and default fees. Each test starts with exactly the seeded rows, even if the last one changed them.
SEEDED = {"currencies": "TRUE", "pricing_plans": "merchant_id IS NULL"}


def _snapshot_seeded_rows():
    with engine.begin() as conn:
        for table, keep in SEEDED.items():
            conn.execute(text(f'DROP TABLE IF EXISTS "seeded_{table}"'))
            conn.execute(text(f'CREATE UNLOGGED TABLE "seeded_{table}" AS SELECT * FROM "{table}" WHERE {keep}'))


@pytest.fixture(autouse=True)
def clean_state(database):
    """Empty every table and the test Redis DB before each test. Leftovers from a failed test stay inspectable."""
    with engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename <> 'alembic_version' AND tablename NOT LIKE 'seeded\\_%'"
            )
        ).scalars().all()
        quoted = ", ".join(f'"{table}"' for table in tables)
        conn.execute(text("SET LOCAL lock_timeout = '5s'"))  # fail loudly if a leaked session holds a lock
        conn.execute(text(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE"))
        for table in SEEDED:  # in order: plans refer to currencies
            conn.execute(text(f'INSERT INTO "{table}" SELECT * FROM "seeded_{table}"'))
    redis_client.flushdb()


@pytest.fixture(autouse=True)
def books_add_up(clean_state, request):
    """
    The real nightly reconciliation runs on whatever each test left behind, and must find nothing.
    A test that breaks the ledger on purpose opts out with @pytest.mark.breaks_the_books.
    """
    yield
    if request.node.get_closest_marker("breaks_the_books") is None:
        support.assert_books_add_up()


class FakeEmailAdapter(EmailAdapter):
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, to_email: str, subject: str, body: str) -> EmailSendResult:
        self.sent.append({"to": to_email, "subject": subject, "body": body})
        return EmailSendResult(success=True)

    def subjects(self) -> list[str]:
        return [message["subject"] for message in self.sent]


@pytest.fixture(autouse=True)
def mailbox(monkeypatch) -> FakeEmailAdapter:
    """Every email the app sends during a test lands here instead of going out over SMTP."""
    fake = FakeEmailAdapter()
    for module in (auth_service, notification_service, team_service):
        monkeypatch.setattr(module, "get_email_adapter", lambda: fake)
    return fake


@pytest.fixture
def api():
    return support.new_client()


@pytest.fixture
def merchant() -> support.TestMerchant:
    """A test-mode merchant (KYC pending) with sk_test / pk_test keys."""
    return support.create_merchant()


@pytest.fixture
def live_merchant() -> support.TestMerchant:
    """A KYC-approved merchant with test and live key pairs."""
    return support.create_merchant(live=True)


@pytest.fixture
def admin_headers() -> dict:
    return support.create_admin_headers()


@pytest.fixture
def back_to_head():
    """For tests that run migrations backwards: puts the test database back at head afterwards."""
    yield
    engine.dispose()  # no pooled connection may hold a lock the migration needs
    with engine.begin() as conn:
        at = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    if at != support.MIGRATIONS_HEAD:
        with engine.begin() as conn:  # a failed upgrade leaves old-schema rows; clear them first
            tables = conn.execute(text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename <> 'alembic_version' AND tablename NOT LIKE 'seeded\\_%'"
            )).scalars().all()
            conn.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " CASCADE"))
        support.migrate("upgrade", "head")
