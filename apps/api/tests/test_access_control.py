"""Authentication and role-based access control across the whole API.

The route list is read from the application itself, so a route added without a
guard fails here.
"""

import re
from uuid import uuid4

import pytest
from fixtures_db import (  # noqa: F401
    anon_client,
    api_client,
    bearer_headers,
    db_session,
    make_user,
)

from src.ai.api import ChatSessionStore
from src.main import app
from src.models import UserRole

#: Reachable without credentials: liveness probes and the sign-in routes.
PUBLIC = {
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/health/ready"),
    ("GET", "/api/v1/health/live"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
}

SUPERVISOR_ONLY = [
    ("DELETE", "/api/v1/cases/{case_id}"),
    ("DELETE", "/api/v1/wallets/{wallet_id}"),
    ("POST", "/api/v1/risk/sync-all"),
    ("POST", "/api/v1/graph/entities/sync"),
]


def _api_operations() -> list[tuple[str, str]]:
    paths = app.openapi()["paths"]
    return sorted(
        (method.upper(), path)
        for path, operations in paths.items()
        for method in operations
        if path.startswith("/api/v1/") and path != "/api/v1/metrics"
    )


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda _: str(uuid4()), path)


def test_the_route_inventory_is_not_empty() -> None:
    operations = _api_operations()

    assert len(operations) > 60
    assert set(operations) >= PUBLIC


@pytest.mark.parametrize(("method", "path"), [op for op in _api_operations() if op not in PUBLIC])
async def test_route_rejects_anonymous_callers(anon_client, method, path) -> None:
    response = await anon_client.request(method, _concrete(path))

    assert response.status_code == 401, f"{method} {path} -> {response.status_code}"


@pytest.mark.parametrize(("method", "path"), SUPERVISOR_ONLY)
async def test_analyst_cannot_use_supervisor_routes(anon_client, db_session, method, path) -> None:
    analyst = await make_user(db_session, UserRole.ANALYST)

    response = await anon_client.request(method, _concrete(path), headers=bearer_headers(analyst))

    assert response.status_code == 403


async def test_analyst_can_work_a_case(anon_client, db_session) -> None:
    analyst = await make_user(db_session, UserRole.ANALYST)
    headers = bearer_headers(analyst)

    created = await anon_client.post(
        "/api/v1/cases",
        json={"title": "Case", "description": "d", "crime_type": "fraud"},
        headers=headers,
    )

    assert created.status_code == 201
    listed = await anon_client.get("/api/v1/cases", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1


async def test_deactivated_user_is_refused(anon_client, db_session) -> None:
    user = await make_user(db_session, UserRole.ANALYST)
    headers = bearer_headers(user)
    user.is_active = False
    await db_session.commit()

    response = await anon_client.get("/api/v1/cases", headers=headers)

    assert response.status_code == 403


async def test_role_is_read_from_the_database_not_the_token(anon_client, db_session) -> None:
    """A demoted supervisor loses the permission before the token expires."""
    user = await make_user(db_session, UserRole.SUPERVISOR)
    headers = bearer_headers(user)
    user.role = UserRole.ANALYST
    await db_session.commit()

    response = await anon_client.delete(f"/api/v1/cases/{uuid4()}", headers=headers)

    assert response.status_code == 403


async def test_report_author_is_the_signed_in_user(api_client) -> None:
    case = await api_client.post(
        "/api/v1/cases", json={"title": "Case", "description": "d", "crime_type": "fraud"}
    )

    response = await api_client.post(
        "/api/v1/reports",
        params={"case_id": case.json()["id"], "generated_by": str(uuid4())},
        json={
            "title": "R",
            "format": "json",
            "summary": "s",
            "findings": {},
            "risk_assessment": {},
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["generated_by"] == str(api_client.user.id)


@pytest.fixture
async def _fresh_chat_store():
    """The chat store caches a Redis client bound to one test's event loop."""
    ChatSessionStore._redis = None
    yield
    if ChatSessionStore._redis is not None:
        await ChatSessionStore._redis.aclose()
        ChatSessionStore._redis = None


async def test_chat_sessions_belong_to_their_owner(
    anon_client, db_session, _fresh_chat_store
) -> None:
    owner = await make_user(db_session, UserRole.ANALYST)
    other = await make_user(db_session, UserRole.ANALYST)
    supervisor = await make_user(db_session, UserRole.SUPERVISOR)
    session_id = str(uuid4())

    started = await anon_client.post(
        "/api/v1/ai/chat",
        json={"message": "hello", "session_id": session_id},
        headers=bearer_headers(owner),
    )
    assert started.status_code == 200, started.text
    url = f"/api/v1/ai/chat/history/{session_id}"

    assert (await anon_client.get(url, headers=bearer_headers(other))).status_code == 403
    assert (await anon_client.delete(url, headers=bearer_headers(other))).status_code == 403
    intrusion = await anon_client.post(
        "/api/v1/ai/chat",
        json={"message": "hi", "session_id": session_id},
        headers=bearer_headers(other),
    )
    assert intrusion.status_code == 403
    assert (await anon_client.get(url, headers=bearer_headers(supervisor))).status_code == 200
    assert (await anon_client.delete(url, headers=bearer_headers(owner))).status_code == 200
