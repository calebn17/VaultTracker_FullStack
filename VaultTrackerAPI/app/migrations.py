"""
Idempotent additive schema upgrades for SQLite and Postgres.

`create_all` adds new tables but never adds columns to existing ones. This
module inspects the live schema and adds missing columns and indexes. It does
not drop or rewrite existing data.
"""

from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine


def apply_migrations(engine: Engine) -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "transactions" in tables:
        _add_missing_columns(
            engine,
            "transactions",
            {
                "source": "VARCHAR NOT NULL DEFAULT 'manual'",
                "import_id": (
                    "VARCHAR REFERENCES account_imports(id) ON DELETE SET NULL"
                ),
                "external_id": "VARCHAR",
            },
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE transactions SET source = 'manual' "
                    "WHERE source IS NULL OR source = ''"
                )
            )
        _ensure_index(
            engine,
            "transactions",
            "uq_transactions_account_external_id",
            ("account_id", "external_id"),
            unique=True,
        )
        _ensure_import_id_fk(engine)

    if "assets" in tables:
        _add_missing_columns(
            engine,
            "assets",
            {
                "last_price": "FLOAT",
                "last_price_at": last_price_at_ddl(engine),
            },
        )

    if "recurring_buys" in tables:
        _add_missing_columns(
            engine,
            "recurring_buys",
            {"kind": "VARCHAR"},
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE recurring_buys SET kind = 'buy' "
                    "WHERE kind IS NULL OR kind = ''"
                )
            )


def last_price_at_ddl(engine: Engine) -> str:
    """Postgres upgrades must match the model's timezone-aware DateTime."""
    if engine.dialect.name == "postgresql":
        return "TIMESTAMP WITH TIME ZONE"
    return "TIMESTAMP"


def _ensure_import_id_fk(engine: Engine) -> None:
    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    for fk in inspector.get_foreign_keys("transactions"):
        if fk.get("constrained_columns") == ["import_id"]:
            return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE transactions "
                "ADD CONSTRAINT transactions_import_id_fkey "
                "FOREIGN KEY (import_id) REFERENCES account_imports (id) "
                "ON DELETE SET NULL"
            )
        )


def _add_missing_columns(engine: Engine, table: str, columns: dict[str, str]) -> None:
    existing = {col["name"] for col in inspect(engine).get_columns(table)}
    missing = [(name, ddl) for name, ddl in columns.items() if name not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for name, ddl in missing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _ensure_index(
    engine: Engine,
    table: str,
    name: str,
    columns: tuple[str, ...],
    unique: bool,
) -> None:
    inspector = inspect(engine)
    for index in inspector.get_indexes(table):
        same_cols = tuple(index["column_names"]) == columns
        same_name = index.get("name") == name
        if not (same_cols or same_name):
            continue
        if unique and not index.get("unique"):
            with engine.begin() as conn:
                conn.execute(text(f"DROP INDEX IF EXISTS {index['name']}"))
            break
        return
    for constraint in inspector.get_unique_constraints(table):
        if tuple(constraint["column_names"]) == columns:
            return
    cols = ", ".join(columns)
    unique_sql = "UNIQUE " if unique else ""
    with engine.begin() as conn:
        conn.execute(
            text(f"CREATE {unique_sql}INDEX IF NOT EXISTS {name} ON {table} ({cols})")
        )
