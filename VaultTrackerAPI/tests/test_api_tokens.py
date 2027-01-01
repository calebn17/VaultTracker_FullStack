"""
S2 agent tokens: create/list/revoke, scoped vtk_ auth, and per-token rate limits.

Token-capable sync/import routes land in later slices, so access checks use the
test-only `/api/v1/s2-agent-probe` route from conftest.
"""

from __future__ import annotations

import hashlib
import os

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models.api_token import ApiToken
from app.models.user import User
from tests.conftest import S2_AGENT_PROBE_PATH

DEBUG_AUTH = {"Authorization": "Bearer vaulttracker-debug-user"}


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_token(client, name: str = "Grok agent", headers: dict | None = None):
    response = client.post(
        "/api/v1/api-tokens",
        json={"name": name},
        headers=headers or DEBUG_AUTH,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token"].startswith("vtk_")
    return body


def _firebase_headers(uid: str) -> dict[str, str]:
    return {"Authorization": f"Bearer firebase-{uid}"}


@pytest.fixture
def firebase_auth(monkeypatch: pytest.MonkeyPatch):
    """Accept Bearer firebase-<uid> as a verified Firebase JWT."""
    monkeypatch.setattr(settings, "debug_auth_enabled", False)
    monkeypatch.setattr(settings, "firebase_credentials_path", "unused.json")

    def _ensure() -> None:
        return None

    def _verify(token: str) -> dict[str, str]:
        prefix = "firebase-"
        if not token.startswith(prefix) or token == prefix:
            raise ValueError("invalid firebase token")
        return {"uid": token[len(prefix) :]}

    monkeypatch.setattr("app.dependencies._ensure_firebase_app", _ensure)
    monkeypatch.setattr("app.dependencies.firebase_auth.verify_id_token", _verify)


def test_debug_sign_in_still_reaches_accounts(raw_client):
    response = raw_client.get("/api/v1/accounts", headers=DEBUG_AUTH)
    assert response.status_code == 200
    assert response.json() == []


def test_firebase_sign_in_still_reaches_accounts(raw_client, firebase_auth):
    response = raw_client.get(
        "/api/v1/accounts", headers=_firebase_headers("user-firebase")
    )
    assert response.status_code == 200
    assert response.json() == []


def test_invalid_firebase_token_still_returns_401(raw_client, firebase_auth):
    response = raw_client.get(
        "/api/v1/accounts",
        headers={"Authorization": "Bearer not-a-valid-jwt"},
    )
    assert response.status_code == 401


def test_create_token_returns_plaintext_once(raw_client, db_session):
    created = _create_token(raw_client, "Grok agent")
    plaintext = created["token"]

    assert created["name"] == "Grok agent"
    assert created["prefix"] == plaintext[: len(created["prefix"])]
    assert created["prefix"].startswith("vtk_")
    assert "id" in created
    assert created.get("last_used_at") is None
    assert created.get("revoked_at") is None

    listed = raw_client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["id"] == created["id"]
    assert rows[0]["name"] == "Grok agent"
    assert rows[0]["prefix"] == created["prefix"]
    assert "token" not in rows[0]
    assert plaintext not in listed.text

    stored = db_session.query(ApiToken).one()
    assert stored.token_hash == _sha256(plaintext)
    assert stored.token_hash != plaintext
    assert stored.prefix == created["prefix"]
    dumped = " ".join(
        str(getattr(stored, column.name)) for column in inspect(ApiToken).columns
    )
    assert plaintext not in dumped


def test_list_tokens_is_scoped_to_owner(raw_client, firebase_auth, db_session):
    owner = _create_token(raw_client, "owner-agent", headers=_firebase_headers("owner"))
    other = _create_token(raw_client, "other-agent", headers=_firebase_headers("other"))

    owner_list = raw_client.get(
        "/api/v1/api-tokens", headers=_firebase_headers("owner")
    )
    other_list = raw_client.get(
        "/api/v1/api-tokens", headers=_firebase_headers("other")
    )
    assert owner_list.status_code == 200
    assert other_list.status_code == 200
    assert [row["id"] for row in owner_list.json()] == [owner["id"]]
    assert [row["id"] for row in other_list.json()] == [other["id"]]
    assert owner["token"] not in owner_list.text
    assert other["token"] not in other_list.text
    assert db_session.query(User).filter(User.firebase_id == "owner").one()
    assert db_session.query(User).filter(User.firebase_id == "other").one()


def test_valid_token_reaches_agent_probe_as_owner(agent_client, db_session):
    created = _create_token(agent_client)
    debug_user = db_session.query(User).filter(User.firebase_id == "debug-user").one()

    response = agent_client.get(
        S2_AGENT_PROBE_PATH,
        headers={"Authorization": f"Bearer {created['token']}"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "user_id": debug_user.id,
        "firebase_id": "debug-user",
    }


def test_agent_probe_sees_only_token_owner_data(
    agent_client, firebase_auth, db_session
):
    owner = _create_token(
        agent_client, "owner-agent", headers=_firebase_headers("owner")
    )
    other = _create_token(
        agent_client, "other-agent", headers=_firebase_headers("other")
    )
    owner_user = db_session.query(User).filter(User.firebase_id == "owner").one()
    other_user = db_session.query(User).filter(User.firebase_id == "other").one()

    owner_probe = agent_client.get(
        S2_AGENT_PROBE_PATH,
        headers={"Authorization": f"Bearer {owner['token']}"},
    )
    other_probe = agent_client.get(
        S2_AGENT_PROBE_PATH,
        headers={"Authorization": f"Bearer {other['token']}"},
    )
    assert owner_probe.status_code == 200
    assert other_probe.status_code == 200
    assert owner_probe.json()["user_id"] == owner_user.id
    assert other_probe.json()["user_id"] == other_user.id
    assert owner_probe.json()["user_id"] != other_probe.json()["user_id"]


def test_debug_and_firebase_can_use_agent_probe(agent_client, firebase_auth):
    firebase = agent_client.get(
        S2_AGENT_PROBE_PATH, headers=_firebase_headers("probe-user")
    )
    assert firebase.status_code == 200
    assert firebase.json()["firebase_id"] == "probe-user"


def test_debug_token_can_use_agent_probe(agent_client):
    response = agent_client.get(S2_AGENT_PROBE_PATH, headers=DEBUG_AUTH)
    assert response.status_code == 200
    assert response.json()["firebase_id"] == "debug-user"


@pytest.mark.parametrize(
    "header",
    [
        {"Authorization": "Bearer vtk_unknown-token-value"},
        {"Authorization": "Bearer vtk_"},
        {"Authorization": "Bearer vtk_!!!"},
    ],
)
def test_unknown_and_malformed_tokens_return_401(agent_client, header):
    response = agent_client.get(S2_AGENT_PROBE_PATH, headers=header)
    assert response.status_code == 401


def test_malformed_non_vtk_token_returns_401_on_agent_probe(
    agent_client, firebase_auth
):
    response = agent_client.get(
        S2_AGENT_PROBE_PATH,
        headers={"Authorization": "Bearer not-vtk"},
    )
    assert response.status_code == 401


def test_revoked_token_returns_401(agent_client):
    created = _create_token(agent_client)
    token_header = {"Authorization": f"Bearer {created['token']}"}

    live = agent_client.get(S2_AGENT_PROBE_PATH, headers=token_header)
    assert live.status_code == 200

    revoked = agent_client.delete(
        f"/api/v1/api-tokens/{created['id']}", headers=DEBUG_AUTH
    )
    assert revoked.status_code == 204

    denied = agent_client.get(S2_AGENT_PROBE_PATH, headers=token_header)
    assert denied.status_code == 401


def test_valid_token_is_rejected_on_user_routes(agent_client):
    created = _create_token(agent_client)
    token_header = {"Authorization": f"Bearer {created['token']}"}

    delete_data = agent_client.delete("/api/v1/users/me/data", headers=token_header)
    transactions = agent_client.get("/api/v1/transactions", headers=token_header)
    list_tokens = agent_client.get("/api/v1/api-tokens", headers=token_header)
    create_tokens = agent_client.post(
        "/api/v1/api-tokens",
        json={"name": "stolen"},
        headers=token_header,
    )
    revoke = agent_client.delete(
        f"/api/v1/api-tokens/{created['id']}", headers=token_header
    )
    accounts = agent_client.get("/api/v1/accounts", headers=token_header)

    assert delete_data.status_code == 401
    assert transactions.status_code == 401
    assert list_tokens.status_code == 401
    assert create_tokens.status_code == 401
    assert revoke.status_code == 401
    assert accounts.status_code == 401


def test_token_use_sets_last_used_at(agent_client):
    created = _create_token(agent_client)
    probe = agent_client.get(
        S2_AGENT_PROBE_PATH,
        headers={"Authorization": f"Bearer {created['token']}"},
    )
    assert probe.status_code == 200

    listed = agent_client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
    assert listed.status_code == 200
    assert listed.json()[0]["last_used_at"] is not None
    assert created["token"] not in listed.text


def test_cannot_revoke_another_users_token(raw_client, firebase_auth):
    owner = _create_token(raw_client, "owner-agent", headers=_firebase_headers("owner"))
    stolen = raw_client.delete(
        f"/api/v1/api-tokens/{owner['id']}",
        headers=_firebase_headers("other"),
    )
    assert stolen.status_code == 404

    still_listed = raw_client.get(
        "/api/v1/api-tokens", headers=_firebase_headers("owner")
    )
    assert still_listed.status_code == 200
    assert still_listed.json()[0]["id"] == owner["id"]
    assert still_listed.json()[0]["revoked_at"] is None


def test_empty_token_name_is_rejected(raw_client):
    response = raw_client.post(
        "/api/v1/api-tokens",
        json={"name": "   "},
        headers=DEBUG_AUTH,
    )
    assert response.status_code == 422


def test_rate_limit_key_is_per_token(agent_client, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "rate_limit_read", "1/second")
    token_a = _create_token(agent_client, "agent-a")["token"]
    token_b = _create_token(agent_client, "agent-b")["token"]
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    first_a = agent_client.get(S2_AGENT_PROBE_PATH, headers=headers_a)
    second_a = agent_client.get(S2_AGENT_PROBE_PATH, headers=headers_a)
    first_b = agent_client.get(S2_AGENT_PROBE_PATH, headers=headers_b)

    assert first_a.status_code == 200
    assert second_a.status_code == 429
    assert first_b.status_code == 200


def _s2_postgres_url() -> str | None:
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


@pytest.fixture
def s2_pg_engine():
    url = _s2_postgres_url()
    if url is None:
        pytest.skip("VT_S2_POSTGRES_URL/VT_S1_POSTGRES_URL is not set")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS s2_tokens CASCADE"))
        conn.execute(text("CREATE SCHEMA s2_tokens"))
        conn.execute(text("SET search_path TO s2_tokens"))
    engine = create_engine(
        url,
        connect_args={"options": "-csearch_path=s2_tokens"},
    )
    try:
        yield engine
    finally:
        engine.dispose()
        cleanup = create_engine(url)
        with cleanup.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS s2_tokens CASCADE"))
        cleanup.dispose()


def test_postgres_token_create_use_and_revoke(
    s2_pg_engine, monkeypatch: pytest.MonkeyPatch
):
    """Token hash lookup and revoke must work on Postgres, not only SQLite."""
    from fastapi.testclient import TestClient

    import app.main as main
    from app.database import Base, get_db

    Base.metadata.create_all(bind=s2_pg_engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=s2_pg_engine)
    monkeypatch.setattr(settings, "debug_auth_enabled", True)
    _mount = __import__("tests.conftest", fromlist=["_mount_s2_agent_probe"])
    _mount._mount_s2_agent_probe()

    db = Session()
    try:

        def override_get_db():
            yield db

        main.app.dependency_overrides[get_db] = override_get_db
        with TestClient(main.app) as client:
            created = client.post(
                "/api/v1/api-tokens",
                json={"name": "pg-agent"},
                headers=DEBUG_AUTH,
            )
            assert created.status_code == 201, created.text
            plaintext = created.json()["token"]
            token_id = created.json()["id"]

            probe = client.get(
                S2_AGENT_PROBE_PATH,
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert probe.status_code == 200
            assert probe.json()["firebase_id"] == "debug-user"

            listed = client.get("/api/v1/api-tokens", headers=DEBUG_AUTH)
            assert listed.status_code == 200
            assert plaintext not in listed.text
            assert listed.json()[0]["last_used_at"] is not None

            stored = db.query(ApiToken).one()
            assert stored.token_hash == _sha256(plaintext)
            assert plaintext not in stored.token_hash

            revoked = client.delete(
                f"/api/v1/api-tokens/{token_id}", headers=DEBUG_AUTH
            )
            assert revoked.status_code == 204
            denied = client.get(
                S2_AGENT_PROBE_PATH,
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert denied.status_code == 401

            forbidden = client.get(
                "/api/v1/transactions",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            assert forbidden.status_code == 401
    finally:
        main.app.dependency_overrides.clear()
        db.close()
