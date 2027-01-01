"""
Statement and activity reconciliation for one account.

Checkpoints replay in statement-date order. Adjustments are derived rows,
rebuilt from the affected date forward. Callers own the database transaction:
these functions flush and do not commit.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.account_import import AccountImport
from app.models.asset import Asset
from app.models.recurring_buy_occurrence import RecurringBuyOccurrence
from app.models.transaction import Transaction
from app.models.user import User
from app.services.asset_sync import (
    newest_trade_price,
    recompute_asset_from_transactions,
)
from app.services.positions import (
    QTY_EPS,
    account_positions,
    as_of_timestamp,
    utc_calendar_date,
    utc_datetime,
)

_SYMBOL_CATEGORIES = frozenset({"crypto", "stocks", "retirement"})


@dataclass
class ReconcileResult:
    estimates_removed: int = 0
    transactions_added: int = 0
    transaction_ids: list[str] = field(default_factory=list)
    adjustments: list[dict] = field(default_factory=list)
    positions: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    import_id: str | None = None


def apply_statement(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
) -> ReconcileResult:
    as_of = utc_calendar_date(payload["as_of"])
    touched = _account_asset_ids(db, account.id)
    import_row = _persist_import(db, user, account, payload, kind="statement")
    removed = _delete_estimates(
        db,
        account.id,
        start=None,
        end=as_of,
    )
    added_ids = _insert_import_transactions(
        db, user, account, payload.get("transactions") or [], import_row.id
    )
    _store_resolved_positions(db, user, payload)
    replay_checkpoints(db, user, account)
    _recompute_assets(db, user.id, touched | _account_asset_ids(db, account.id))
    db.flush()
    result = _result(
        db,
        account.id,
        estimates_removed=removed,
        transaction_ids=added_ids,
        import_id=import_row.id,
        as_of=as_of,
    )
    result.warnings.extend(_duplicate_position_warnings(payload))
    return result


def apply_activity(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
) -> ReconcileResult:
    as_of = utc_calendar_date(payload["as_of"])
    period_start = utc_calendar_date(payload["period_start"])
    touched = _account_asset_ids(db, account.id)
    import_row = _persist_import(db, user, account, payload, kind="activity")
    removed = _delete_estimates(
        db,
        account.id,
        start=period_start,
        end=as_of,
    )
    added_ids = _insert_import_transactions(
        db, user, account, payload.get("transactions") or [], import_row.id
    )
    replay_checkpoints(db, user, account, from_date=period_start)
    _recompute_assets(db, user.id, touched | _account_asset_ids(db, account.id))
    db.flush()
    return _result(
        db,
        account.id,
        estimates_removed=removed,
        transaction_ids=added_ids,
        import_id=import_row.id,
        as_of=as_of,
    )


def on_manual_write(
    db: Session,
    user: User,
    account_ids: list[str],
    dates: list[datetime | date | str],
) -> bool:
    """Rebuild adjustments when a manual write lands on or before a checkpoint."""
    if not account_ids or not dates:
        return False
    earliest = min(utc_calendar_date(value) for value in dates)
    seen: set[str] = set()
    rebuilt = False
    for account_id in account_ids:
        if not account_id or account_id in seen:
            continue
        seen.add(account_id)
        account = (
            db.query(Account)
            .filter(Account.id == account_id, Account.user_id == user.id)
            .first()
        )
        if account is None:
            continue
        if _checkpoint_covers(db, account.id, earliest):
            touched = _account_asset_ids(db, account.id)
            replay_checkpoints(db, user, account, from_date=earliest)
            _recompute_assets(db, user.id, touched | _account_asset_ids(db, account.id))
            rebuilt = True
    if rebuilt:
        db.flush()
    return rebuilt


def replay_checkpoints(
    db: Session,
    user: User,
    account: Account,
    *,
    from_date: date | None = None,
) -> None:
    statements = _statement_imports(db, account.id)
    if from_date is not None:
        affecting = [row for row in statements if row.as_of >= from_date]
        if not affecting:
            return
        rebuild_from = min(row.as_of for row in affecting)
        statements = [row for row in statements if row.as_of >= rebuild_from]
        _delete_adjustments(db, account.id, start=rebuild_from)
    else:
        _delete_adjustments(db, account.id, start=None)

    for row in statements:
        payload = json.loads(row.payload) if row.payload else {}
        if not isinstance(payload, dict):
            continue
        if "as_of" not in payload:
            payload = {**payload, "as_of": row.as_of.isoformat()}
        if not payload.get("positions"):
            continue
        _apply_checkpoint_adjustments(db, user, account, payload, row.id)


def _checkpoint_covers(db: Session, account_id: str, on_date: date) -> bool:
    return any(row.as_of >= on_date for row in _statement_imports(db, account_id))


def _statement_imports(db: Session, account_id: str) -> list[AccountImport]:
    rows = (
        db.query(AccountImport)
        .filter(
            AccountImport.account_id == account_id,
            AccountImport.kind == "statement",
        )
        .all()
    )
    latest_by_date: dict[date, AccountImport] = {}
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(
        rows,
        key=lambda item: (item.as_of, _as_utc(item.created_at) or epoch),
    )
    for row in ordered:
        latest_by_date[row.as_of] = row
    return [latest_by_date[key] for key in sorted(latest_by_date)]


def _persist_import(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
    *,
    kind: str,
) -> AccountImport:
    encoded = json.dumps(payload, sort_keys=True, default=str)
    content_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    existing = (
        db.query(AccountImport)
        .filter(
            AccountImport.account_id == account.id,
            AccountImport.content_hash == content_hash,
        )
        .first()
    )
    if existing is not None:
        return existing
    row = AccountImport(
        id=str(uuid.uuid4()),
        user_id=user.id,
        account_id=account.id,
        kind=kind,
        period_start=(
            utc_calendar_date(payload["period_start"])
            if payload.get("period_start")
            else None
        ),
        as_of=utc_calendar_date(payload["as_of"]),
        source_label=str(payload.get("source_label") or kind),
        content_hash=content_hash,
        payload=encoded,
        total_value=payload.get("total_value"),
    )
    db.add(row)
    db.flush()
    return row


def _delete_estimates(
    db: Session,
    account_id: str,
    *,
    start: date | None,
    end: date,
) -> int:
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.account_id == account_id,
            Transaction.source == "estimate",
        )
        .all()
    )
    removed_ids: list[str] = []
    for row in rows:
        day = utc_calendar_date(row.date)
        if day > end:
            continue
        if start is not None and day < start:
            continue
        removed_ids.append(row.id)
        db.delete(row)
    if removed_ids:
        occurrences = (
            db.query(RecurringBuyOccurrence)
            .filter(RecurringBuyOccurrence.transaction_id.in_(removed_ids))
            .all()
        )
        for occurrence in occurrences:
            occurrence.status = "superseded"
            occurrence.transaction_id = None
    db.flush()
    return len(removed_ids)


def _delete_adjustments(
    db: Session,
    account_id: str,
    *,
    start: date | None,
) -> None:
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.account_id == account_id,
            Transaction.source == "adjustment",
        )
        .all()
    )
    for row in rows:
        if start is not None and utc_calendar_date(row.date) < start:
            continue
        db.delete(row)
    db.flush()


def _insert_import_transactions(
    db: Session,
    user: User,
    account: Account,
    transactions: list[dict],
    import_id: str,
) -> list[str]:
    added: list[str] = []
    for item in transactions:
        external_id = item.get("external_id")
        if external_id:
            duplicate = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == account.id,
                    Transaction.external_id == external_id,
                )
                .first()
            )
            if duplicate is not None:
                continue
        asset = resolve_asset(
            db,
            user,
            symbol=item.get("symbol"),
            name=item.get("name") or item.get("asset_name") or "",
            category=item["category"],
        )
        when = utc_datetime(item.get("date") or datetime.now(timezone.utc))
        row = Transaction(
            id=str(uuid.uuid4()),
            user_id=user.id,
            asset_id=asset.id,
            account_id=account.id,
            transaction_type=str(item.get("transaction_type") or "buy").lower(),
            quantity=float(item["quantity"]),
            price_per_unit=float(
                item.get("price_per_unit") or item.get("price") or 0.0
            ),
            date=when,
            source="import",
            import_id=import_id,
            external_id=external_id,
        )
        db.add(row)
        added.append(row.id)
    db.flush()
    return added


def _store_resolved_positions(db: Session, user: User, payload: dict) -> None:
    as_of = utc_calendar_date(payload["as_of"])
    priced_at = as_of_timestamp(as_of)
    for item in payload.get("positions") or []:
        asset = resolve_asset(
            db,
            user,
            symbol=item.get("symbol"),
            name=item.get("name") or "",
            category=item["category"],
        )
        price = item.get("price")
        if price is not None:
            _maybe_set_statement_price(asset, float(price), priced_at)


def _apply_checkpoint_adjustments(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
    import_id: str,
) -> None:
    as_of = utc_calendar_date(payload["as_of"])
    when = as_of_timestamp(as_of)
    targets: dict[str, tuple[Asset, float, float]] = {}
    for item in payload.get("positions") or []:
        asset = resolve_asset(
            db,
            user,
            symbol=item.get("symbol"),
            name=item.get("name") or "",
            category=item["category"],
        )
        raw_price = item.get("price")
        price = float(raw_price) if raw_price is not None else None
        quantity = float(item["quantity"])
        if asset.id in targets:
            _, held_qty, previous_price = targets[asset.id]
            quantity += held_qty
            if price is None:
                price = previous_price
        targets[asset.id] = (asset, quantity, price)
        if price is not None:
            _maybe_set_statement_price(asset, price, when)

    current = {
        pos.asset_id: pos for pos in account_positions(db, account.id, as_of=as_of)
    }
    asset_ids = set(targets) | set(current)
    for asset_id in asset_ids:
        if asset_id in targets:
            asset, target_qty, price = targets[asset_id]
            if price is None:
                price = _adjustment_price(db, asset, None)
        else:
            asset = db.query(Asset).filter(Asset.id == asset_id).one()
            target_qty = 0.0
            price = _adjustment_price(db, asset, None)
        held = current[asset_id].quantity if asset_id in current else 0.0
        delta = target_qty - held
        if abs(delta) <= QTY_EPS:
            continue
        side = "buy" if delta > 0 else "sell"
        row = Transaction(
            id=str(uuid.uuid4()),
            user_id=user.id,
            asset_id=asset.id,
            account_id=account.id,
            transaction_type=side,
            quantity=abs(delta),
            price_per_unit=price if price > 0 else 1.0,
            date=when,
            source="adjustment",
            import_id=import_id,
        )
        db.add(row)
    db.flush()


def resolve_asset(
    db: Session,
    user: User,
    *,
    symbol: str | None,
    name: str,
    category: str,
) -> Asset:
    query = db.query(Asset).filter(Asset.user_id == user.id)
    if category in _SYMBOL_CATEGORIES and symbol:
        asset = query.filter(Asset.symbol == symbol, Asset.category == category).first()
    else:
        asset = query.filter(Asset.name == name, Asset.category == category).first()
    if asset is not None:
        return asset
    asset = Asset(
        id=str(uuid.uuid4()),
        user_id=user.id,
        name=name or (symbol or category),
        symbol=symbol,
        category=category,
        quantity=0.0,
        current_value=0.0,
    )
    db.add(asset)
    db.flush()
    return asset


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_statement_stamp(when: datetime) -> bool:
    stamp = _as_utc(when)
    return stamp.hour == 23 and stamp.minute == 59 and stamp.second == 59


def _maybe_set_statement_price(asset: Asset, price: float, priced_at: datetime) -> None:
    """Apply a statement price from the statement date, not from wall-clock now.

    A live quote or trade on the same UTC date wins, because a statement is
    stamped at the end of its date. A later statement date replaces an older
    price. An earlier statement date never replaces a newer price. A corrected
    statement on the same date replaces the earlier statement price.
    """
    if price <= 0:
        return
    stamp = _as_utc(priced_at)
    current_at = _as_utc(asset.last_price_at)
    if asset.last_price is None or current_at is None:
        asset.last_price = price
        asset.last_price_at = stamp
        return
    statement_day = stamp.date()
    current_day = current_at.date()
    if statement_day < current_day:
        return
    if statement_day > current_day:
        asset.last_price = price
        asset.last_price_at = stamp
        return
    if _is_statement_stamp(current_at) and stamp >= current_at:
        asset.last_price = price
        asset.last_price_at = stamp


def _adjustment_price(
    db: Session, asset: Asset, statement_price: float | None
) -> float:
    if statement_price is not None and statement_price > 0:
        return statement_price
    if asset.last_price is not None and asset.last_price > 0:
        return asset.last_price
    newest = newest_trade_price(db, asset)
    if newest is not None and newest[0] > 0:
        return newest[0]
    return 1.0


def _account_asset_ids(db: Session, account_id: str) -> set[str]:
    return {
        row.asset_id
        for row in db.query(Transaction)
        .filter(Transaction.account_id == account_id)
        .all()
    }


def _recompute_assets(db: Session, user_id: str, asset_ids: set[str]) -> None:
    if not asset_ids:
        return
    assets = (
        db.query(Asset).filter(Asset.user_id == user_id, Asset.id.in_(asset_ids)).all()
    )
    for asset in assets:
        recompute_asset_from_transactions(db, asset)


def _duplicate_position_warnings(payload: dict) -> list[str]:
    seen: dict[tuple[str, str, str], int] = {}
    warnings: list[str] = []
    for item in payload.get("positions") or []:
        key = (
            str(item.get("category") or ""),
            str(item.get("symbol") or ""),
            str(item.get("name") or ""),
        )
        seen[key] = seen.get(key, 0) + 1
    for key, count in seen.items():
        if count > 1:
            label = key[1] or key[2] or key[0]
            warnings.append(f"summed {count} statement lines for {label}")
    return warnings


def _result(
    db: Session,
    account_id: str,
    *,
    estimates_removed: int,
    transaction_ids: list[str],
    import_id: str,
    as_of: date,
) -> ReconcileResult:
    adjustments = []
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.account_id == account_id,
            Transaction.source == "adjustment",
        )
        .all()
    )
    for row in rows:
        if utc_calendar_date(row.date) != as_of:
            continue
        adjustments.append(
            {
                "id": row.id,
                "asset_id": row.asset_id,
                "transaction_type": row.transaction_type,
                "quantity": row.quantity,
            }
        )
    positions = [
        {
            "asset_id": pos.asset_id,
            "symbol": pos.symbol,
            "name": pos.name,
            "category": pos.category,
            "quantity": pos.quantity,
        }
        for pos in account_positions(db, account_id, as_of=as_of)
    ]
    return ReconcileResult(
        estimates_removed=estimates_removed,
        transactions_added=len(transaction_ids),
        transaction_ids=transaction_ids,
        adjustments=adjustments,
        positions=positions,
        import_id=import_id,
    )
