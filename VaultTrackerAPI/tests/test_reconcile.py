"""
S3 reconcile engine: per-account positions, checkpoint replay, date coverage,
last price, category-aware matching, manual-write hooks, and source on
transaction responses.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.database as db
from app.database import Base, get_db
from app.dependencies import get_current_user
from app.main import app
from app.migrations import apply_migrations
from app.models.account import Account
from app.models.asset import Asset
from app.models.transaction import Transaction
from app.models.user import User

JAN_DATES = (
    "2027-01-04T15:00:00Z",
    "2027-01-11T15:00:00Z",
    "2027-01-18T15:00:00Z",
    "2027-01-25T15:00:00Z",
)
FEB_1 = "2027-02-01T15:00:00Z"
STATEMENT_AS_OF = "2027-01-31"
STATEMENT_VOO = 3.912
STATEMENT_CASH = 120.40
STATEMENT_VOO_PRICE = 505.00
QTY_EPS = 1e-6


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


@pytest.fixture(params=["sqlite", "postgres"])
def reconcile_backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Run the locked reconcile tests on SQLite and, when configured, Postgres."""
    if request.param == "sqlite":
        yield
        return

    url = _postgres_url()
    if url is None:
        pytest.skip("VT_S1_POSTGRES_URL is not set")
    bootstrap = create_engine(url)
    with bootstrap.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS s3_reconcile CASCADE"))
        conn.execute(text("CREATE SCHEMA s3_reconcile"))
    bootstrap.dispose()
    engine = create_engine(
        url,
        connect_args={"options": "-csearch_path=s3_reconcile"},
    )
    Base.metadata.create_all(bind=engine)
    apply_migrations(engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", session_factory)
    try:
        yield
    finally:
        engine.dispose()
        cleanup = create_engine(url)
        with cleanup.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS s3_reconcile CASCADE"))
        cleanup.dispose()


@pytest.fixture
def db_session(reconcile_backend):
    session = db.SessionLocal()
    if session.bind.dialect.name == "postgresql":
        Base.metadata.drop_all(bind=session.bind)
        Base.metadata.create_all(bind=session.bind)
        apply_migrations(session.bind)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def test_user(db_session):
    user = User(firebase_id="test-firebase")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def client(db_session, test_user):
    def override_get_db():
        yield db_session

    def override_get_current_user():
        return test_user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


def _pin_refresh_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh stamps last_price_at at this instant, after the statement date."""

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            pinned = datetime(2027, 2, 2, 15, 0, tzinfo=timezone.utc)
            if tz is None:
                return pinned.replace(tzinfo=None)
            return pinned.astimezone(tz)

    monkeypatch.setattr("app.services.price_service.datetime", FrozenDateTime)


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _create_account(client, name: str = "Schwab", account_type: str = "brokerage"):
    response = client.post(
        "/api/v1/accounts",
        json={"name": name, "account_type": account_type},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_asset(
    client,
    *,
    name: str,
    category: str,
    symbol: str | None = None,
):
    response = client.post(
        "/api/v1/assets",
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


def _smart_buy(client, **overrides):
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
    response = client.post("/api/v1/transactions/smart", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _insert_tx(
    db_session,
    *,
    user_id: str,
    account_id: str,
    asset_id: str,
    quantity: float,
    price: float,
    when: str,
    source: str,
    side: str = "buy",
    external_id: str | None = None,
) -> Transaction:
    row = Transaction(
        id=str(uuid.uuid4()),
        user_id=user_id,
        asset_id=asset_id,
        account_id=account_id,
        transaction_type=side,
        quantity=quantity,
        price_per_unit=price,
        date=_utc(when),
        source=source,
        external_id=external_id,
    )
    db_session.add(row)
    asset = db_session.query(Asset).filter(Asset.id == asset_id).one()
    if side == "buy":
        asset.quantity = (asset.quantity or 0.0) + quantity
    else:
        asset.quantity = (asset.quantity or 0.0) - quantity
    asset.current_value = (asset.quantity or 0.0) * price
    db_session.commit()
    db_session.refresh(row)
    return row


def _list_transactions(client) -> list[dict]:
    response = client.get("/api/v1/transactions")
    assert response.status_code == 200, response.text
    return response.json()


def _source_counts(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        source = row["source"]
        counts[source] = counts.get(source, 0) + 1
    return counts


def _utc_date(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date().isoformat()


def _account_qty_as_of(
    rows: list[dict],
    *,
    account_id: str,
    as_of: str,
    symbol: str | None = None,
    category: str | None = None,
    asset_id: str | None = None,
) -> float:
    total = 0.0
    for row in rows:
        if row["account_id"] != account_id:
            continue
        if _utc_date(row["date"]) > as_of:
            continue
        asset = row["asset"]
        if asset_id is not None and row["asset_id"] != asset_id:
            continue
        if symbol is not None and asset.get("symbol") != symbol:
            continue
        if category is not None and asset.get("category") != category:
            continue
        signed = (
            row["quantity"] if row["transaction_type"] == "buy" else -row["quantity"]
        )
        total += signed
    return total


def _statement_payload(account_id: str, **overrides) -> dict:
    payload = {
        "account_id": account_id,
        "kind": "statement",
        "as_of": STATEMENT_AS_OF,
        "source_label": "schwab-2027-01.pdf",
        "total_value": 2095.96,
        "positions": [
            {
                "symbol": "VOO",
                "name": "Vanguard S&P 500 ETF",
                "category": "stocks",
                "quantity": STATEMENT_VOO,
                "price": STATEMENT_VOO_PRICE,
            },
            {
                "symbol": None,
                "name": "Cash",
                "category": "cash",
                "quantity": STATEMENT_CASH,
                "price": 1.0,
            },
        ],
        "transactions": [],
    }
    payload.update(overrides)
    return payload


def _apply_statement(db_session, user, account, payload):
    from app.services.reconcile import apply_statement

    result = apply_statement(db_session, user, account, payload)
    db_session.commit()
    return result


def _apply_activity(db_session, user, account, payload):
    from app.services.reconcile import apply_activity

    result = apply_activity(db_session, user, account, payload)
    db_session.commit()
    return result


def _seed_schwab_estimates(client, db_session, test_user):
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    cash = _create_asset(client, name="Cash", category="cash", symbol=None)
    for when in JAN_DATES:
        _insert_tx(
            db_session,
            user_id=test_user.id,
            account_id=account["id"],
            asset_id=voo["id"],
            quantity=1.0,
            price=500.0,
            when=when,
            source="estimate",
        )
    feb = _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=500.0 / 505.0,
        price=505.0,
        when=FEB_1,
        source="estimate",
    )
    account_row = db_session.query(Account).filter(Account.id == account["id"]).one()
    return account, account_row, voo, cash, feb


def test_get_missing_transaction_returns_404(client):
    response = client.get("/api/v1/transactions/does-not-exist")
    assert response.status_code == 404
    assert response.json()["detail"] == "Transaction not found"


def test_transaction_responses_include_source(client):
    created = _smart_buy(client)
    assert created["source"] == "manual"

    listed = _list_transactions(client)
    assert len(listed) == 1
    assert listed[0]["source"] == "manual"
    assert listed[0]["id"] == created["id"]

    fetched = client.get(f"/api/v1/transactions/{created['id']}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["source"] == "manual"


def test_same_symbol_different_category_creates_own_asset(client):
    stocks = _smart_buy(client, category="stocks", account_name="Schwab")
    retirement = _smart_buy(
        client,
        category="retirement",
        account_name="Fidelity 401k",
        account_type="retirement",
        asset_name="Vanguard S&P 500 ETF 401k",
    )
    assert stocks["asset_id"] != retirement["asset_id"]

    assets = client.get("/api/v1/assets")
    assert assets.status_code == 200, assets.text
    voo_rows = [row for row in assets.json() if row.get("symbol") == "VOO"]
    categories = sorted(row["category"] for row in voo_rows)
    assert categories == ["retirement", "stocks"]
    by_id = {row["id"]: row for row in voo_rows}
    assert by_id[stocks["asset_id"]]["quantity"] == pytest.approx(1.0)
    assert by_id[retirement["asset_id"]]["quantity"] == pytest.approx(1.0)


def test_price_refresh_stores_last_price(client, db_session, monkeypatch):
    _smart_buy(client, quantity=2.0, price_per_unit=500.0)

    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return 505.0 if symbol.upper() == "VOO" else None

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price",
        fake_stock,
    )
    refreshed = client.post("/api/v1/prices/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["updated"][0]["price"] == 505.0

    asset = db_session.query(Asset).filter(Asset.symbol == "VOO").one()
    db_session.refresh(asset)
    assert asset.last_price == pytest.approx(505.0)
    assert asset.last_price_at is not None
    listed = client.get("/api/v1/assets")
    assert listed.status_code == 200
    voo = next(row for row in listed.json() if row["symbol"] == "VOO")
    assert voo["current_value"] == pytest.approx(2.0 * 505.0)


def test_statement_matches_account_and_records_source_counts(
    client, db_session, test_user
):
    account, account_row, voo, cash, feb = _seed_schwab_estimates(
        client, db_session, test_user
    )
    before = _list_transactions(client)
    assert _source_counts(before) == {"estimate": 5}

    result = _apply_statement(
        db_session, test_user, account_row, _statement_payload(account["id"])
    )
    after = _list_transactions(client)
    counts = _source_counts(after)

    assert counts.get("estimate") == 1
    assert counts.get("manual", 0) == 0
    assert counts.get("adjustment", 0) >= 1
    remaining_estimates = [row for row in after if row["source"] == "estimate"]
    assert len(remaining_estimates) == 1
    assert remaining_estimates[0]["id"] == feb.id
    assert _utc_date(remaining_estimates[0]["date"]) == "2027-02-01"

    jan_voo = _account_qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    )
    jan_cash = _account_qty_as_of(
        after,
        account_id=account["id"],
        as_of=STATEMENT_AS_OF,
        category="cash",
    )
    assert jan_voo == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)
    assert jan_cash == pytest.approx(STATEMENT_CASH, abs=QTY_EPS)

    live_voo = _account_qty_as_of(
        after, account_id=account["id"], as_of="2027-02-01", symbol="VOO"
    )
    assert live_voo == pytest.approx(STATEMENT_VOO + 500.0 / 505.0, abs=QTY_EPS)
    assert result.estimates_removed == 4


def test_holding_absent_from_statement_goes_to_zero(client, db_session, test_user):
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    aapl = _create_asset(client, name="Apple", category="stocks", symbol="AAPL")
    _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="manual",
    )
    _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=aapl["id"],
        quantity=4.0,
        price=180.0,
        when="2027-01-12T15:00:00Z",
        source="manual",
    )
    account_row = db_session.query(Account).filter(Account.id == account["id"]).one()
    _apply_statement(
        db_session, test_user, account_row, _statement_payload(account["id"])
    )

    after = _list_transactions(client)
    assert _account_qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="AAPL"
    ) == pytest.approx(0.0, abs=QTY_EPS)
    assert _account_qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)

    assets = {row["symbol"]: row for row in client.get("/api/v1/assets").json()}
    assert assets["AAPL"]["quantity"] == pytest.approx(0.0, abs=QTY_EPS)


def test_manual_buy_after_import_does_not_change_statement_position(
    client, db_session, test_user
):
    account, account_row, voo, cash, feb = _seed_schwab_estimates(
        client, db_session, test_user
    )
    _apply_statement(
        db_session, test_user, account_row, _statement_payload(account["id"])
    )

    created = _smart_buy(
        client,
        quantity=0.5,
        price_per_unit=500.0,
        date="2027-01-10T12:00:00Z",
    )
    assert created["source"] == "manual"

    after = _list_transactions(client)
    jan_voo = _account_qty_as_of(
        after, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    )
    assert jan_voo == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)
    manuals = [row for row in after if row["source"] == "manual"]
    assert len(manuals) == 1
    assert manuals[0]["id"] == created["id"]


def test_activity_import_removes_estimates_only_inside_range(
    client, db_session, test_user
):
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    kept_before = _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-05T15:00:00Z",
        source="estimate",
    )
    removed = _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-15T15:00:00Z",
        source="estimate",
    )
    kept_after = _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-25T15:00:00Z",
        source="estimate",
    )
    account_row = db_session.query(Account).filter(Account.id == account["id"]).one()
    _apply_activity(
        db_session,
        test_user,
        account_row,
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "source_label": "schwab-activity.csv",
            "transactions": [
                {
                    "symbol": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 0.25,
                    "price_per_unit": 501.0,
                    "date": "2027-01-16T15:00:00Z",
                    "external_id": "act-1",
                }
            ],
        },
    )

    after = _list_transactions(client)
    ids = {row["id"] for row in after}
    assert kept_before.id in ids
    assert kept_after.id in ids
    assert removed.id not in ids
    imported = [row for row in after if row["source"] == "import"]
    assert len(imported) == 1
    assert imported[0]["quantity"] == pytest.approx(0.25)
    estimates = [row for row in after if row["source"] == "estimate"]
    assert {row["id"] for row in estimates} == {kept_before.id, kept_after.id}


def test_old_statement_price_does_not_overwrite_newer_last_price(
    client, db_session, test_user, monkeypatch
):
    _pin_refresh_clock(monkeypatch)
    created = _smart_buy(
        client,
        quantity=STATEMENT_VOO,
        price_per_unit=500.0,
        date="2027-01-20T15:00:00Z",
    )

    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return 510.0 if symbol.upper() == "VOO" else None

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price",
        fake_stock,
    )
    refreshed = client.post("/api/v1/prices/refresh")
    assert refreshed.status_code == 200, refreshed.text

    asset = db_session.query(Asset).filter(Asset.id == created["asset_id"]).one()
    db_session.refresh(asset)
    newer_at = asset.last_price_at
    assert asset.last_price == pytest.approx(510.0)

    account = (
        db_session.query(Account).filter(Account.id == created["account_id"]).one()
    )
    cash = _create_asset(client, name="Cash", category="cash")
    _apply_statement(
        db_session,
        test_user,
        account,
        _statement_payload(created["account_id"]),
    )

    db_session.refresh(asset)
    assert asset.last_price == pytest.approx(510.0)
    assert asset.last_price_at == newer_at
    listed = client.get("/api/v1/assets")
    voo = next(row for row in listed.json() if row["id"] == created["asset_id"])
    assert voo["current_value"] == pytest.approx(voo["quantity"] * 510.0)
    assert cash["id"]


def test_asset_quantity_changes_by_account_net_change(client, db_session, test_user):
    schwab = _create_account(client, name="Schwab")
    other = _create_account(client, name="Robinhood")
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=schwab["id"],
        asset_id=voo["id"],
        quantity=4.0,
        price=500.0,
        when="2027-01-11T15:00:00Z",
        source="estimate",
    )
    _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=other["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=500.0,
        when="2027-01-11T15:00:00Z",
        source="manual",
    )
    before_assets = client.get("/api/v1/assets").json()
    before_qty = next(
        row["quantity"] for row in before_assets if row["id"] == voo["id"]
    )
    assert before_qty == pytest.approx(6.0)

    account_row = db_session.query(Account).filter(Account.id == schwab["id"]).one()
    _apply_statement(
        db_session, test_user, account_row, _statement_payload(schwab["id"])
    )

    after = _list_transactions(client)
    schwab_voo = _account_qty_as_of(
        after, account_id=schwab["id"], as_of="2027-12-31", symbol="VOO"
    )
    other_voo = _account_qty_as_of(
        after, account_id=other["id"], as_of="2027-12-31", symbol="VOO"
    )
    assert schwab_voo == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)
    assert other_voo == pytest.approx(2.0, abs=QTY_EPS)

    after_assets = client.get("/api/v1/assets").json()
    after_qty = next(row["quantity"] for row in after_assets if row["id"] == voo["id"])
    assert after_qty == pytest.approx(before_qty + (STATEMENT_VOO - 4.0), abs=QTY_EPS)
    assert after_qty == pytest.approx(schwab_voo + other_voo, abs=QTY_EPS)


def test_later_checkpoint_replays_after_earlier_statement(
    client, db_session, test_user
):
    account = _create_account(client)
    voo = _create_asset(
        client, name="Vanguard S&P 500 ETF", category="stocks", symbol="VOO"
    )
    _create_asset(client, name="Cash", category="cash")
    _insert_tx(
        db_session,
        user_id=test_user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=5.0,
        price=500.0,
        when="2027-01-15T15:00:00Z",
        source="estimate",
    )
    account_row = db_session.query(Account).filter(Account.id == account["id"]).one()
    _apply_statement(
        db_session,
        test_user,
        account_row,
        _statement_payload(
            account["id"],
            as_of="2027-02-28",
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
    _apply_statement(
        db_session, test_user, account_row, _statement_payload(account["id"])
    )

    after = _list_transactions(client)
    assert _account_qty_as_of(
        after, account_id=account["id"], as_of="2027-01-31", symbol="VOO"
    ) == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)
    assert _account_qty_as_of(
        after, account_id=account["id"], as_of="2027-02-28", symbol="VOO"
    ) == pytest.approx(4.5, abs=QTY_EPS)
    assert _account_qty_as_of(
        after, account_id=account["id"], as_of="2027-02-28", category="cash"
    ) == pytest.approx(50.0, abs=QTY_EPS)


def test_positions_are_computed_per_account(client, db_session, test_user):
    from app.services.positions import account_positions

    schwab = _create_account(client, name="Schwab")
    other = _create_account(client, name="Robinhood")
    _smart_buy(client, account_name="Schwab", quantity=1.5, date="2027-01-08T15:00:00Z")
    _smart_buy(
        client,
        account_name="Robinhood",
        quantity=2.5,
        date="2027-01-09T15:00:00Z",
    )

    schwab_pos = account_positions(db_session, schwab["id"])
    other_pos = account_positions(db_session, other["id"])
    schwab_voo = next(pos for pos in schwab_pos if pos.symbol == "VOO")
    other_voo = next(pos for pos in other_pos if pos.symbol == "VOO")
    assert schwab_voo.quantity == pytest.approx(1.5)
    assert other_voo.quantity == pytest.approx(2.5)

    listed = _list_transactions(client)
    assert listed[0]["source"] == "manual"


def test_put_and_delete_before_checkpoint_keep_statement_position(
    client, db_session, test_user
):
    account, account_row, voo, cash, feb = _seed_schwab_estimates(
        client, db_session, test_user
    )
    _apply_statement(
        db_session, test_user, account_row, _statement_payload(account["id"])
    )
    created = _smart_buy(
        client,
        quantity=0.4,
        price_per_unit=500.0,
        date="2027-01-09T12:00:00Z",
    )

    updated = client.put(
        f"/api/v1/transactions/{created['id']}/smart",
        json={
            "transaction_type": "buy",
            "category": "stocks",
            "asset_name": "Vanguard S&P 500 ETF",
            "symbol": "VOO",
            "quantity": 0.8,
            "price_per_unit": 500.0,
            "account_name": "Schwab",
            "account_type": "brokerage",
            "date": "2027-01-09T12:00:00Z",
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["source"] == "manual"
    after_put = _list_transactions(client)
    assert _account_qty_as_of(
        after_put, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)

    deleted = client.delete(f"/api/v1/transactions/{created['id']}")
    assert deleted.status_code == 204
    after_delete = _list_transactions(client)
    assert _account_qty_as_of(
        after_delete, account_id=account["id"], as_of=STATEMENT_AS_OF, symbol="VOO"
    ) == pytest.approx(STATEMENT_VOO, abs=QTY_EPS)
    missing = client.get(f"/api/v1/transactions/{created['id']}")
    assert missing.status_code == 404
    assert cash["id"]
    assert voo["id"]
    assert feb.id
