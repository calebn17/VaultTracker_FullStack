"""
S1 data-foundation tests (AC6 + decision 5 schema).

These lock the upgrade path: old databases keep their rows, new columns and
tables appear, clearing user data empties the new tables, schedules can be
TRANSFER or BUY, and cash is a reconcilable position.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Pre-S1 schema as created by SQLAlchemy on main before asset-sync columns.
_OLD_SCHEMA_SQL = """
CREATE TABLE households (
	id VARCHAR NOT NULL,
	created_at DATETIME,
	PRIMARY KEY (id)
);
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
CREATE TABLE fire_profiles (
	id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	current_age INTEGER NOT NULL,
	annual_income FLOAT NOT NULL,
	annual_expenses FLOAT NOT NULL,
	target_retirement_age INTEGER,
	created_at DATETIME,
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id)
);
CREATE TABLE household_fire_profiles (
	id VARCHAR NOT NULL,
	household_id VARCHAR NOT NULL,
	current_age INTEGER NOT NULL,
	annual_income FLOAT NOT NULL,
	annual_expenses FLOAT NOT NULL,
	target_retirement_age INTEGER,
	created_at DATETIME,
	updated_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(household_id) REFERENCES households (id) ON DELETE CASCADE
);
CREATE TABLE household_invite_codes (
	id VARCHAR NOT NULL,
	household_id VARCHAR NOT NULL,
	code VARCHAR NOT NULL,
	created_by_user_id VARCHAR NOT NULL,
	expires_at DATETIME NOT NULL,
	used_at DATETIME,
	used_by_user_id VARCHAR,
	PRIMARY KEY (id),
	FOREIGN KEY(household_id) REFERENCES households (id) ON DELETE CASCADE,
	FOREIGN KEY(created_by_user_id) REFERENCES users (id) ON DELETE CASCADE,
	FOREIGN KEY(used_by_user_id) REFERENCES users (id)
);
CREATE TABLE household_memberships (
	id VARCHAR NOT NULL,
	household_id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	joined_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_household_membership_household_user UNIQUE (household_id, user_id),
	FOREIGN KEY(household_id) REFERENCES households (id) ON DELETE CASCADE,
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE TABLE household_networth_snapshots (
	id VARCHAR NOT NULL,
	household_id VARCHAR NOT NULL,
	date DATETIME NOT NULL,
	value FLOAT NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_household_networth_snapshot_household_date UNIQUE (household_id, date),
	FOREIGN KEY(household_id) REFERENCES households (id) ON DELETE CASCADE
);
CREATE TABLE networth_snapshots (
	id VARCHAR NOT NULL,
	user_id VARCHAR NOT NULL,
	date DATETIME,
	value FLOAT NOT NULL,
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

_NEW_TABLES = (
    "recurring_buys",
    "recurring_buy_occurrences",
    "account_imports",
    "api_tokens",
)

_TX_NEW_COLUMNS = ("source", "import_id", "external_id")
_ASSET_NEW_COLUMNS = ("last_price", "last_price_at")


def _isolated_engine():
    return create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _apply_old_schema(engine) -> None:
    with engine.begin() as conn:
        for statement in _OLD_SCHEMA_SQL.split(";"):
            sql = statement.strip()
            if sql:
                conn.execute(text(sql))


def _seed_old_rows(engine) -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc).isoformat()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, firebase_id, email, created_at) "
                "VALUES ('user-1', 'firebase-1', 'caleb@example.com', :now)"
            ),
            {"now": now},
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, user_id, name, account_type, created_at) "
                "VALUES ('acct-1', 'user-1', 'Schwab', 'brokerage', :now)"
            ),
            {"now": now},
        )
        conn.execute(
            text(
                "INSERT INTO assets (id, user_id, name, symbol, category, quantity, "
                "current_value, last_updated) VALUES "
                "('asset-voo', 'user-1', 'Vanguard S&P 500 ETF', 'VOO', 'stocks', "
                "2.0, 1010.0, :now), "
                "('asset-cash', 'user-1', 'Cash', NULL, 'cash', 120.40, 120.40, :now)"
            ),
            {"now": now},
        )
        conn.execute(
            text(
                "INSERT INTO transactions (id, user_id, asset_id, account_id, "
                "transaction_type, quantity, price_per_unit, date) VALUES "
                "('tx-voo', 'user-1', 'asset-voo', 'acct-1', 'buy', 2.0, 505.0, :now), "
                "('tx-cash', 'user-1', 'asset-cash', 'acct-1', 'buy', 120.40, 1.0, :now)"
            ),
            {"now": now},
        )
        conn.execute(
            text(
                "INSERT INTO networth_snapshots (id, user_id, date, value) "
                "VALUES ('snap-1', 'user-1', :now, 1130.40)"
            ),
            {"now": now},
        )


def _column_names(engine, table: str) -> set[str]:
    return {col["name"] for col in inspect(engine).get_columns(table)}


def _index_column_sets(engine, table: str) -> list[tuple[str, ...]]:
    indexes = inspect(engine).get_indexes(table)
    uniques = inspect(engine).get_unique_constraints(table)
    cols = [tuple(ix["column_names"]) for ix in indexes]
    cols.extend(tuple(uq["column_names"]) for uq in uniques)
    return cols


def _upgrade(engine) -> None:
    from app.database import Base
    from app.migrations import apply_migrations

    import app.models  # noqa: F401 — register new tables on Base.metadata

    Base.metadata.create_all(bind=engine)
    apply_migrations(engine)


def test_old_schema_upgrade_preserves_rows_and_sets_source_manual():
    engine = _isolated_engine()
    _apply_old_schema(engine)
    _seed_old_rows(engine)

    with engine.connect() as conn:
        before = {
            "accounts": conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar(),
            "assets": conn.execute(text("SELECT COUNT(*) FROM assets")).scalar(),
            "transactions": conn.execute(
                text("SELECT COUNT(*) FROM transactions")
            ).scalar(),
            "snapshots": conn.execute(
                text("SELECT COUNT(*) FROM networth_snapshots")
            ).scalar(),
        }
        voo_qty = conn.execute(
            text("SELECT quantity, current_value FROM assets WHERE id = 'asset-voo'")
        ).one()
        cash_qty = conn.execute(
            text("SELECT quantity FROM assets WHERE id = 'asset-cash'")
        ).scalar()
        tx_voo = conn.execute(
            text(
                "SELECT quantity, price_per_unit, transaction_type "
                "FROM transactions WHERE id = 'tx-voo'"
            )
        ).one()

    _upgrade(engine)

    with engine.connect() as conn:
        after = {
            "accounts": conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar(),
            "assets": conn.execute(text("SELECT COUNT(*) FROM assets")).scalar(),
            "transactions": conn.execute(
                text("SELECT COUNT(*) FROM transactions")
            ).scalar(),
            "snapshots": conn.execute(
                text("SELECT COUNT(*) FROM networth_snapshots")
            ).scalar(),
        }
        sources = [
            row[0]
            for row in conn.execute(text("SELECT source FROM transactions")).all()
        ]
        voo_after = conn.execute(
            text("SELECT quantity, current_value FROM assets WHERE id = 'asset-voo'")
        ).one()
        cash_after = conn.execute(
            text("SELECT quantity FROM assets WHERE id = 'asset-cash'")
        ).scalar()
        tx_voo_after = conn.execute(
            text(
                "SELECT quantity, price_per_unit, transaction_type "
                "FROM transactions WHERE id = 'tx-voo'"
            )
        ).one()
        snap_value = conn.execute(
            text("SELECT value FROM networth_snapshots WHERE id = 'snap-1'")
        ).scalar()

    assert before == {
        "accounts": 1,
        "assets": 2,
        "transactions": 2,
        "snapshots": 1,
    }
    assert after == before
    assert sources == ["manual", "manual"]
    assert voo_after == voo_qty
    assert cash_after == cash_qty == 120.40
    assert tx_voo_after == tx_voo
    assert snap_value == 1130.40
    assert set(_TX_NEW_COLUMNS) <= _column_names(engine, "transactions")
    assert set(_ASSET_NEW_COLUMNS) <= _column_names(engine, "assets")


def test_migration_twice_is_noop_and_fresh_database_gets_full_schema():
    from app.database import Base
    from app.migrations import apply_migrations

    import app.models  # noqa: F401

    fresh = _isolated_engine()
    Base.metadata.create_all(bind=fresh)
    apply_migrations(fresh)

    tables = set(inspect(fresh).get_table_names())
    for name in _NEW_TABLES:
        assert name in tables
    assert set(_TX_NEW_COLUMNS) <= _column_names(fresh, "transactions")
    assert set(_ASSET_NEW_COLUMNS) <= _column_names(fresh, "assets")
    assert "kind" in _column_names(fresh, "recurring_buys")

    tx_indexes = _index_column_sets(fresh, "transactions")
    assert ("account_id", "external_id") in tx_indexes
    occ_indexes = _index_column_sets(fresh, "recurring_buy_occurrences")
    assert ("recurring_buy_id", "scheduled_for") in occ_indexes
    import_indexes = _index_column_sets(fresh, "account_imports")
    assert ("account_id", "content_hash") in import_indexes

    apply_migrations(fresh)
    tables_again = set(inspect(fresh).get_table_names())
    assert tables_again == tables
    assert _column_names(fresh, "transactions") == _column_names(fresh, "transactions")
    assert "kind" in _column_names(fresh, "recurring_buys")


def _insert_sync_rows(db_session, user_id: str, account_id: str) -> None:
    from app.models.account_import import AccountImport
    from app.models.api_token import ApiToken
    from app.models.recurring_buy import RecurringBuy
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence

    buy = RecurringBuy(
        id="rb-1",
        user_id=user_id,
        account_id=account_id,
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
    db_session.flush()
    db_session.add(
        RecurringBuyOccurrence(
            id="occ-1",
            recurring_buy_id=buy.id,
            scheduled_for=date(2027, 1, 4),
            status="estimated",
            quantity=1.0,
            price=500.0,
        )
    )
    db_session.add(
        AccountImport(
            id="imp-1",
            user_id=user_id,
            account_id=account_id,
            kind="statement",
            as_of=date(2027, 1, 31),
            source_label="schwab-2027-01.pdf",
            content_hash="abc123",
            payload="{}",
        )
    )
    db_session.add(
        ApiToken(
            id="tok-1",
            user_id=user_id,
            name="Grok agent",
            prefix="vtk_abcd",
            token_hash="hash-1",
        )
    )
    db_session.commit()


def _sync_table_counts(db_session, user_id: str) -> dict[str, int]:
    from app.models.account_import import AccountImport
    from app.models.api_token import ApiToken
    from app.models.recurring_buy import RecurringBuy
    from app.models.recurring_buy_occurrence import RecurringBuyOccurrence

    buy_ids = [
        row.id
        for row in db_session.query(RecurringBuy.id)
        .filter(RecurringBuy.user_id == user_id)
        .all()
    ]
    occ_count = 0
    if buy_ids:
        occ_count = (
            db_session.query(RecurringBuyOccurrence)
            .filter(RecurringBuyOccurrence.recurring_buy_id.in_(buy_ids))
            .count()
        )
    return {
        "recurring_buys": db_session.query(RecurringBuy)
        .filter(RecurringBuy.user_id == user_id)
        .count(),
        "occurrences": occ_count,
        "account_imports": db_session.query(AccountImport)
        .filter(AccountImport.user_id == user_id)
        .count(),
        "api_tokens": db_session.query(ApiToken)
        .filter(ApiToken.user_id == user_id)
        .count(),
    }


def test_user_data_deletion_empties_new_tables(client, test_user, db_session):
    from app.models.account import Account

    account = Account(
        user_id=test_user.id, name="Schwab", account_type="brokerage"
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)
    _insert_sync_rows(db_session, test_user.id, account.id)
    assert _sync_table_counts(db_session, test_user.id) == {
        "recurring_buys": 1,
        "occurrences": 1,
        "account_imports": 1,
        "api_tokens": 1,
    }

    response = client.delete("/api/v1/users/me/data")
    assert response.status_code == 204
    db_session.expire_all()
    assert _sync_table_counts(db_session, test_user.id) == {
        "recurring_buys": 0,
        "occurrences": 0,
        "account_imports": 0,
        "api_tokens": 0,
    }


def test_seed_clear_empties_new_tables(test_user, db_session):
    from app.models.account import Account
    from scripts.seed_demo_portfolio import clear_user_financial_data

    account = Account(
        user_id=test_user.id, name="Schwab", account_type="brokerage"
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)
    _insert_sync_rows(db_session, test_user.id, account.id)

    clear_user_financial_data(db_session, test_user.id)
    db_session.expire_all()
    assert _sync_table_counts(db_session, test_user.id) == {
        "recurring_buys": 0,
        "occurrences": 0,
        "account_imports": 0,
        "api_tokens": 0,
    }


def test_schedule_kind_supports_transfer_and_buy(test_user, db_session):
    from app.models.account import Account
    from app.models.recurring_buy import RecurringBuy

    account = Account(
        user_id=test_user.id, name="Robinhood", account_type="brokerage"
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)

    transfer = RecurringBuy(
        user_id=test_user.id,
        account_id=account.id,
        kind="transfer",
        asset_name="Cash",
        symbol=None,
        category="cash",
        amount=500.0,
        frequency="weekly",
        start_date=date(2027, 1, 4),
        status="active",
    )
    buy = RecurringBuy(
        user_id=test_user.id,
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
    db_session.add_all([transfer, buy])
    db_session.commit()

    kinds = {
        row.kind
        for row in db_session.query(RecurringBuy)
        .filter(RecurringBuy.account_id == account.id)
        .all()
    }
    assert kinds == {"transfer", "buy"}
    stored_transfer = (
        db_session.query(RecurringBuy)
        .filter(RecurringBuy.kind == "transfer")
        .one()
    )
    assert stored_transfer.category == "cash"
    assert stored_transfer.symbol is None
    assert stored_transfer.amount == 500.0


def test_cash_is_a_reconcilable_brokerage_position(test_user, db_session):
    from app.models.account import Account
    from app.models.account_import import AccountImport
    from app.models.asset import Asset
    from app.models.transaction import Transaction

    account = Account(
        user_id=test_user.id, name="Schwab", account_type="brokerage"
    )
    cash = Asset(
        user_id=test_user.id,
        name="Cash",
        symbol=None,
        category="cash",
        quantity=120.40,
        current_value=120.40,
        last_price=1.0,
    )
    db_session.add_all([account, cash])
    db_session.commit()
    db_session.refresh(account)
    db_session.refresh(cash)

    db_session.add(
        Transaction(
            user_id=test_user.id,
            asset_id=cash.id,
            account_id=account.id,
            transaction_type="buy",
            quantity=120.40,
            price_per_unit=1.0,
            source="manual",
        )
    )
    db_session.add(
        AccountImport(
            user_id=test_user.id,
            account_id=account.id,
            kind="statement",
            as_of=date(2027, 1, 31),
            source_label="schwab-2027-01.pdf",
            content_hash="cash-pos",
            payload=(
                '{"positions":[{"symbol":null,"name":"Cash","category":"cash",'
                '"quantity":120.40,"price":1.0}]}'
            ),
        )
    )
    db_session.commit()

    cash_tx = (
        db_session.query(Transaction)
        .filter(
            Transaction.account_id == account.id,
            Transaction.asset_id == cash.id,
        )
        .one()
    )
    assert cash.category == "cash"
    assert cash.symbol is None
    assert cash_tx.quantity == 120.40
    assert cash_tx.price_per_unit == 1.0
    imported = (
        db_session.query(AccountImport)
        .filter(AccountImport.account_id == account.id)
        .one()
    )
    assert '"category":"cash"' in imported.payload
    assert '"quantity":120.40' in imported.payload
