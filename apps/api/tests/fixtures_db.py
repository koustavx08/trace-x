"""
Shared, additive test fixtures for WS4 (backend test suite).

This module intentionally lives outside conftest.py so that the shared
DB/HTTP fixtures used by test_wallets.py, test_cases.py, test_graph.py,
test_risk.py and test_reports.py can be reused without editing the
pre-existing conftest.py fixtures (test_engine/test_session/event_loop).

Import what you need directly into a test module, e.g.:

    from fixtures_db import db_session, api_client  # noqa: F401

`db_session` is intentionally independent from conftest.py's session-scoped
`test_engine` fixture: that fixture eagerly creates the schema the moment
any test requests it, and if the `tracex_test` Postgres database isn't
reachable (e.g. no local Postgres/Docker in a sandbox), a session-scoped
fixture failure would ERROR every subsequent test that depends on it for
the rest of the run. `db_session` instead probes connectivity itself and
calls `pytest.skip(...)` on failure, so tests that need a real database
skip cleanly (not "pass" falsely, not cascade-error) when one isn't
available, while still exercising the real DB code path whenever Postgres
*is* reachable (e.g. in CI / a docker-compose'd dev environment).
"""

from collections.abc import AsyncGenerator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.auth import create_access_token
from src.core.config import get_settings
from src.core.database import Base, get_session
from src.main import app
from src.models import User, UserRole


def _test_database_url() -> str:
    """DATABASE_URL with only the *database name* swapped for `tracex_test`.

    A plain `.replace("tracex", "tracex_test")` also rewrote the credentials --
    `postgresql+asyncpg://tracex:tracex@postgres:5432/tracex` became
    `postgresql+asyncpg://tracex_test:tracex_test@postgres:5432/tracex_test`,
    a role that does not exist. Connecting failed, and because these fixtures
    skip rather than fail on connection errors, every database-backed test
    silently skipped instead of ever running.
    """
    settings = get_settings()
    url = make_url(settings.DATABASE_URL)
    name = url.database or "tracex"
    if not name.endswith("_test"):
        name = f"{name}_test"
    return url.set(database=name).render_as_string(hide_password=False)


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """A real AsyncSession against the `tracex_test` Postgres database.

    Skips (does not fail/error) the requesting test if that database isn't
    reachable.
    """
    engine = create_async_engine(_test_database_url(), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            await conn.run_sync(Base.metadata.create_all)
    except Exception as exc:  # pragma: no cover - environment dependent
        await engine.dispose()
        pytest.skip(f"tracex_test Postgres database not reachable: {exc}")
        return

    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    session = async_session()
    try:
        yield session
    finally:
        await session.rollback()
        await session.close()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.fixture
async def anon_client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    """An httpx AsyncClient, with no credentials, wired to the FastAPI app, with `get_session`
    overridden to hand out the `tracex_test`-backed `db_session` instead of
    the real dev/prod database `main.py`/`core.database` otherwise points
    at. Depends on `db_session`, so it skips under the same conditions.
    """

    async def _override_get_session():
        yield db_session

    app.dependency_overrides[get_session] = _override_get_session

    # The audit logger deliberately persists on its own session so audit rows
    # survive a rolled-back request transaction -- which also means it ignores
    # the dependency override above and would write to the real dev database.
    # Point it at this test's engine for the duration of the test.
    from src.auth import audit_logger, limiter

    # The login rate limiter keys on client IP, and every test hits the app as
    # 127.0.0.1 through the same process-wide Limiter. Without a reset, a test
    # that deliberately trips the limit (test_login_rate_limiting) leaves the
    # bucket full, and the *next* test's login silently gets a 429 instead of
    # a 200 -- which is exactly how the audit-log test came to see no login
    # row. Start each test with a clean limiter.
    limiter.reset()

    # Its own engine on the same test database: `db_session.get_bind()` hands
    # back the sync Engine facade, which async_sessionmaker rejects.
    audit_engine = create_async_engine(_test_database_url(), poolclass=NullPool)
    previous_factory = audit_logger._session_factory
    audit_logger.set_session_factory(
        async_sessionmaker(audit_engine, class_=AsyncSession, expire_on_commit=False)
    )

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        audit_logger.set_session_factory(previous_factory)
        await audit_engine.dispose()
        app.dependency_overrides.pop(get_session, None)


async def make_user(session: AsyncSession, role: UserRole) -> User:
    """Persist an active user with the given role."""
    user = User(
        id=uuid4(),
        email=f"{role.value}.{uuid4().hex[:10]}@example.com",
        full_name=f"Test {role.value}",
        role=role,
        hashed_password="not-used-by-token-auth",
        is_active=True,
    )
    session.add(user)
    await session.commit()
    return user


def bearer_headers(user: User) -> dict[str, str]:
    """An Authorization header carrying a real access token for `user`."""
    token = create_access_token({"sub": str(user.id), "email": user.email, "role": user.role.value})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def api_client(
    anon_client: AsyncClient, db_session: AsyncSession
) -> AsyncGenerator[AsyncClient, None]:
    """`anon_client` signed in as an administrator, through the real token path.

    The signed-in row is available as `api_client.user`.
    """
    user = await make_user(db_session, UserRole.ADMIN)
    anon_client.headers.update(bearer_headers(user))
    anon_client.user = user  # type: ignore[attr-defined]
    yield anon_client
