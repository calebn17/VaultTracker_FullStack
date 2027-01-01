"""
Follow-up S1 tests added after review cycle 1 of PR #33.

These lock surviving mutations and schema defects without editing the
red-baseline file `tests/test_migrations.py`.
"""

from __future__ import annotations

import importlib.util
import os
import re
import time
import uuid
from datetime import date, datetime, timezone

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

_OLD_CORE_SQL = """
CREATE TABLE users (
	id VARCHAR NOT NULL,
	firebase_id VARCHAR NOT NULL,
	email VARCHAR,
	created_at DATETIME,
	PRIMARY KEY (id)
);
CREATE TABLE accounts (
	id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	account_type VARCHAR NOT NULL,
	created_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE assets (
	id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	name VARCHAR NOT NULL,
	symbol VARCHAR,
	category VARCHAR NOT NULL,
	quantity FLOAT,
	current_value FLOAT,
	last_updated DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE transactions (
	id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	asset_id VARCHAR NOT NULL,
	account_id VARCHAR NOT NULL,
	transaction_type VARCHAR NOT NULL,
	quantity FLOAT NOT NULL,
	price_per_unit FLOAT NOT NULL,
	date DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id),
	FOREIGN KEY(asset_id) REFERENCES assets (id),
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);
"""


def _sqlite_engine(url: str = "sqlite://"):
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=ON"))
    return engine


def _apply_old_core_schema(engine) -> None:
    ddl = _OLD_CORE_SQL
    if engine.dialect.name == "postgresql":
        ddl = ddl.replace("DATETIME", "TIMESTAMP WITH TIME ZONE")
    with engine.begin() as conn:
        for statement in ddl.split(";"):
            sql = statement.strip()
            if sql:
                conn.execute(text(sql))
        conn.execute(
            text("INSERT INTO users (id, firebase_id) VALUES ('user-1', 'firebase-1')")
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, user_id, name, account_type) "
                "VALUES ('acct-1', 'user-1', 'Schwab', 'brokerage')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO assets (id, user_id, name, symbol, category, quantity, "
                "current_value) VALUES "
                "('asset-voo', 'user-1', 'Vanguard S&P 500 ETF', 'VOO', 'stocks', "
                "2.0, 1010.0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, asset_id, account_id, "
                "transaction_type, quantity, price_per_unit) VALUES "
                "('tx-voo', 'user-1', 'asset-voo', 'acct-1', 'buy', 2.0, 505.0)"
            )
        )


def _unique_account_external(engine) -> bool:
    inspector = inspect(engine)
    for index in inspector.get_indexes("transactions"):
        if tuple(index["column_names"]) == ("account_id", "external_id"):
            return bool(index.get("unique"))
    for constraint in inspector.get_unique_constraints("transactions"):
        if tuple(constraint["column_names"]) == ("account_id", "external_id"):
            return True
    return False


def test_app_startup_upgrades_old_schema(tmp_path, monkeypatch):
    db_path = tmp_path / "old.db"
    old_engine = _sqlite_engine(f"sqlite:///{db_path}")
    _apply_old_core_schema(old_engine)

    import app.database as database
    import app.main as main

    monkeypatch.setattr(database, "engine", old_engine)
    monkeypatch.setattr(main, "engine", old_engine)

    with TestClient(main.app):
        tx_cols = {
            col["name"]: col for col in inspect(old_engine).get_columns("transactions")
        }
        asset_cols = {col["name"] for col in inspect(old_engine).get_columns("assets")}
        with old_engine.connect() as conn:
            source = conn.execute(
                text("SELECT source FROM transactions WHERE id = 'tx-voo'")
            ).scalar()
            qty = conn.execute(
                text("SELECT quantity FROM assets WHERE id = 'asset-voo'")
            ).scalar()

    assert "source" in tx_cols
    assert tx_cols["source"]["nullable"] is False
    assert "import_id" in tx_cols
    assert "external_id" in tx_cols
    assert "last_price" in asset_cols
    assert "last_price_at" in asset_cols
    assert source == "manual"
    assert qty == 2.0
    assert _unique_account_external(old_engine)
    tables = set(inspect(old_engine).get_table_names())
    assert "account_imports" in tables
    assert "recurring_buys" in tables
    assert "api_tokens" in tables
    fks = inspect(old_engine).get_foreign_keys("transactions")
    assert any(
        fk.get("constrained_columns") == ["import_id"]
        and fk.get("referred_table") == "account_imports"
        for fk in fks
    )


def test_upgrade_creates_unique_account_external_id_index():
    import app.models  # noqa: F401
    from app.database import Base
    from app.migrations import apply_migrations

    engine = _sqlite_engine()
    _apply_old_core_schema(engine)
    Base.metadata.create_all(bind=engine)
    apply_migrations(engine)

    assert _unique_account_external(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, asset_id, account_id, "
                "transaction_type, quantity, price_per_unit, source, external_id) "
                "VALUES ('tx-a', 'user-1', 'asset-voo', 'acct-1', 'buy', 1.0, "
                "1.0, 'manual', 'ext-1')"
            )
        )
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO transactions (id, user_id, asset_id, account_id, "
                    "transaction_type, quantity, price_per_unit, source, "
                    "external_id) VALUES ('tx-b', 'user-1', 'asset-voo', "
                    "'acct-1', 'buy', 1.0, 1.0, 'manual', 'ext-1')"
                )
            )


def test_source_defaults_to_manual_when_omitted(test_user, db_session):
    from app.models.account import Account
    from app.models.asset import Asset
    from app.models.transaction import Transaction

    account = Account(user_id=test_user.id, name="Bank", account_type="bank")
    asset = Asset(
        user_id=test_user.id,
        name="Cash",
        symbol=None,
        category="cash",
        quantity=1.0,
        current_value=1.0,
    )
    db_session.add_all([account, asset])
    db_session.commit()
    db_session.refresh(account)
    db_session.refresh(asset)

    tx = Transaction(
        user_id=test_user.id,
        asset_id=asset.id,
        account_id=account.id,
        transaction_type="buy",
        quantity=1.0,
        price_per_unit=1.0,
    )
    db_session.add(tx)
    db_session.commit()
    db_session.refresh(tx)
    assert tx.source == "manual"
    assert Transaction.__table__.c.source.default.arg == "manual"


def test_api_token_hash_is_unique(test_user, db_session):
    from app.models.api_token import ApiToken

    db_session.add(
        ApiToken(
            user_id=test_user.id,
            name="one",
            prefix="vtk_aaaa",
            token_hash="same-hash",
        )
    )
    db_session.commit()
    db_session.add(
        ApiToken(
            user_id=test_user.id,
            name="two",
            prefix="vtk_bbbb",
            token_hash="same-hash",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_recurring_buy_kind_rejects_unknown_and_null(test_user, db_session):
    from app.models.account import Account
    from app.models.recurring_buy import RecurringBuy

    account = Account(user_id=test_user.id, name="Schwab", account_type="brokerage")
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)

    db_session.add(
        RecurringBuy(
            user_id=test_user.id,
            account_id=account.id,
            kind="dividend",
            asset_name="Cash",
            symbol=None,
            category="cash",
            amount=500.0,
            frequency="weekly",
            start_date=date(2027, 1, 4),
            status="active",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    with pytest.raises(IntegrityError):
        db_session.execute(
            text(
                "INSERT INTO recurring_buys (id, user_id, account_id, kind, "
                "asset_name, category, amount, frequency, start_date, status) "
                "VALUES ('rb-null', :uid, :aid, NULL, 'Cash', 'cash', 1.0, "
                "'weekly', '2027-01-04', 'active')"
            ),
            {"uid": test_user.id, "aid": account.id},
        )
        db_session.commit()
    db_session.rollback()


def test_migration_backfills_missing_schedule_kind():
    from app.migrations import apply_migrations

    engine = _sqlite_engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE recurring_buys ("
                "id VARCHAR NOT NULL PRIMARY KEY, "
                "user_id VARCHAR NOT NULL, "
                "account_id VARCHAR NOT NULL, "
                "asset_name VARCHAR NOT NULL, "
                "symbol VARCHAR, "
                "category VARCHAR NOT NULL, "
                "amount FLOAT NOT NULL, "
                "frequency VARCHAR NOT NULL, "
                "start_date DATE NOT NULL, "
                "status VARCHAR NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO recurring_buys (id, user_id, account_id, asset_name, "
                "symbol, category, amount, frequency, start_date, status) VALUES "
                "('rb-1', 'user-1', 'acct-1', 'VOO', 'VOO', 'stocks', 500.0, "
                "'weekly', '2027-01-04', 'active')"
            )
        )

    apply_migrations(engine)
    apply_migrations(engine)

    with engine.connect() as conn:
        kind = conn.execute(
            text("SELECT kind FROM recurring_buys WHERE id = 'rb-1'")
        ).scalar()
    assert kind == "buy"


def test_migration_does_not_overwrite_existing_schedule_kind():
    from app.migrations import apply_migrations

    engine = _sqlite_engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE recurring_buys ("
                "id VARCHAR NOT NULL PRIMARY KEY, "
                "kind VARCHAR, "
                "user_id VARCHAR NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO recurring_buys (id, kind, user_id) "
                "VALUES ('rb-transfer', 'transfer', 'user-1')"
            )
        )

    apply_migrations(engine)

    with engine.connect() as conn:
        kind = conn.execute(
            text("SELECT kind FROM recurring_buys WHERE id = 'rb-transfer'")
        ).scalar()
    assert kind == "transfer"


def _seed_linked_occurrence(db_session, user_id: str):
    from app.models.account import Account
    from app.models.account_import import AccountImport
    from app.models.asset import Asset
    from app.models.recurring_buy import RecurringBuy
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence
    from app.models.transaction import Transaction

    account = Account(user_id=user_id, name="Schwab", account_type="brokerage")
    asset = Asset(
        user_id=user_id,
        name="Vanguard S&P 500 ETF",
        symbol="VOO",
        category="stocks",
        quantity=1.0,
        current_value=500.0,
    )
    db_session.add_all([account, asset])
    db_session.commit()
    db_session.refresh(account)
    db_session.refresh(asset)

    imported = AccountImport(
        user_id=user_id,
        account_id=account.id,
        kind="statement",
        as_of=date(2027, 1, 31),
        source_label="schwab.pdf",
        content_hash="hash-1",
        payload="{}",
    )
    db_session.add(imported)
    db_session.commit()
    db_session.refresh(imported)

    tx = Transaction(
        user_id=user_id,
        asset_id=asset.id,
        account_id=account.id,
        transaction_type="buy",
        quantity=1.0,
        price_per_unit=500.0,
        source="estimate",
        import_id=imported.id,
    )
    db_session.add(tx)
    db_session.commit()
    db_session.refresh(tx)

    buy = RecurringBuy(
        user_id=user_id,
        account_id=account.id,
        kind="buy",
        asset_name="Vanguard S&P 500 ETF",
        symbol="VOO",
        category="stocks",
        amount=500.0,
        frequency="weekly",
        start_date=date(2027, 1, 4),
        status="active",
    )
    db_session.add(buy)
    db_session.commit()
    db_session.refresh(buy)
    db_session.add(
        RecurringBuyOccurrence(
            recurring_buy_id=buy.id,
            scheduled_for=date(2027, 1, 4),
            status="estimated",
            quantity=1.0,
            price=500.0,
            transaction_id=tx.id,
        )
    )
    db_session.commit()
    return account, tx


def _occurrence_count(db_session) -> int:
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence

    return db_session.query(RecurringBuyOccurrence).count()


def _enable_sqlite_fks(db_session) -> None:
    db_session.execute(text("PRAGMA foreign_keys=ON"))


def _disable_sqlite_fks(db_session) -> None:
    db_session.rollback()
    db_session.execute(text("PRAGMA foreign_keys=OFF"))
    db_session.commit()


def test_user_delete_removes_occurrence_rows_directly(client, test_user, db_session):
    _enable_sqlite_fks(db_session)
    try:
        _seed_linked_occurrence(db_session, test_user.id)
        assert _occurrence_count(db_session) == 1

        response = client.delete("/api/v1/users/me/data")
        assert response.status_code == 204
        db_session.expire_all()
        assert _occurrence_count(db_session) == 0
    finally:
        _disable_sqlite_fks(db_session)


def test_seed_clear_removes_occurrence_rows_directly(test_user, db_session):
    from scripts.seed_demo_portfolio import clear_user_financial_data

    _enable_sqlite_fks(db_session)
    try:
        _seed_linked_occurrence(db_session, test_user.id)
        assert _occurrence_count(db_session) == 1

        clear_user_financial_data(db_session, test_user.id)
        db_session.expire_all()
        assert _occurrence_count(db_session) == 0
    finally:
        _disable_sqlite_fks(db_session)


def test_delete_transaction_and_account_with_sync_links(client, test_user, db_session):
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence

    _enable_sqlite_fks(db_session)
    try:
        account, tx = _seed_linked_occurrence(db_session, test_user.id)

        deleted_tx = client.delete(f"/api/v1/transactions/{tx.id}")
        assert deleted_tx.status_code == 204
        db_session.expire_all()
        leftover = db_session.query(RecurringBuyOccurrence).one()
        assert leftover.transaction_id is None

        deleted_account = client.delete(f"/api/v1/accounts/{account.id}")
        assert deleted_account.status_code == 204
    finally:
        _disable_sqlite_fks(db_session)


def test_main_serves_automation_routes_under_api_v1(monkeypatch):
    """
    Execute a private copy of `main.py` with a probe route on the automation
    router, then request it. The copy keeps the shared `app.main.app` untouched.
    """
    import app.main as main
    import app.routers.automation as automation

    probe_router = APIRouter()

    @probe_router.get("/s1-mount-probe")
    def _probe():
        return {"mounted": True}

    monkeypatch.setattr(automation, "router", probe_router)
    spec = importlib.util.spec_from_file_location("s1_main_copy", main.__file__)
    main_copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_copy)

    response = TestClient(main_copy.app).get("/api/v1/s1-mount-probe")
    assert response.status_code == 200
    assert response.json() == {"mounted": True}


def test_automation_router_includes_discovered_child(monkeypatch):
    import importlib
    import pkgutil

    import app.routers.automation as automation

    fake_module = type("FakeModule", (), {"router": APIRouter()})()

    @fake_module.router.get("/s1-review-probe")
    def _probe():
        return {"ok": True}

    real_import = importlib.import_module

    def fake_iter_modules(_path):
        yield pkgutil.ModuleInfo(None, "s1_review_probe", False)

    def fake_import(name, package=None):
        if name == "app.routers.automation.s1_review_probe":
            return fake_module
        return real_import(name, package)

    monkeypatch.setattr(pkgutil, "iter_modules", fake_iter_modules)
    monkeypatch.setattr(importlib, "import_module", fake_import)

    reloaded = importlib.reload(automation)
    nested_paths = set()
    for route in reloaded.router.routes:
        nested_paths.add(getattr(route, "path", None))
        nested = getattr(route, "original_router", None) or getattr(
            route, "router", None
        )
        if nested is not None:
            nested_paths.update(getattr(child, "path", None) for child in nested.routes)
    assert "/s1-review-probe" in nested_paths
    monkeypatch.undo()
    importlib.reload(automation)


def test_clock_today_is_utc_under_non_utc_tz(monkeypatch):
    import app.clock as clock
    from app.config import settings

    pinned = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return pinned.astimezone().replace(tzinfo=None)
            return pinned.astimezone(tz)

    monkeypatch.setattr(settings, "debug_auth_enabled", False)
    monkeypatch.setattr(clock, "datetime", FrozenDateTime)
    previous = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    try:
        local = FrozenDateTime.now().date()
        utc = FrozenDateTime.now(timezone.utc).date()
        assert local != utc
        assert clock.today() == utc
        assert clock.today() != local
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


def test_last_price_at_ddl_is_timestamptz_on_postgres():
    from app.migrations import last_price_at_ddl

    class _Dialect:
        def __init__(self, name: str):
            self.name = name

    class _Engine:
        def __init__(self, name: str):
            self.dialect = _Dialect(name)

    assert last_price_at_ddl(_Engine("postgresql")) == "TIMESTAMP WITH TIME ZONE"
    assert last_price_at_ddl(_Engine("sqlite")) == "TIMESTAMP"


def _require_scratch_database(url: str) -> None:
    """Refuse databases whose name lacks a whole word `test` or `scratch`."""
    name = make_url(url).database or ""
    words = re.split(r"[^a-z0-9]+", name.lower())
    if "test" not in words and "scratch" not in words:
        raise AssertionError(
            "VT_S1_POSTGRES_URL must name a scratch database with the word "
            "'test' or 'scratch' in its name"
        )


def _psycopg2_url(url: str) -> str:
    """Use psycopg2; SQLAlchemy maps postgresql:// to psycopg v3."""
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        parsed = parsed.set(drivername="postgresql+psycopg2")
    return parsed.render_as_string(hide_password=False)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@host/vaulttracker",
        "postgresql://u:p@host/latest_prod",
        "postgresql://u:p@host/neondb?sslrootcert=/x/test.crt",
    ],
)
def test_scratch_guard_rejects_real_databases(url):
    with pytest.raises(AssertionError, match="must name a scratch database"):
        _require_scratch_database(url)


def test_postgres_url_uses_installed_psycopg2_driver():
    rewritten = _psycopg2_url("postgresql://u:p@host/vt_scratch")
    assert make_url(rewritten).drivername == "postgresql+psycopg2"


@pytest.fixture
def pg_engine():
    """Engine bound to a throwaway schema; connection errors fail the test."""
    url = os.environ.get("VT_S1_POSTGRES_URL", "").strip()
    if not url:
        pytest.skip("VT_S1_POSTGRES_URL is not set")
    _require_scratch_database(url)
    url = _psycopg2_url(url)

    schema = f"s1_{uuid.uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(
        url, connect_args={"options": f"-csearch_path={schema} -ctimezone=UTC"}
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def _assert_import_id_fk_sets_null(engine) -> None:
    fks = [
        fk
        for fk in inspect(engine).get_foreign_keys("transactions")
        if fk["constrained_columns"] == ["import_id"]
    ]
    assert len(fks) == 1
    assert fks[0]["name"] == "transactions_import_id_fkey"
    assert fks[0]["referred_table"] == "account_imports"
    assert fks[0]["options"].get("ondelete") == "SET NULL"


def test_postgres_startup_upgrades_old_schema(pg_engine, monkeypatch):
    import app.main as main

    _apply_old_core_schema(pg_engine)
    monkeypatch.setattr(main, "engine", pg_engine)

    for _ in range(2):  # the second startup must be a no-op
        with TestClient(main.app):
            pass

        inspector = inspect(pg_engine)
        tx_cols = {c["name"]: c for c in inspector.get_columns("transactions")}
        asset_cols = {c["name"]: c for c in inspector.get_columns("assets")}
        assert tx_cols["source"]["nullable"] is False
        assert "external_id" in tx_cols
        assert "last_price" in asset_cols
        assert asset_cols["last_price_at"]["type"].timezone is True
        assert _unique_account_external(pg_engine)
        _assert_import_id_fk_sets_null(pg_engine)
        with pg_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, quantity, price_per_unit, source, import_id "
                    "FROM transactions"
                )
            ).all()
            assets = conn.execute(
                text("SELECT id, quantity, current_value FROM assets")
            ).all()
        assert rows == [("tx-voo", 2.0, 505.0, "manual", None)]
        assert assets == [("asset-voo", 2.0, 1010.0)]


def test_postgres_deletes_after_upgrade_with_sync_links(pg_engine, monkeypatch):
    import app.main as main
    from app.database import get_db
    from app.dependencies import get_current_user
    from app.models.account_import import AccountImport
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence
    from app.models.transaction import Transaction
    from app.models.user import User

    _apply_old_core_schema(pg_engine)
    monkeypatch.setattr(main, "engine", pg_engine)
    with sessionmaker(bind=pg_engine)() as db, TestClient(main.app) as client:
        user = db.get(User, "user-1")
        monkeypatch.setitem(main.app.dependency_overrides, get_db, lambda: db)
        monkeypatch.setitem(
            main.app.dependency_overrides, get_current_user, lambda: user
        )
        account, estimate = _seed_linked_occurrence(db, user.id)
        linked = Transaction(
            user_id=user.id,
            asset_id=estimate.asset_id,
            account_id=account.id,
            transaction_type="buy",
            quantity=1.0,
            price_per_unit=500.0,
            source="import",
            import_id=estimate.import_id,
        )
        db.add(linked)
        db.commit()

        deleted_tx = client.delete(f"/api/v1/transactions/{estimate.id}")
        assert deleted_tx.status_code == 204
        db.expire_all()
        assert db.query(RecurringBuyOccurrence).one().transaction_id is None

        deleted_account = client.delete(f"/api/v1/accounts/{account.id}")
        assert deleted_account.status_code == 204
        db.expire_all()
        assert db.query(AccountImport).count() == 0
        assert [tx.id for tx in db.query(Transaction)] == ["tx-voo"]


def test_postgres_adds_missing_fk_to_existing_import_id(pg_engine):
    from app.database import Base
    from app.migrations import apply_migrations

    _apply_old_core_schema(pg_engine)
    with pg_engine.begin() as conn:
        conn.execute(text("ALTER TABLE transactions ADD COLUMN import_id VARCHAR"))
    Base.metadata.create_all(bind=pg_engine)

    apply_migrations(pg_engine)
    _assert_import_id_fk_sets_null(pg_engine)


def test_model_last_price_at_is_timezone_aware():
    from app.models.asset import Asset

    assert Asset.__table__.c.last_price_at.type.timezone is True


def test_migration_uses_timezone_aware_last_price_at_ddl():
    import inspect as pyinspect

    from app.migrations import apply_migrations

    source = pyinspect.getsource(apply_migrations)
    assert "last_price_at_ddl(engine)" in source
    assert '"TIMESTAMP"' not in source


def test_model_source_is_required_with_manual_server_default():
    from app.models.transaction import Transaction

    column = Transaction.__table__.c.source
    assert column.nullable is False
    assert column.server_default is not None
    assert "manual" in str(column.server_default.arg)


def test_model_import_id_fk_sets_null_on_delete():
    from app.models.transaction import Transaction

    fk = next(iter(Transaction.__table__.c.import_id.foreign_keys))
    assert fk.ondelete == "SET NULL"
    assert fk.column.table.name == "account_imports"


def test_startup_runs_create_all_before_migrations(tmp_path, monkeypatch):
    db_path = tmp_path / "order.db"
    old_engine = _sqlite_engine(f"sqlite:///{db_path}")
    _apply_old_core_schema(old_engine)

    import app.database as database
    import app.main as main

    monkeypatch.setattr(database, "engine", old_engine)
    monkeypatch.setattr(main, "engine", old_engine)

    order: list[str] = []
    real_create = main.Base.metadata.create_all
    real_migrate = main.apply_migrations

    def tracking_create(*args, **kwargs):
        order.append("create_all")
        return real_create(*args, **kwargs)

    def tracking_migrate(*args, **kwargs):
        order.append("apply_migrations")
        return real_migrate(*args, **kwargs)

    monkeypatch.setattr(main.Base.metadata, "create_all", tracking_create)
    monkeypatch.setattr(main, "apply_migrations", tracking_migrate)

    with TestClient(main.app):
        tables = set(inspect(old_engine).get_table_names())

    assert order == ["create_all", "apply_migrations"]
    assert "account_imports" in tables
    assert "source" in {
        col["name"] for col in inspect(old_engine).get_columns("transactions")
    }


def test_ensure_index_replaces_nonunique_account_external_id():
    from app.migrations import apply_migrations

    engine = _sqlite_engine()
    _apply_old_core_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE transactions ADD COLUMN source VARCHAR"))
        conn.execute(text("ALTER TABLE transactions ADD COLUMN import_id VARCHAR"))
        conn.execute(text("ALTER TABLE transactions ADD COLUMN external_id VARCHAR"))
        conn.execute(
            text(
                "CREATE INDEX uq_transactions_account_external_id "
                "ON transactions (account_id, external_id)"
            )
        )

    apply_migrations(engine)
    assert _unique_account_external(engine)


def test_sqlite_upgrade_import_fk_set_null_and_keeps_transactions():
    import app.models  # noqa: F401
    from app.database import Base
    from app.migrations import apply_migrations

    engine = _sqlite_engine()
    _apply_old_core_schema(engine)
    Base.metadata.create_all(bind=engine)
    apply_migrations(engine)

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO account_imports (id, user_id, account_id, kind, as_of, "
                "source_label, content_hash, payload) VALUES "
                "('imp-1', 'user-1', 'acct-1', 'statement', '2027-01-31', "
                "'schwab.pdf', 'hash-1', '{}')"
            )
        )
        conn.execute(
            text("UPDATE transactions SET import_id = 'imp-1' WHERE id = 'tx-voo'")
        )
        conn.execute(text("DELETE FROM account_imports WHERE id = 'imp-1'"))
        remaining = conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar()
        import_id = conn.execute(
            text("SELECT import_id FROM transactions WHERE id = 'tx-voo'")
        ).scalar()

    assert remaining == 1
    assert import_id is None
    fks = inspect(engine).get_foreign_keys("transactions")
    match = [
        fk
        for fk in fks
        if fk.get("constrained_columns") == ["import_id"]
        and fk.get("referred_table") == "account_imports"
    ]
    assert match
    ondelete = (match[0].get("options") or {}).get("ondelete")
    assert ondelete is None or str(ondelete).upper() == "SET NULL"
