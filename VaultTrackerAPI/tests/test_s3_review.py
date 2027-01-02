"""
Follow-up S3 tests added after review cycle 1 of PR #37.

These lock the review defects and the surviving mutations without editing the
red-baseline file `tests/test_reconcile.py`. Each HTTP and service case runs on
SQLite and, when a scratch URL is set, on Postgres.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.database as db
from app.config import settings
from app.main import app
from app.models.account import Account
from app.models.account_import import AccountImport
from app.models.asset import Asset
from app.models.networth_snapshot import NetWorthSnapshot
from app.models.recurring_buy import RecurringBuy
from app.models.recurring_buy_occurrence import RecurringBuyOccurrence
from app.models.transaction import Transaction
from app.models.user import User
from app.rate_limit import reset_rate_limit_storage
from app.services.positions import (
    account_positions,
    as_of_timestamp,
    utc_calendar_date,
    utc_datetime,
)
from app.services.reconcile import apply_activity, apply_statement, on_manual_write

DEBUG_AUTH = {"Authorization": "Bearer vaulttracker-debug-user"}
QTY_EPS = 1e-6
STATEMENT_AS_OF = "2027-01-31"


def _postgres_url() -> str | None:
    raw = os.environ.get("VT_S1_POSTGRES_URL", "").strip()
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
    app.dependency_overrides.clear()

    engine = None
    cleanup_url = None
    if request.param == "postgres":
        url = _postgres_url()
        if url is None:
            pytest.skip("VT_S1_POSTGRES_URL is not set")
        bootstrap = create_engine(url)
        with bootstrap.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS s3_review CASCADE"))
            conn.execute(text("CREATE SCHEMA s3_review"))
        bootstrap.dispose()
        engine = create_engine(
            url,
            connect_args={"options": "-csearch_path=s3_review"},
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
                conn.execute(text("DROP SCHEMA IF EXISTS s3_review CASCADE"))
            cleanup.dispose()


def _pin_clock(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return when.replace(tzinfo=None)
            return when.astimezone(tz)

    monkeypatch.setattr("app.services.price_service.datetime", FrozenDateTime)
    monkeypatch.setattr("app.services.asset_sync.datetime", FrozenDateTime)


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _get(client: TestClient, path: str):
    response = client.get(path, headers=DEBUG_AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _create_account(client: TestClient, name: str = "Schwab") -> dict:
    response = client.post(
        "/api/v1/accounts",
        headers=DEBUG_AUTH,
        json={"name": name, "account_type": "brokerage"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_asset(
    client: TestClient,
    *,
    name: str,
    category: str,
    symbol: str | None = None,
) -> dict:
    response = client.post(
        "/api/v1/assets",
        headers=DEBUG_AUTH,
        json={
            "name": name,
            "symbol": symbol,
            "category": category,
            "quantity": 0.0,
            "current_value": 0.0,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _smart_buy(client: TestClient, **overrides) -> dict:
    body = {
        "transaction_type": "buy",
        "category": "stocks",
        "asset_name": "Vanguard S&P 500 ETF",
        "symbol": "VOO",
        "quantity": 1.0,
        "price_per_unit": 500.0,
        "account_name": "Schwab",
        "account_type": "brokerage",
    }
    body.update(overrides)
    response = client.post("/api/v1/transactions/smart", headers=DEBUG_AUTH, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _plain_create(client: TestClient, **overrides) -> dict:
    body = {
        "asset_id": overrides.pop("asset_id"),
        "account_id": overrides.pop("account_id"),
        "transaction_type": "buy",
        "quantity": 1.0,
        "price_per_unit": 500.0,
        "date": "2027-01-10T15:00:00Z",
    }
    body.update(overrides)
    response = client.post("/api/v1/transactions", headers=DEBUG_AUTH, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _user(session_factory) -> User:
    session = session_factory()
    try:
        user = session.query(User).filter(User.firebase_id == "debug-user").one()
        session.expunge(user)
        return user
    finally:
        session.close()


def _account_row(session_factory, account_id: str) -> Account:
    session = session_factory()
    try:
        row = session.query(Account).filter(Account.id == account_id).one()
        session.expunge(row)
        return row
    finally:
        session.close()


def _asset_by_id(client: TestClient, asset_id: str) -> dict | None:
    rows = _get(client, "/api/v1/assets")
    return next((row for row in rows if row["id"] == asset_id), None)


def _asset_by_symbol(client: TestClient, symbol: str, category: str = "stocks") -> dict:
    rows = _get(client, "/api/v1/assets")
    return next(
        row
        for row in rows
        if row.get("symbol") == symbol and row.get("category") == category
    )


def _insert_tx(
    session_factory,
    *,
    user_id: str,
    account_id: str,
    asset_id: str,
    quantity: float,
    price: float,
    when: str | datetime,
    source: str,
    side: str = "buy",
    update_asset: bool = True,
) -> Transaction:
    session = session_factory()
    try:
        stamp = when if isinstance(when, datetime) else _utc(when)
        row = Transaction(
            id=str(uuid.uuid4()),
            user_id=user_id,
            asset_id=asset_id,
            account_id=account_id,
            transaction_type=side,
            quantity=quantity,
            price_per_unit=price,
            date=stamp,
            source=source,
        )
        session.add(row)
        if update_asset:
            asset = session.query(Asset).filter(Asset.id == asset_id).one()
            if side == "buy":
                asset.quantity = (asset.quantity or 0.0) + quantity
            else:
                asset.quantity = (asset.quantity or 0.0) - quantity
            asset.current_value = (asset.quantity or 0.0) * price
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row
    finally:
        session.close()


def _apply_statement(session_factory, account_id: str, payload: dict):
    session = session_factory()
    try:
        user = session.query(User).filter(User.firebase_id == "debug-user").one()
        account = session.query(Account).filter(Account.id == account_id).one()
        result = apply_statement(session, user, account, payload)
        session.commit()
        return result
    finally:
        session.close()


def _apply_activity(session_factory, account_id: str, payload: dict):
    session = session_factory()
    try:
        user = session.query(User).filter(User.firebase_id == "debug-user").one()
        account = session.query(Account).filter(Account.id == account_id).one()
        result = apply_activity(session, user, account, payload)
        session.commit()
        return result
    finally:
        session.close()


def _statement(account_id: str, **overrides) -> dict:
    payload = {
        "account_id": account_id,
        "kind": "statement",
        "as_of": STATEMENT_AS_OF,
        "source_label": "schwab-2027-01.pdf",
        "positions": [
            {
                "symbol": "VOO",
                "name": "Vanguard S&P 500 ETF",
                "category": "stocks",
                "quantity": 3.912,
                "price": 505.00,
            },
            {
                "symbol": None,
                "name": "Cash",
                "category": "cash",
                "quantity": 120.40,
                "price": 1.0,
            },
        ],
        "transactions": [],
    }
    payload.update(overrides)
    return payload


def _list_tx(client: TestClient) -> list[dict]:
    return _get(client, "/api/v1/transactions")


def _qty_as_of(
    rows: list[dict],
    *,
    account_id: str,
    as_of: str,
    symbol: str | None = None,
    category: str | None = None,
) -> float:
    total = 0.0
    for row in rows:
        if row["account_id"] != account_id:
            continue
        parsed = datetime.fromisoformat(row["date"].replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed.astimezone(timezone.utc).date().isoformat() > as_of:
            continue
        asset = row["asset"]
        if symbol is not None and asset.get("symbol") != symbol:
            continue
        if category is not None and asset.get("category") != category:
            continue
        signed = (
            row["quantity"] if row["transaction_type"] == "buy" else -row["quantity"]
        )
        total += signed
    return total


def _prime_user(client: TestClient) -> None:
    listed = client.get("/api/v1/accounts", headers=DEBUG_AUTH)
    assert listed.status_code == 200, listed.text


# --- Finding 1: stale or negative asset totals ---


def test_omitted_estimate_holding_zeros_asset_and_dashboard(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    aapl = _create_asset(client, name="Apple", category="stocks", symbol="AAPL")
    cash = _create_asset(client, name="Cash", category="cash")
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=4.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="estimate",
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=aapl["id"],
        quantity=4.0,
        price=180.0,
        when="2027-01-12T15:00:00Z",
        source="estimate",
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=cash["id"],
        quantity=250.0,
        price=1.0,
        when="2027-01-12T15:00:00Z",
        source="estimate",
    )

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 3.912,
                    "price": 505.00,
                }
            ],
        ),
    )

    aapl_after = _asset_by_id(client, aapl["id"])
    cash_after = _asset_by_id(client, cash["id"])
    voo_after = _asset_by_id(client, voo["id"])
    assert aapl_after is not None
    assert aapl_after["quantity"] == pytest.approx(0.0, abs=QTY_EPS)
    assert aapl_after["current_value"] == pytest.approx(0.0, abs=QTY_EPS)
    assert cash_after is not None
    assert cash_after["quantity"] == pytest.approx(0.0, abs=QTY_EPS)
    assert cash_after["current_value"] == pytest.approx(0.0, abs=QTY_EPS)
    assert voo_after["quantity"] == pytest.approx(3.912, abs=QTY_EPS)

    dashboard = _get(client, "/api/v1/dashboard")
    assert dashboard["totalNetWorth"] == pytest.approx(3.912 * 505.00, abs=1e-4)


def test_activity_removing_only_estimate_zeros_asset(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-15T15:00:00Z",
        source="estimate",
    )

    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "source_label": "schwab-activity.csv",
            "transactions": [],
        },
    )

    remaining = [row for row in _list_tx(client) if row["asset_id"] == voo["id"]]
    assert remaining == []
    asset = _asset_by_id(client, voo["id"])
    assert asset is not None
    assert asset["quantity"] == pytest.approx(0.0, abs=QTY_EPS)
    assert asset["current_value"] == pytest.approx(0.0, abs=QTY_EPS)


def test_delete_omitted_manual_holding_does_not_go_negative(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    aapl_buy = _smart_buy(
        client,
        asset_name="Apple",
        symbol="AAPL",
        quantity=4.0,
        price_per_unit=100.0,
        date="2027-01-12T15:00:00Z",
    )
    _smart_buy(client, quantity=3.912, date="2027-01-10T15:00:00Z")
    _apply_statement(sessions, account["id"], _statement(account["id"]))

    deleted = client.delete(
        f"/api/v1/transactions/{aapl_buy['id']}", headers=DEBUG_AUTH
    )
    assert deleted.status_code == 204
    missing = client.get(f"/api/v1/transactions/{aapl_buy['id']}", headers=DEBUG_AUTH)
    assert missing.status_code == 404

    aapl = _asset_by_id(client, aapl_buy["asset_id"])
    if aapl is not None:
        assert aapl["quantity"] == pytest.approx(0.0, abs=QTY_EPS)
        assert aapl["current_value"] == pytest.approx(0.0, abs=1e-4)
    leftover = [
        row for row in _list_tx(client) if row["asset_id"] == aapl_buy["asset_id"]
    ]
    assert leftover == []


def test_symbol_change_of_omitted_holding_does_not_go_negative(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    aapl_buy = _smart_buy(
        client,
        asset_name="Apple",
        symbol="AAPL",
        quantity=4.0,
        price_per_unit=500.0,
        date="2027-01-12T15:00:00Z",
    )
    _smart_buy(client, quantity=3.912, date="2027-01-10T15:00:00Z")
    _apply_statement(sessions, account["id"], _statement(account["id"]))

    updated = client.put(
        f"/api/v1/transactions/{aapl_buy['id']}/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "stocks",
            "asset_name": "Microsoft",
            "symbol": "MSFT",
            "quantity": 4.0,
            "price_per_unit": 500.0,
            "account_name": "Schwab",
            "account_type": "brokerage",
            "date": "2027-01-12T15:00:00Z",
        },
    )
    assert updated.status_code == 200, updated.text
    aapl = _asset_by_id(client, aapl_buy["asset_id"])
    if aapl is not None:
        assert aapl["quantity"] == pytest.approx(0.0, abs=QTY_EPS)
        assert aapl["current_value"] == pytest.approx(0.0, abs=1e-4)


# --- Finding 2: corrected same-date statement ---


def test_corrected_same_date_statement_replaces_first(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _create_asset(client, name="Cash", category="cash")
    _smart_buy(client, quantity=4.0, date="2027-01-10T15:00:00Z")

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            source_label="first.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 4.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            source_label="corrected.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 5.0,
                    "price": 500.0,
                }
            ],
        ),
    )

    after = _list_tx(client)
    assert _qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(5.0, abs=QTY_EPS)
    voo = _asset_by_symbol(client, "VOO")
    assert voo["quantity"] == pytest.approx(5.0, abs=QTY_EPS)


# --- Finding 3: newer statement price ---


def test_newer_statement_price_updates_last_price(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-02-28",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 550.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert asset.last_price == pytest.approx(550.0)
        assert asset.current_value == pytest.approx(1100.0)
    finally:
        session.close()
    listed = _asset_by_id(client, created["asset_id"])
    assert listed["current_value"] == pytest.approx(1100.0)


# --- Finding 4: last_price backwards or lost ---


def test_backdated_buy_with_empty_last_price_keeps_newer_trade_price(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=600.0,
        when="2027-01-20T15:00:00Z",
        source="manual",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        asset.last_price = None
        asset.last_price_at = None
        session.commit()
    finally:
        session.close()

    created = client.post(
        "/api/v1/transactions",
        headers=DEBUG_AUTH,
        json={
            "asset_id": voo["id"],
            "account_id": account["id"],
            "transaction_type": "buy",
            "quantity": 1.0,
            "price_per_unit": 400.0,
            "date": "2026-01-20T15:00:00Z",
        },
    )
    assert created.status_code == 201, created.text

    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        assert asset.quantity == pytest.approx(3.0)
        assert asset.last_price == pytest.approx(600.0)
        assert asset.current_value == pytest.approx(1800.0)
    finally:
        session.close()


def test_delete_only_manual_row_keeps_live_last_price(review_http, monkeypatch):
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 2, 15, 0, tzinfo=timezone.utc))
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-20T15:00:00Z",
    )

    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return 600.0 if symbol.upper() == "VOO" else None

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price",
        fake_stock,
    )
    refreshed = client.post("/api/v1/prices/refresh", headers=DEBUG_AUTH)
    assert refreshed.status_code == 200, refreshed.text

    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert asset.last_price == pytest.approx(600.0)
    finally:
        session.close()

    _apply_statement(
        sessions,
        created["account_id"],
        _statement(
            created["account_id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    deleted = client.delete(f"/api/v1/transactions/{created['id']}", headers=DEBUG_AUTH)
    assert deleted.status_code == 204

    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.symbol == "VOO").one()
        assert asset.quantity == pytest.approx(2.0, abs=QTY_EPS)
        assert asset.last_price == pytest.approx(600.0)
        assert asset.current_value == pytest.approx(1200.0)
    finally:
        session.close()


# --- Finding 5: duplicate position lines ---


def test_duplicate_statement_lines_are_summed(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _create_asset(client, name="Cash", category="cash")
    result = _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                },
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 3.0,
                    "price": 510.0,
                },
                {
                    "symbol": None,
                    "name": "Cash",
                    "category": "cash",
                    "quantity": 10.0,
                    "price": 1.0,
                },
                {
                    "symbol": None,
                    "name": "Cash",
                    "category": "cash",
                    "quantity": 5.0,
                    "price": 1.0,
                },
            ],
        ),
    )
    after = _list_tx(client)
    assert _qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(5.0, abs=QTY_EPS)
    assert _qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, category="cash"
    ) == pytest.approx(15.0, abs=QTY_EPS)
    assert result.warnings
    voo = _asset_by_symbol(client, "VOO")
    assert voo["quantity"] == pytest.approx(5.0, abs=QTY_EPS)


# --- Mutation gaps ---


def test_utc_calendar_date_and_datetime_convert_offsets(review_http):
    client, sessions = review_http
    _prime_user(client)
    offset = timezone(timedelta(hours=-5))
    local = datetime(2027, 1, 31, 20, 0, tzinfo=offset)
    assert utc_calendar_date(local) == date(2027, 2, 1)
    converted = utc_datetime(local)
    assert converted == datetime(2027, 2, 1, 1, 0, tzinfo=timezone.utc)
    assert as_of_timestamp("2027-01-31") == datetime(
        2027, 1, 31, 23, 59, 59, tzinfo=timezone.utc
    )
    assert utc_datetime("2027-01-31") == datetime(
        2027, 1, 31, 23, 59, 59, tzinfo=timezone.utc
    )

    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when=converted,
        source="manual",
    )
    session = sessions()
    try:
        positions = account_positions(session, account["id"], as_of="2027-01-31")
        assert positions == []
        later = account_positions(session, account["id"], as_of="2027-02-01")
        assert later[0].quantity == pytest.approx(1.0)
    finally:
        session.close()


def test_as_of_cutoff_and_statement_date_estimates_are_inclusive(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    on_day = _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-31T15:00:00Z",
        source="estimate",
    )
    session = sessions()
    try:
        positions = account_positions(session, account["id"], as_of="2027-01-31")
        assert positions[0].quantity == pytest.approx(1.0)
    finally:
        session.close()

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    ids = {row["id"] for row in _list_tx(client)}
    assert on_day.id not in ids


def test_activity_range_start_is_inclusive_and_replays_checkpoint(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=500.0,
        when="2027-01-05T15:00:00Z",
        source="manual",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-08",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    kept_before = _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-09T15:00:00Z",
        source="estimate",
    )
    start_row = _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="estimate",
    )
    before_ids = {row["id"] for row in _list_tx(client)}
    assert start_row.id in before_ids
    assert kept_before.id in before_ids

    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "source_label": "activity.csv",
            "transactions": [
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 1.0,
                    "price_per_unit": 500.0,
                    "date": "2027-01-12T15:00:00Z",
                    "external_id": "act-start",
                }
            ],
        },
    )
    ids = {row["id"] for row in _list_tx(client)}
    assert start_row.id not in ids
    assert kept_before.id in ids
    after = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of="2027-01-08",
        symbol="VOO",
    )
    assert after == pytest.approx(2.0, abs=QTY_EPS)
    voo_asset = _asset_by_symbol(client, "VOO")
    # manual 2 + kept estimate 1 + imported 1; the start-date estimate is gone
    assert voo_asset["quantity"] == pytest.approx(4.0, abs=QTY_EPS)


def test_sells_reduce_account_position(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _smart_buy(client, quantity=5.0, date="2027-01-08T15:00:00Z")
    sold = client.post(
        "/api/v1/transactions/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "sell",
            "category": "stocks",
            "asset_name": "Vanguard S&P 500 ETF",
            "symbol": "VOO",
            "quantity": 2.0,
            "price_per_unit": 500.0,
            "account_name": "Schwab",
            "account_type": "brokerage",
            "date": "2027-01-09T15:00:00Z",
        },
    )
    assert sold.status_code == 201, sold.text
    session = sessions()
    try:
        positions = account_positions(session, account["id"])
        voo = next(pos for pos in positions if pos.symbol == "VOO")
        assert voo.quantity == pytest.approx(3.0)
    finally:
        session.close()


def test_estimate_delete_supersedes_occurrence(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    estimate = _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-11T15:00:00Z",
        source="estimate",
    )
    session = sessions()
    try:
        buy = RecurringBuy(
            id=str(uuid.uuid4()),
            user_id=user.id,
            account_id=account["id"],
            kind="buy",
            asset_name="Vanguard S&P 500 ETF",
            symbol="VOO",
            category="stocks",
            amount=500.0,
            frequency="weekly",
            start_date=date(2027, 1, 4),
            status="active",
        )
        session.add(buy)
        session.flush()
        occurrence = RecurringBuyOccurrence(
            id=str(uuid.uuid4()),
            recurring_buy_id=buy.id,
            scheduled_for=date(2027, 1, 11),
            status="estimated",
            quantity=1.0,
            price=500.0,
            transaction_id=estimate.id,
        )
        session.add(occurrence)
        session.commit()
        occurrence_id = occurrence.id
    finally:
        session.close()

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 0.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        row = (
            session.query(RecurringBuyOccurrence)
            .filter(RecurringBuyOccurrence.id == occurrence_id)
            .one()
        )
        assert row.status == "superseded"
        assert row.transaction_id is None
    finally:
        session.close()


def test_reconcile_matches_category_name_and_owner(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    stocks = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    retirement = _create_asset(
        client,
        name="Vanguard S&P 500 ETF 401k",
        category="retirement",
        symbol="VOO",
    )
    cash_a = _create_asset(client, name="Cash", category="cash")
    cash_b = _create_asset(client, name="Brokerage Cash", category="cash")
    session = sessions()
    try:
        other = User(firebase_id="other-user")
        session.add(other)
        session.flush()
        foreign = Asset(
            id=str(uuid.uuid4()),
            user_id=other.id,
            name="Vanguard S&P 500 ETF",
            symbol="VOO",
            category="stocks",
            quantity=9.0,
            current_value=4500.0,
        )
        session.add(foreign)
        session.commit()
        foreign_id = foreign.id
    finally:
        session.close()

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.5,
                    "price": 500.0,
                },
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF 401k",
                    "category": "retirement",
                    "quantity": 2.5,
                    "price": 500.0,
                },
                {
                    "symbol": None,
                    "name": "Cash",
                    "category": "cash",
                    "quantity": 10.0,
                    "price": 1.0,
                },
                {
                    "symbol": None,
                    "name": "Brokerage Cash",
                    "category": "cash",
                    "quantity": 7.0,
                    "price": 1.0,
                },
            ],
        ),
    )
    assert _asset_by_id(client, stocks["id"])["quantity"] == pytest.approx(1.5)
    assert _asset_by_id(client, retirement["id"])["quantity"] == pytest.approx(2.5)
    assert _asset_by_id(client, cash_a["id"])["quantity"] == pytest.approx(10.0)
    assert _asset_by_id(client, cash_b["id"])["quantity"] == pytest.approx(7.0)
    session = sessions()
    try:
        foreign = session.query(Asset).filter(Asset.id == foreign_id).one()
        assert foreign.quantity == pytest.approx(9.0)
        owned = (
            session.query(Asset)
            .filter(Asset.user_id == user.id, Asset.symbol == "VOO")
            .all()
        )
        assert {row.category for row in owned} == {"stocks", "retirement"}
    finally:
        session.close()


def test_plain_create_and_update_hooks_keep_statement_position(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _create_asset(client, name="Cash", category="cash")
    _apply_statement(sessions, account["id"], _statement(account["id"]))

    created = _plain_create(
        client,
        asset_id=voo["id"],
        account_id=account["id"],
        quantity=0.5,
        date="2027-01-10T12:00:00Z",
    )
    after_create = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    )
    assert after_create == pytest.approx(3.912, abs=QTY_EPS)

    updated = client.put(
        f"/api/v1/transactions/{created['id']}",
        headers=DEBUG_AUTH,
        json={"quantity": 0.8, "date": "2027-02-05T12:00:00Z"},
    )
    assert updated.status_code == 200, updated.text
    after_update = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    )
    assert after_update == pytest.approx(3.912, abs=QTY_EPS)

    moved_back = client.put(
        f"/api/v1/transactions/{created['id']}",
        headers=DEBUG_AUTH,
        json={"date": "2027-01-09T12:00:00Z"},
    )
    assert moved_back.status_code == 200, moved_back.text
    after_back = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    )
    assert after_back == pytest.approx(3.912, abs=QTY_EPS)


def test_checkpoint_coverage_includes_statement_date(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _create_asset(client, name="Cash", category="cash")
    _apply_statement(sessions, account["id"], _statement(account["id"]))
    created = _plain_create(
        client,
        asset_id=voo["id"],
        account_id=account["id"],
        quantity=0.25,
        date="2027-01-31T12:00:00Z",
    )
    assert created["id"]
    after = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    )
    assert after == pytest.approx(3.912, abs=QTY_EPS)


def test_hook_uses_earliest_date_and_user_scope(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _create_asset(client, name="Cash", category="cash")
    _smart_buy(client, quantity=3.912, date="2027-02-10T15:00:00Z")
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-31",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 3.912,
                    "price": 505.0,
                }
            ],
        ),
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-02-28",
            source_label="feb.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 4.5,
                    "price": 510.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        db_user = session.query(User).filter(User.id == user.id).one()
        on_manual_write(
            session,
            db_user,
            [account["id"]],
            [_utc("2027-01-15T15:00:00Z"), _utc("2027-03-01T15:00:00Z")],
        )
        session.commit()
    finally:
        session.close()
    after = _list_tx(client)
    assert _qty_as_of(
        after, account_id=account["id"], as_of="2027-01-31", symbol="VOO"
    ) == pytest.approx(3.912, abs=QTY_EPS)
    assert _qty_as_of(
        after, account_id=account["id"], as_of="2027-02-28", symbol="VOO"
    ) == pytest.approx(4.5, abs=QTY_EPS)

    session = sessions()
    try:
        stranger = User(firebase_id="stranger")
        session.add(stranger)
        session.commit()
        session.refresh(stranger)
        on_manual_write(
            session,
            stranger,
            [account["id"]],
            [_utc("2027-01-15T15:00:00Z")],
        )
        session.commit()
        adjustments = (
            session.query(Transaction)
            .filter(
                Transaction.account_id == account["id"],
                Transaction.source == "adjustment",
            )
            .count()
        )
        assert adjustments >= 1
        position = _qty_as_of(
            _list_tx(client),
            account_id=account["id"],
            as_of="2027-01-31",
            symbol="VOO",
        )
        assert position == pytest.approx(3.912, abs=QTY_EPS)
        owned = session.query(Asset).filter(Asset.id == voo["id"]).one()
        assert owned.user_id == user.id
        assert owned.quantity == pytest.approx(4.5, abs=QTY_EPS)
    finally:
        session.close()


def test_partial_replay_keeps_earlier_adjustments(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _create_asset(client, name="Cash", category="cash")
    _apply_statement(sessions, account["id"], _statement(account["id"]))
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-02-28",
            source_label="feb.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 4.5,
                    "price": 510.0,
                },
                {
                    "symbol": None,
                    "name": "Cash",
                    "category": "cash",
                    "quantity": 50.0,
                    "price": 1.0,
                },
            ],
        ),
    )
    jan_adjustments = [
        row
        for row in _list_tx(client)
        if row["source"] == "adjustment" and row["date"].startswith("2027-01-31")
    ]
    assert jan_adjustments
    _smart_buy(client, quantity=0.2, date="2027-02-10T12:00:00Z")
    after = _list_tx(client)
    still_jan = [
        row
        for row in after
        if row["source"] == "adjustment" and row["date"].startswith("2027-01-31")
    ]
    assert {row["id"] for row in still_jan} == {row["id"] for row in jan_adjustments}
    assert _qty_as_of(
        after, account_id=account["id"], as_of="2027-01-31", symbol="VOO"
    ) == pytest.approx(3.912, abs=QTY_EPS)
    assert _qty_as_of(
        after, account_id=account["id"], as_of="2027-02-28", symbol="VOO"
    ) == pytest.approx(4.5, abs=QTY_EPS)
    imports = [row for row in after if row["source"] == "import"]
    assert imports == []


def test_replay_from_checkpoint_date_rebuilds_that_checkpoint(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _create_asset(client, name="Cash", category="cash")
    _apply_statement(sessions, account["id"], _statement(account["id"]))
    session = sessions()
    try:
        db_user = session.query(User).filter(User.id == user.id).one()
        on_manual_write(
            session,
            db_user,
            [account["id"]],
            [date(2027, 1, 31)],
        )
        session.commit()
        count = (
            session.query(Transaction)
            .filter(
                Transaction.account_id == account["id"],
                Transaction.source == "adjustment",
            )
            .count()
        )
        assert count >= 1
    finally:
        session.close()


def test_content_hash_and_external_id_dedup(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    payload = _statement(
        account["id"],
        transactions=[
            {
                "symbol": "VOO",
                "name": "Vanguard S&P 500 ETF",
                "category": "stocks",
                "transaction_type": "buy",
                "quantity": 1.0,
                "price_per_unit": 500.0,
                "date": "2027-01-16T15:00:00Z",
                "external_id": "stmt-1",
            }
        ],
    )
    first = _apply_statement(sessions, account["id"], payload)
    second = _apply_statement(sessions, account["id"], payload)
    assert first.import_id == second.import_id
    session = sessions()
    try:
        imports = (
            session.query(AccountImport)
            .filter(AccountImport.account_id == account["id"])
            .count()
        )
        assert imports == 1
        imported = (
            session.query(Transaction)
            .filter(
                Transaction.account_id == account["id"],
                Transaction.source == "import",
            )
            .count()
        )
        assert imported == 1
    finally:
        session.close()

    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "source_label": "activity.csv",
            "transactions": [
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 0.25,
                    "price_per_unit": 501.0,
                    "date": "2027-01-16T15:00:00Z",
                    "external_id": "stmt-1",
                }
            ],
        },
    )
    imported_after = [row for row in _list_tx(client) if row["source"] == "import"]
    assert len(imported_after) == 1


def test_activity_import_is_not_a_checkpoint(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _smart_buy(client, quantity=1.0, date="2027-01-08T15:00:00Z")
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-01",
            "as_of": "2027-01-31",
            "source_label": "activity.csv",
            "positions": [
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 9.0,
                    "price": 500.0,
                }
            ],
            "transactions": [],
        },
    )
    after = _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of="2027-01-31",
        symbol="VOO",
    )
    assert after == pytest.approx(1.0, abs=QTY_EPS)


def test_adjustment_uses_statement_price_and_skips_zero_delta(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _smart_buy(client, quantity=3.912, date="2027-01-10T15:00:00Z")
    aapl = _create_asset(client, name="Apple", category="stocks", symbol="AAPL")
    user = _user(sessions)
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=aapl["id"],
        quantity=4.0,
        price=180.0,
        when="2027-01-12T15:00:00Z",
        source="manual",
    )
    _apply_statement(sessions, account["id"], _statement(account["id"]))
    rows = _list_tx(client)
    voo_adjustments = [
        row
        for row in rows
        if row["source"] == "adjustment" and row["asset_id"] == voo["id"]
    ]
    assert voo_adjustments == []
    aapl_adjustments = [
        row
        for row in rows
        if row["source"] == "adjustment" and row["asset_id"] == aapl["id"]
    ]
    assert len(aapl_adjustments) == 1
    fetched = client.get(
        f"/api/v1/transactions/{aapl_adjustments[0]['id']}", headers=DEBUG_AUTH
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["price_per_unit"] == pytest.approx(180.0)
    cash_adjustments = [
        row
        for row in rows
        if row["source"] == "adjustment" and row["asset"]["category"] == "cash"
    ]
    assert cash_adjustments
    cash_fetched = client.get(
        f"/api/v1/transactions/{cash_adjustments[0]['id']}", headers=DEBUG_AUTH
    )
    assert cash_fetched.json()["price_per_unit"] == pytest.approx(1.0)


def test_statement_price_fills_empty_last_price_at_as_of(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="manual",
        update_asset=True,
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        asset.last_price = None
        asset.last_price_at = None
        session.commit()
    finally:
        session.close()

    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 505.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        assert asset.last_price == pytest.approx(505.0)
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == datetime(
            2027, 1, 31, 23, 59, 59, tzinfo=timezone.utc
        )
        assert asset.current_value == pytest.approx(1010.0)
    finally:
        session.close()


def test_equal_timestamp_updates_last_price_and_refresh_stamps_time(
    review_http, monkeypatch
):
    client, sessions = review_http
    _prime_user(client)
    created = _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    second = _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=520.0,
        date="2027-01-10T15:00:00Z",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert asset.last_price == pytest.approx(520.0)
    finally:
        session.close()

    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return 530.0 if symbol.upper() == "VOO" else None

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price",
        fake_stock,
    )
    before = datetime.now(timezone.utc)
    refreshed = client.post("/api/v1/prices/refresh", headers=DEBUG_AUTH)
    assert refreshed.status_code == 200, refreshed.text
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == second["asset_id"]).one()
        assert asset.last_price == pytest.approx(530.0)
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) >= before - timedelta(seconds=5)
        assert asset.current_value == pytest.approx(2.0 * 530.0)
    finally:
        session.close()


def test_backdated_write_does_not_overwrite_newer_last_price(review_http):
    client, sessions = review_http
    _prime_user(client)
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=600.0,
        date="2027-01-20T15:00:00Z",
    )
    _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=400.0,
        date="2026-01-20T15:00:00Z",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert asset.last_price == pytest.approx(600.0)
        assert asset.current_value == pytest.approx(1800.0)
    finally:
        session.close()


def test_smart_name_match_is_category_aware_and_priced_at_trade(review_http):
    client, sessions = review_http
    _prime_user(client)
    cash = client.post(
        "/api/v1/transactions/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "cash",
            "asset_name": "Wallet",
            "quantity": 10.0,
            "price_per_unit": 1.0,
            "account_name": "Bank",
            "account_type": "bank",
            "date": "2027-01-10T15:00:00Z",
        },
    )
    assert cash.status_code == 201, cash.text
    estate = client.post(
        "/api/v1/transactions/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "realEstate",
            "asset_name": "Wallet",
            "quantity": 1.0,
            "price_per_unit": 100.0,
            "account_name": "Home",
            "account_type": "other",
            "date": "2027-01-11T15:00:00Z",
        },
    )
    assert estate.status_code == 201, estate.text
    assert cash.json()["asset_id"] != estate.json()["asset_id"]

    created = _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=500.0,
        date="2027-01-12T15:00:00Z",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == _utc("2027-01-12T15:00:00Z")
    finally:
        session.close()

    updated = client.put(
        f"/api/v1/transactions/{created['id']}/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "stocks",
            "asset_name": "Vanguard S&P 500 ETF",
            "symbol": "VOO",
            "quantity": 1.0,
            "price_per_unit": 515.0,
            "account_name": "Schwab",
            "account_type": "brokerage",
            "date": "2027-01-18T15:00:00Z",
        },
    )
    assert updated.status_code == 200, updated.text
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert asset.last_price == pytest.approx(515.0)
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == _utc("2027-01-18T15:00:00Z")
    finally:
        session.close()


def test_smart_update_rebuilds_old_and_new_accounts(review_http):
    client, sessions = review_http
    _prime_user(client)
    schwab = _create_account(client, name="Schwab")
    other = _create_account(client, name="Robinhood")
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _create_asset(client, name="Cash", category="cash")
    _apply_statement(sessions, schwab["id"], _statement(schwab["id"]))
    _apply_statement(
        sessions,
        other["id"],
        _statement(
            other["id"],
            source_label="rh.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    created = _smart_buy(
        client,
        quantity=0.3,
        date="2027-01-09T12:00:00Z",
        account_name="Schwab",
    )
    moved = client.put(
        f"/api/v1/transactions/{created['id']}/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "stocks",
            "asset_name": "Vanguard S&P 500 ETF",
            "symbol": "VOO",
            "quantity": 0.3,
            "price_per_unit": 500.0,
            "account_name": "Robinhood",
            "account_type": "brokerage",
            "date": "2027-01-09T12:00:00Z",
        },
    )
    assert moved.status_code == 200, moved.text
    after = _list_tx(client)
    assert _qty_as_of(
        after, account_id=schwab["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(3.912, abs=QTY_EPS)
    assert _qty_as_of(
        after, account_id=other["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(1.0, abs=QTY_EPS)


def test_plain_write_stamps_last_price_at_trade_date(review_http, monkeypatch):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _pin_clock(monkeypatch, datetime(2027, 2, 2, 15, 0, tzinfo=timezone.utc))
    created = _plain_create(
        client,
        asset_id=voo["id"],
        account_id=account["id"],
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == _utc("2027-01-10T15:00:00Z")
    finally:
        session.close()
    newer = _plain_create(
        client,
        asset_id=voo["id"],
        account_id=account["id"],
        price_per_unit=600.0,
        date="2027-01-20T15:00:00Z",
    )
    backdated = _plain_create(
        client,
        asset_id=voo["id"],
        account_id=account["id"],
        price_per_unit=400.0,
        date="2027-01-12T15:00:00Z",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        assert asset.last_price == pytest.approx(600.0)
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == _utc("2027-01-20T15:00:00Z")
    finally:
        session.close()
    assert newer["id"]
    assert backdated["id"]

    updated = client.put(
        f"/api/v1/transactions/{newer['id']}",
        headers=DEBUG_AUTH,
        json={"price_per_unit": 525.0, "date": "2027-01-22T15:00:00Z"},
    )
    assert updated.status_code == 200, updated.text
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        assert asset.last_price == pytest.approx(525.0)
        stamped = asset.last_price_at
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        assert stamped.astimezone(timezone.utc) == _utc("2027-01-22T15:00:00Z")
    finally:
        session.close()
    assert created["id"]


def test_reversal_revalues_remaining_quantity(review_http):
    client, sessions = review_http
    _prime_user(client)
    first = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    second = _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=520.0,
        date="2027-01-12T15:00:00Z",
    )
    deleted = client.delete(f"/api/v1/transactions/{second['id']}", headers=DEBUG_AUTH)
    assert deleted.status_code == 204
    asset = _asset_by_id(client, first["asset_id"])
    assert asset["quantity"] == pytest.approx(2.0)
    assert asset["current_value"] == pytest.approx(
        2.0 * asset_last_price(sessions, first["asset_id"])
    )


def asset_last_price(session_factory, asset_id: str) -> float:
    session = session_factory()
    try:
        asset = session.query(Asset).filter(Asset.id == asset_id).one()
        if asset.last_price is not None:
            return asset.last_price
        return 500.0
    finally:
        session.close()


def test_recompute_falls_back_to_ledger_price_when_last_price_empty(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=480.0,
        when="2027-01-10T15:00:00Z",
        source="manual",
    )
    session = sessions()
    try:
        asset = session.query(Asset).filter(Asset.id == voo["id"]).one()
        asset.last_price = None
        asset.last_price_at = None
        asset.current_value = 0.0
        session.commit()
    finally:
        session.close()
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-01",
            "as_of": "2027-01-31",
            "source_label": "activity.csv",
            "transactions": [],
        },
    )
    asset = _asset_by_id(client, voo["id"])
    assert asset["quantity"] == pytest.approx(2.0)
    assert asset["current_value"] == pytest.approx(960.0)


def test_estimate_utc_offset_on_statement_date_is_removed(review_http):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    session = sessions()
    try:
        if session.bind.dialect.name == "postgresql":
            session.execute(text("SET TIME ZONE 'America/New_York'"))
            session.commit()
    finally:
        session.close()
    # Insert offset text directly so SQLite keeps the offset instead of
    # dropping it to a naive wall-clock value.
    removed_id = str(uuid.uuid4())
    kept_id = str(uuid.uuid4())
    session = sessions()
    try:
        session.execute(
            text(
                """
                INSERT INTO transactions (
                    id, user_id, asset_id, account_id, transaction_type,
                    quantity, price_per_unit, date, source
                ) VALUES
                (:removed_id, :user_id, :asset_id, :account_id, 'buy',
                 1.0, 500.0, :removed_at, 'estimate'),
                (:kept_id, :user_id, :asset_id, :account_id, 'buy',
                 1.0, 500.0, :kept_at, 'estimate')
                """
            ),
            {
                "removed_id": removed_id,
                "kept_id": kept_id,
                "user_id": user.id,
                "asset_id": voo["id"],
                "account_id": account["id"],
                # 2027-02-01 02:00+05:00 is 2027-01-31 21:00 UTC.
                "removed_at": "2027-02-01 02:00:00+05:00",
                # 2027-01-31 22:00-05:00 is 2027-02-01 03:00 UTC.
                "kept_at": "2027-01-31 22:00:00-05:00",
            },
        )
        session.commit()
    finally:
        session.close()
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    ids = {row["id"] for row in _list_tx(client)}
    assert kept_id in ids
    assert removed_id not in ids


def _asset_with_balance(
    client: TestClient,
    *,
    name: str,
    category: str,
    quantity: float,
    current_value: float,
    symbol: str | None = None,
) -> dict:
    response = client.post(
        "/api/v1/assets",
        headers=DEBUG_AUTH,
        json={
            "name": name,
            "symbol": symbol,
            "category": category,
            "quantity": quantity,
            "current_value": current_value,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_manual_write_does_not_zero_assets_without_transactions(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    house = _asset_with_balance(
        client,
        name="House",
        category="realEstate",
        quantity=1.0,
        current_value=500_000.0,
    )
    savings = _asset_with_balance(
        client,
        name="Savings",
        category="cash",
        quantity=2000.0,
        current_value=2000.0,
    )
    _smart_buy(client, quantity=1.0, price_per_unit=500.0, date="2027-01-10T15:00:00Z")
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    before = _get(client, "/api/v1/dashboard")["totalNetWorth"]
    assert before == pytest.approx(502_500.0)
    _smart_buy(client, quantity=0.1, price_per_unit=500.0, date="2027-01-12T15:00:00Z")
    house_after = _asset_by_id(client, house["id"])
    savings_after = _asset_by_id(client, savings["id"])
    assert house_after["quantity"] == pytest.approx(1.0)
    assert house_after["current_value"] == pytest.approx(500_000.0)
    assert savings_after["quantity"] == pytest.approx(2000.0)
    assert savings_after["current_value"] == pytest.approx(2000.0)
    after = _get(client, "/api/v1/dashboard")["totalNetWorth"]
    assert after == pytest.approx(502_500.0)


def test_statement_line_without_price_keeps_existing_value(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-02-15",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                }
            ],
        ),
    )
    asset = _asset_by_id(client, created["asset_id"])
    assert asset["last_price"] == pytest.approx(500.0)
    assert asset["current_value"] == pytest.approx(1000.0)
    session = sessions()
    try:
        row = session.query(Asset).filter(Asset.id == created["asset_id"]).one()
        assert row.last_price == pytest.approx(500.0)
        assert row.current_value == pytest.approx(1000.0)
    finally:
        session.close()


def test_same_day_statement_does_not_overwrite_live_quote(review_http, monkeypatch):
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 2, 16, 0, tzinfo=timezone.utc))
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-20T15:00:00Z",
    )

    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return 600.0 if symbol.upper() == "VOO" else None

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price",
        fake_stock,
    )
    refreshed = client.post("/api/v1/prices/refresh", headers=DEBUG_AUTH)
    assert refreshed.status_code == 200, refreshed.text
    _apply_statement(
        sessions,
        created["account_id"],
        _statement(
            created["account_id"],
            as_of="2027-02-02",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 550.0,
                }
            ],
        ),
    )
    asset = _asset_by_id(client, created["asset_id"])
    assert asset["last_price"] == pytest.approx(600.0)
    assert asset["current_value"] == pytest.approx(1200.0)


def test_older_statement_does_not_overwrite_newer_price(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-02-28",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 600.0,
                }
            ],
        ),
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-31",
            source_label="older.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 400.0,
                }
            ],
        ),
    )
    asset = _asset_by_id(client, created["asset_id"])
    assert asset["last_price"] == pytest.approx(600.0)
    assert asset["current_value"] == pytest.approx(1200.0)


def test_corrected_same_date_statement_updates_price(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    created = _smart_buy(
        client,
        quantity=2.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            source_label="first.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            source_label="corrected.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 525.0,
                }
            ],
        ),
    )
    asset = _asset_by_id(client, created["asset_id"])
    assert asset["last_price"] == pytest.approx(525.0)


def test_absent_cash_is_zeroed(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    cash = _create_asset(client, name="Cash", category="cash")
    _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    user = _user(sessions)
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=cash["id"],
        quantity=100.0,
        price=1.0,
        when="2027-01-11T15:00:00Z",
        source="manual",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    assert _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        category="cash",
    ) == pytest.approx(0.0, abs=QTY_EPS)
    assert _asset_by_id(client, cash["id"])["quantity"] == pytest.approx(
        0.0, abs=QTY_EPS
    )


def test_activity_import_of_new_holding_sets_asset_quantity(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-01",
            "as_of": "2027-01-31",
            "source_label": "activity.csv",
            "transactions": [
                {
                    "symbol": "AAPL",
                    "name": "Apple",
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 3.0,
                    "price_per_unit": 180.0,
                    "date": "2027-01-16T15:00:00Z",
                    "external_id": "new-holding",
                }
            ],
        },
    )
    apple = _asset_by_symbol(client, "AAPL")
    assert apple["quantity"] == pytest.approx(3.0)
    assert apple["current_value"] == pytest.approx(540.0)


def test_cash_line_does_not_match_real_estate_of_the_same_name(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    home = _create_asset(client, name="Cash", category="realEstate")
    cash = _create_asset(client, name="Cash", category="cash")
    session = sessions()
    try:
        row = session.query(Asset).filter(Asset.id == home["id"]).one()
        row.quantity = 1.0
        row.current_value = 250_000.0
        session.commit()
    finally:
        session.close()
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": None,
                    "name": "Cash",
                    "category": "cash",
                    "quantity": 40.0,
                    "price": 1.0,
                }
            ],
        ),
    )
    assert _asset_by_id(client, cash["id"])["quantity"] == pytest.approx(40.0)
    home_after = _asset_by_id(client, home["id"])
    assert home_after["quantity"] == pytest.approx(1.0)
    assert home_after["current_value"] == pytest.approx(250_000.0)
    assert home_after["category"] == "realEstate"


def test_name_match_requires_category(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    stocks = _create_asset(
        client, name="Shared Holding", category="stocks", symbol="SHR"
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": None,
                    "name": "Shared Holding",
                    "category": "retirement",
                    "quantity": 2.0,
                    "price": 10.0,
                }
            ],
        ),
    )
    assert _asset_by_id(client, stocks["id"])["quantity"] == pytest.approx(0.0)
    retirement = [
        row
        for row in _get(client, "/api/v1/assets")
        if row["name"] == "Shared Holding" and row["category"] == "retirement"
    ]
    assert len(retirement) == 1
    assert retirement[0]["id"] != stocks["id"]
    assert retirement[0]["quantity"] == pytest.approx(2.0)


def test_activity_inside_checkpoint_range_rebuilds_that_checkpoint(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _smart_buy(client, quantity=2.0, date="2027-01-05T15:00:00Z")
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-15",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "source_label": "activity.csv",
            "transactions": [
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 1.0,
                    "price_per_unit": 500.0,
                    "date": "2027-01-12T15:00:00Z",
                    "external_id": "inside-checkpoint",
                }
            ],
        },
    )
    assert _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of="2027-01-15",
        symbol="VOO",
    ) == pytest.approx(2.0, abs=QTY_EPS)


def test_full_replay_rebuilds_earlier_checkpoint_and_drops_stale_adjustments(
    review_http,
):
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    _smart_buy(client, quantity=1.0, date="2027-01-05T15:00:00Z")
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-15",
            source_label="jan15.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            as_of="2027-01-31",
            source_label="jan31.pdf",
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        db_user = session.query(User).filter(User.id == user.id).one()
        account_row = session.query(Account).filter(Account.id == account["id"]).one()
        from app.services.reconcile import replay_checkpoints

        replay_checkpoints(session, db_user, account_row)
        session.commit()
        adjustments = (
            session.query(Transaction)
            .filter(
                Transaction.account_id == account["id"],
                Transaction.source == "adjustment",
            )
            .all()
        )
        dates = sorted({utc_calendar_date(row.date).isoformat() for row in adjustments})
        assert dates == []
    finally:
        session.close()
    assert _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of="2027-01-15",
        symbol="VOO",
    ) == pytest.approx(1.0, abs=QTY_EPS)


def test_smart_update_past_checkpoint_rebuilds_position(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    created = _smart_buy(client, quantity=1.0, date="2027-02-10T15:00:00Z")
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    updated = client.put(
        f"/api/v1/transactions/{created['id']}/smart",
        headers=DEBUG_AUTH,
        json={
            "transaction_type": "buy",
            "category": "stocks",
            "asset_name": "Vanguard S&P 500 ETF",
            "symbol": "VOO",
            "quantity": 1.0,
            "price_per_unit": 500.0,
            "account_name": "Schwab",
            "account_type": "brokerage",
            "date": "2027-01-10T15:00:00Z",
        },
    )
    assert updated.status_code == 200, updated.text
    assert _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    ) == pytest.approx(1.0, abs=QTY_EPS)


def test_delete_before_checkpoint_keeps_prior_net_worth_snapshots(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _create_asset(client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO")
    first = _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=500.0,
        date="2027-01-10T15:00:00Z",
    )
    _smart_buy(
        client,
        quantity=1.0,
        price_per_unit=500.0,
        date="2027-01-12T15:00:00Z",
    )
    _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 500.0,
                }
            ],
        ),
    )
    session = sessions()
    try:
        before = {
            snap.date: snap.value for snap in session.query(NetWorthSnapshot).all()
        }
    finally:
        session.close()
    deleted = client.delete(f"/api/v1/transactions/{first['id']}", headers=DEBUG_AUTH)
    assert deleted.status_code == 204
    assert _qty_as_of(
        _list_tx(client),
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    ) == pytest.approx(2.0, abs=QTY_EPS)
    session = sessions()
    try:
        after = {
            snap.date: snap.value for snap in session.query(NetWorthSnapshot).all()
        }
    finally:
        session.close()
    for when, value in before.items():
        assert after[when] == pytest.approx(value)


def test_duplicate_warning_includes_category_and_is_not_repeated(review_http):
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    result = _apply_statement(
        sessions,
        account["id"],
        _statement(
            account["id"],
            positions=[
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 1.0,
                    "price": 500.0,
                },
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "quantity": 2.0,
                    "price": 510.0,
                },
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF 401k",
                    "category": "retirement",
                    "quantity": 1.0,
                    "price": 500.0,
                },
            ],
        ),
    )
    assert result.warnings == ["summed 2 statement lines for VOO"]
    stocks = _asset_by_symbol(client, "VOO", "stocks")
    assert stocks["quantity"] == pytest.approx(3.0)
    assert stocks["last_price"] == pytest.approx(510.0)
