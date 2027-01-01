"""
Follow-up S2 tests added after review cycle 1 of PR #36.

These lock the list-response schema, full-route token scope, and surviving
mutations without editing the red-baseline file `tests/test_api_tokens.py`.
Each HTTP case runs on SQLite and, when a scratch URL is set, on Postgres.
Requests use the real `get_db` session lifecycle so a missing commit is visible
from a second session.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Iterator

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

import app.database as db
from app.config import settings
from app.dependencies import (
    get_agent_or_user,
    get_current_household,
    get_current_user,
    require_current_household,
)
from app.main import app
from app.models.api_token import ApiToken
from app.rate_limit import get_rate_limit_key, reset_rate_limit_storage
from tests.conftest import S2_AGENT_PROBE_PATH, _mount_s2_agent_probe

DEBUG_AUTH = {"Authorization": "Bearer vaulttracker-debug-user"}
PUBLIC_TOKEN_KEYS = {
    "id",
    "name",
    "prefix",
    "created_at",
    "last_used_at",
    "revoked_at",
}
# Token-capable routes. Production sync/import land in later slices; S2 exposes
# only the test probe. Every other authenticated operation must reject vtk_.
VTK_ALLOWLIST = {("GET", S2_AGENT_PROBE_PATH)}
_AUTH_CALLS = {
    get_current_user,
    get_current_household,
    require_current_household,
    get_agent_or_user,
}
_PATH_PARAM = re.compile(r"\{[^}]+\}")


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _postgres_url() -> str | None:
    raw = (
        os.environ.get("VT_S2_POSTGRES_URL", "").strip()
        or os.environ.get("VT_S1_POSTGRES_URL", "").strip()
    )
    if not raw:
        return None
    url = make_url(raw)
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg2")
    database = (url.database or "").lower()
    if "scratch" not in database and "test" not in database:
        pytest.fail(
            f"Postgres URL must name a scratch/test database, got {url.database!r}"
        )
    return url.render_as_string(hide_password=False)


def _iter_api_routes(routes, prefix: str = "") -> Iterator[tuple[str, APIRoute]]:
    for route in routes:
        if type(route).__name__ == "_IncludedRouter":
            ctx = route.include_context
            child_prefix = prefix + (ctx.prefix or "")
            yield from _iter_api_routes(route.original_router.routes, child_prefix)
        elif isinstance(route, APIRoute):
            yield prefix + route.path, route


def _dependant_calls(dependant, seen: set[int] | None = None) -> list:
    seen = seen if seen is not None else set()
    if id(dependant) in seen:
        return []
    seen.add(id(dependant))
    found = [dependant.call] if dependant.call is not None else []
    for child in dependant.dependencies:
        found.extend(_dependant_calls(child, seen))
    return found


def _authenticated_operations() -> list[tuple[str, str]]:
    operations: list[tuple[str, str]] = []
    for path, route in _iter_api_routes(app.routes):
        calls = _dependant_calls(route.dependant)
        if not any(call in _AUTH_CALLS for call in calls):
            continue
        for method in sorted(route.methods - {"HEAD"}):
            operations.append((method, path))
    return operations


def _concrete_path(path: str) -> str:
    return _PATH_PARAM.sub("missing-id", path)


def _raise_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "rate_limit_read", "1000/minute")
    monkeypatch.setattr(settings, "rate_limit_write", "1000/minute")
    monkeypatch.setattr(settings, "rate_limit_external", "1000/minute")
    reset_rate_limit_storage()


@pytest.fixture(params=["sqlite", "postgres"])
def review_http(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Real-auth client whose requests open and close their own DB session."""
    monkeypatch.setattr(settings, "debug_auth_enabled", True)
    _raise_rate_limits(monkeypatch)
    _mount_s2_agent_probe()
    app.dependency_overrides.clear()

    engine = None
    cleanup_url = None
    if request.param == "postgres":
        url = _postgres_url()
        if url is None:
            pytest.skip("VT_S2_POSTGRES_URL/VT_S1_POSTGRES_URL is not set")
        bootstrap = create_engine(url)
        with bootstrap.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS s2_review CASCADE"))
            conn.execute(text("CREATE SCHEMA s2_review"))
        bootstrap.dispose()
        engine = create_engine(
            url,
            connect_args={"options": "-csearch_path=s2_review"},
        )
        db.Base.metadata.create_all(bind=engine)
        session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        monkeypatch.setattr(db, "engine", engine)
        monkeypatch.setattr(db, "SessionLocal", session_factory)
        cleanup_url = url
    else:
        session_factory = db.SessionLocal

    try:
        with TestClient(app) as client:
            yield client, session_factory
    finally:
        app.dependency_overrides.clear()
        if engine is not None:
            engine.dispose()
        if cleanup_url is not None:
            cleanup = create_engine(cleanup_url)
            with cleanup.begin() as conn:
                conn.execute(text("DROP SCHEMA IF EXISTS s2_review CASCADE"))
            cleanup.dispose()


def _create_token(client: TestClient, name: str = "review-agent") -> dict:
    response = client.post(
        "/api/v1/api-tokens",
        json={"name": name},
        headers=DEBUG_AUTH,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token"].startswith("vtk_")
    return body


def _token_header(plaintext: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plaintext}"}


def _second_session(session_factory) -> Session:
    return session_factory()


def test_list_tokens_returns_exact_public_keys(review_http):
    client, _session_factory = review_http
    created = _create_token(client)

    listed = client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert set(rows[0]) == PUBLIC_TOKEN_KEYS
    assert "token_hash" not in rows[0]
    assert "user_id" not in rows[0]
    assert "token" not in rows[0]
    assert created["token"] not in listed.text
    assert set(created) == PUBLIC_TOKEN_KEYS | {"token"}


def test_list_returns_live_and_revoked_tokens_with_public_keys(review_http):
    client, _session_factory = review_http
    live = _create_token(client, "live-agent")
    revoked = _create_token(client, "revoked-agent")

    revoke = client.delete(f"/api/v1/api-tokens/{revoked['id']}", headers=DEBUG_AUTH)
    assert revoke.status_code == 204

    listed = client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.status_code == 200
    rows = listed.json()
    assert {row["id"] for row in rows} == {live["id"], revoked["id"]}
    assert len(rows) == 2
    for row in rows:
        assert set(row) == PUBLIC_TOKEN_KEYS
        assert "token_hash" not in row
        assert "user_id" not in row
        assert "token" not in row
    assert live["token"] not in listed.text
    assert revoked["token"] not in listed.text

    by_id = {row["id"]: row for row in rows}
    assert by_id[live["id"]]["revoked_at"] is None
    assert by_id[revoked["id"]]["revoked_at"] is not None

    denied = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(revoked["token"]))
    still_live = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(live["token"]))
    assert denied.status_code == 401
    assert still_live.status_code == 200


def test_live_token_is_rejected_on_every_authenticated_route(review_http):
    client, _session_factory = review_http
    created = _create_token(client)
    headers = _token_header(created["token"])

    operations = _authenticated_operations()
    assert len(operations) >= 36
    paths = {path for _method, path in operations}
    for required in (
        "/api/v1/dashboard",
        "/api/v1/assets",
        "/api/v1/fire/profile",
        "/api/v1/households",
        "/api/v1/analytics",
        "/api/v1/networth/history",
        "/api/v1/prices/refresh",
        "/api/v1/transactions",
        "/api/v1/accounts",
        "/api/v1/api-tokens",
        S2_AGENT_PROBE_PATH,
    ):
        assert required in paths

    rejected = []
    allowed = []
    for method, path in operations:
        concrete = _concrete_path(path)
        kwargs: dict = {"headers": headers}
        if method in {"POST", "PUT", "PATCH"}:
            kwargs["json"] = {}
        response = client.request(method, concrete, **kwargs)
        if (method, path) in VTK_ALLOWLIST:
            allowed.append((method, path, response.status_code))
            assert response.status_code == 200, (
                f"{method} {path} is allow-listed for vtk_ but returned "
                f"{response.status_code}: {response.text}"
            )
        else:
            rejected.append((method, path, response.status_code))
            assert response.status_code == 401, (
                f"{method} {path} accepted a live vtk_ token: "
                f"{response.status_code} {response.text}"
            )

    assert allowed == [("GET", S2_AGENT_PROBE_PATH, 200)]
    assert len(rejected) >= 36


def test_near_miss_token_with_matching_prefix_returns_401(review_http):
    client, _session_factory = review_http
    created = _create_token(client)
    plaintext = created["token"]
    prefix = created["prefix"]
    assert len(prefix) == 12
    near_miss = prefix + plaintext[12:][::-1]
    if near_miss == plaintext:
        near_miss = prefix + ("A" if plaintext[-1] != "A" else "B") + plaintext[13:]
    assert near_miss.startswith(prefix)
    assert near_miss != plaintext

    denied = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(near_miss))
    assert denied.status_code == 401
    live = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(plaintext))
    assert live.status_code == 200


def test_debug_token_rejected_when_debug_auth_is_off(
    review_http, monkeypatch: pytest.MonkeyPatch
):
    client, _session_factory = review_http
    monkeypatch.setattr(settings, "debug_auth_enabled", False)
    monkeypatch.setattr(settings, "firebase_credentials_path", "unused.json")
    monkeypatch.setattr("app.dependencies._ensure_firebase_app", lambda: None)

    def _reject(_token: str) -> dict[str, str]:
        raise ValueError("invalid firebase token")

    monkeypatch.setattr("app.dependencies.firebase_auth.verify_id_token", _reject)

    for path in ("/api/v1/accounts", S2_AGENT_PROBE_PATH, "/api/v1/api-tokens"):
        response = client.get(path, headers=DEBUG_AUTH)
        assert response.status_code == 401, path
        assert response.json()["detail"] == "Invalid or expired token"


def test_create_revoke_and_last_used_persist_in_a_second_session(review_http):
    client, session_factory = review_http
    created = _create_token(client)
    token_id = created["id"]

    created_session = _second_session(session_factory)
    try:
        stored = created_session.query(ApiToken).filter(ApiToken.id == token_id).one()
        assert stored.token_hash == _sha256(created["token"])
        assert stored.last_used_at is None
        assert stored.revoked_at is None
    finally:
        created_session.close()

    probe = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(created["token"]))
    assert probe.status_code == 200

    used_session = _second_session(session_factory)
    try:
        used = used_session.query(ApiToken).filter(ApiToken.id == token_id).one()
        assert used.last_used_at is not None
    finally:
        used_session.close()

    revoked = client.delete(f"/api/v1/api-tokens/{token_id}", headers=DEBUG_AUTH)
    assert revoked.status_code == 204

    revoked_session = _second_session(session_factory)
    try:
        row = revoked_session.query(ApiToken).filter(ApiToken.id == token_id).one()
        assert row.revoked_at is not None
    finally:
        revoked_session.close()

    denied = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(created["token"]))
    assert denied.status_code == 401


def test_display_prefix_length_is_twelve(review_http):
    client, _session_factory = review_http
    created = _create_token(client)
    assert len(created["prefix"]) == 12
    assert created["prefix"] == created["token"][:12]
    listed = client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.status_code == 200
    assert listed.json()[0]["prefix"] == created["prefix"]
    assert len(listed.json()[0]["prefix"]) == 12


def test_rate_limit_key_is_neither_plaintext_nor_prefix(review_http):
    client, _session_factory = review_http
    created = _create_token(client)
    token = created["token"]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": S2_AGENT_PROBE_PATH,
        "raw_path": S2_AGENT_PROBE_PATH.encode("ascii"),
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode("ascii"))],
        "client": ("127.0.0.1", 123),
        "server": ("testserver", 80),
    }
    key = get_rate_limit_key(Request(scope))
    assert key == f"token:{_sha256(token)}"
    assert key != token
    assert key != token[:12]
    assert key != created["prefix"]
    assert token not in key
    assert created["prefix"] not in key


def test_repeat_revoke_keeps_timestamp_and_returns_204(review_http):
    client, session_factory = review_http
    created = _create_token(client)
    token_id = created["id"]

    first = client.delete(f"/api/v1/api-tokens/{token_id}", headers=DEBUG_AUTH)
    assert first.status_code == 204

    first_session = _second_session(session_factory)
    try:
        first_revoked_at = (
            first_session.query(ApiToken)
            .filter(ApiToken.id == token_id)
            .one()
            .revoked_at
        )
        assert first_revoked_at is not None
    finally:
        first_session.close()

    time.sleep(0.02)
    second = client.delete(f"/api/v1/api-tokens/{token_id}", headers=DEBUG_AUTH)
    assert second.status_code == 204

    second_session = _second_session(session_factory)
    try:
        second_revoked_at = (
            second_session.query(ApiToken)
            .filter(ApiToken.id == token_id)
            .one()
            .revoked_at
        )
        assert second_revoked_at == first_revoked_at
    finally:
        second_session.close()


def test_non_bearer_scheme_is_rejected(review_http):
    client, _session_factory = review_http
    created = _create_token(client)
    token = created["token"]

    bare = client.get(S2_AGENT_PROBE_PATH, headers={"Authorization": token})
    token_scheme = client.get(
        S2_AGENT_PROBE_PATH, headers={"Authorization": f"Token {token}"}
    )
    basic = client.get(S2_AGENT_PROBE_PATH, headers={"Authorization": f"Basic {token}"})
    live = client.get(S2_AGENT_PROBE_PATH, headers=_token_header(token))

    assert bare.status_code == 401
    assert token_scheme.status_code == 401
    assert basic.status_code == 401
    assert live.status_code == 200


def test_token_name_is_stripped(review_http):
    client, _session_factory = review_http
    created = _create_token(client, "  spaced name  ")
    assert created["name"] == "spaced name"
    listed = client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.json()[0]["name"] == "spaced name"


def test_token_name_max_length_is_enforced(review_http):
    client, _session_factory = review_http
    accepted = client.post(
        "/api/v1/api-tokens",
        json={"name": "n" * 100},
        headers=DEBUG_AUTH,
    )
    rejected = client.post(
        "/api/v1/api-tokens",
        json={"name": "n" * 101},
        headers=DEBUG_AUTH,
    )
    assert accepted.status_code == 201
    assert accepted.json()["name"] == "n" * 100
    assert rejected.status_code == 422


def test_create_token_is_write_rate_limited(
    review_http, monkeypatch: pytest.MonkeyPatch
):
    client, _session_factory = review_http
    monkeypatch.setattr(settings, "rate_limit_write", "1/second")
    reset_rate_limit_storage()

    first = client.post(
        "/api/v1/api-tokens",
        json={"name": "first"},
        headers=DEBUG_AUTH,
    )
    second = client.post(
        "/api/v1/api-tokens",
        json={"name": "second"},
        headers=DEBUG_AUTH,
    )
    assert first.status_code == 201
    assert second.status_code == 429
