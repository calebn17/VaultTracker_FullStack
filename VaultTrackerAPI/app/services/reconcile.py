"""
Statement and activity reconciliation for one account.

Checkpoints replay in statement-date order. Adjustments are derived rows,
rebuilt from the affected date forward. Callers own the database transaction:
these functions flush and do not commit, and they record no net-worth snapshot.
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
    apply_quantity_change,
    fill_missing_last_price,
    maybe_update_last_price,
    newest_trade_price,
    price_rank,
)
from app.services.positions import (
    QTY_EPS,
    account_positions,
    as_of_timestamp,
    utc_calendar_date,
    utc_datetime,
)

# Transactions need a positive price, so an adjustment for a holding with no known
# price uses this. It never reaches last_price: adjustments are not trade prices.
PLACEHOLDER_PRICE = 1.0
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


@dataclass(frozen=True)
class Checkpoint:
    import_id: str
    as_of: date
    # By asset id: the asset, its statement quantity, and its price if given.
    targets: dict[str, tuple[Asset, float, float | None]]


def apply_statement(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
) -> ReconcileResult:
    as_of = utc_calendar_date(payload["as_of"])
    before = _account_quantities(db, account.id)
    _fill_missing_prices(db, user, before)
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
    line_assets = _resolve_lines(db, user, payload)
    # A resent statement may already have been replaced by a correction.
    in_effect = import_row in _statement_imports(db, account.id)
    if in_effect:
        _store_statement_prices(line_assets, payload, as_of)
    replay_checkpoints(db, user, account)
    _apply_net_change(db, user, account, before)
    db.flush()
    result = _result(
        db,
        account.id,
        estimates_removed=removed,
        transaction_ids=added_ids,
        import_id=import_row.id,
        as_of=as_of,
    )
    if in_effect:
        result.warnings.extend(_line_warnings(line_assets))
    else:
        result.warnings.append(f"a later correction for {as_of} still applies")
    return result


def apply_activity(
    db: Session,
    user: User,
    account: Account,
    payload: dict,
) -> ReconcileResult:
    as_of = utc_calendar_date(payload["as_of"])
    period_start = utc_calendar_date(payload["period_start"])
    before = _account_quantities(db, account.id)
    _fill_missing_prices(db, user, before)
    import_row = _persist_import(db, user, account, payload, kind="activity")
    removed = _delete_estimates(
        db,
        account.id,
        start=period_start,
        end=as_of,
    )
    trades = payload.get("transactions") or []
    added_ids = _insert_import_transactions(db, user, account, trades, import_row.id)
    trade_dates = [
        utc_calendar_date(item["date"]) for item in trades if item.get("date")
    ]
    replay_checkpoints(db, user, account, from_date=min([period_start, *trade_dates]))
    _apply_net_change(db, user, account, before)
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
            before = _account_quantities(db, account.id)
            replay_checkpoints(db, user, account, from_date=earliest)
            _apply_net_change(db, user, account, before)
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
    checkpoints = _checkpoints(db, user, account)
    statement_prices: dict[str, dict[date, float]] = {}
    for checkpoint in checkpoints:
        for asset_id, (_, _, price) in checkpoint.targets.items():
            if price is not None:
                prices = statement_prices.setdefault(asset_id, {})
                prices[checkpoint.as_of] = price

    if from_date is not None:
        checkpoints = [row for row in checkpoints if row.as_of >= from_date]
        if not checkpoints:
            return
    start = checkpoints[0].as_of if from_date is not None else None
    replaced = _delete_adjustments(db, account.id, start=start)
    for checkpoint in checkpoints:
        if checkpoint.targets:
            _apply_checkpoint_adjustments(
                db, user, account, checkpoint, statement_prices, replaced
            )


def _checkpoints(db: Session, user: User, account: Account) -> list[Checkpoint]:
    """Each statement in effect, oldest first, with lines summed by asset."""
    checkpoints: list[Checkpoint] = []
    known: dict[tuple, Asset] = {}
    for row in _statement_imports(db, account.id):
        payload = json.loads(row.payload) if row.payload else {}
        if not isinstance(payload, dict):
            continue
        targets: dict[str, tuple[Asset, float, float | None]] = {}
        lines = payload.get("positions") or []
        for asset, item in zip(_resolve_lines(db, user, payload, known), lines):
            _, quantity, price = targets.get(asset.id, (asset, 0.0, None))
            targets[asset.id] = (
                asset,
                quantity + float(item["quantity"]),
                _line_price(item) or price,
            )
        checkpoints.append(Checkpoint(row.id, row.as_of, targets))
    return checkpoints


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
        key=lambda item: (
            item.as_of,
            utc_datetime(item.created_at) if item.created_at else epoch,
        ),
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
) -> dict[tuple[date, str], float]:
    """Delete adjustments and return their prices.

    A rebuild reuses one only when nothing else gives a price for that date.
    """
    prices: dict[tuple[date, str], float] = {}
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.account_id == account_id,
            Transaction.source == "adjustment",
        )
        .all()
    )
    for row in rows:
        day = utc_calendar_date(row.date)
        if start is not None and day < start:
            continue
        if row.price_per_unit != PLACEHOLDER_PRICE:
            prices[day, row.asset_id] = row.price_per_unit
        db.delete(row)
    db.flush()
    return prices


def _insert_import_transactions(
    db: Session,
    user: User,
    account: Account,
    transactions: list[dict],
    import_id: str,
) -> list[str]:
    added: list[str] = []
    seen_external_ids: set[str] = set()
    for item in transactions:
        external_id = item.get("external_id")
        if external_id:
            if external_id in seen_external_ids:
                continue
            seen_external_ids.add(external_id)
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
        price = float(item.get("price_per_unit") or item.get("price") or 0.0)
        maybe_update_last_price(asset, price, when)
        row = Transaction(
            id=str(uuid.uuid4()),
            user_id=user.id,
            asset_id=asset.id,
            account_id=account.id,
            transaction_type=str(item.get("transaction_type") or "buy").lower(),
            quantity=float(item["quantity"]),
            price_per_unit=price,
            date=when,
            source="import",
            import_id=import_id,
            external_id=external_id,
        )
        db.add(row)
        added.append(row.id)
    db.flush()
    return added


def _resolve_lines(
    db: Session,
    user: User,
    payload: dict,
    known: dict[tuple, Asset] | None = None,
) -> list[Asset]:
    """
    Find or create the asset for each position line, in line order.

    Pass one `known` dict across statements to look each holding up only once.
    """
    known = {} if known is None else known
    assets: list[Asset] = []
    for item in payload.get("positions") or []:
        key = (item.get("symbol"), item.get("name") or "", item["category"])
        if key not in known:
            symbol, name, category = key
            known[key] = resolve_asset(
                db, user, symbol=symbol, name=name, category=category
            )
        assets.append(known[key])
    return assets


def _line_price(item: dict) -> float | None:
    """The line's price, or None when it is missing or not positive."""
    price = float(item.get("price") or 0.0)
    return price if price > 0 else None


def _store_statement_prices(assets: list[Asset], payload: dict, as_of: date) -> None:
    """Record this statement's prices. Unpriced cash counts as 1.0 per unit."""
    for asset, item in zip(assets, payload.get("positions") or []):
        price = _line_price(item)
        if price is None and asset.category == "cash" and asset.last_price is None:
            price = 1.0
        if price is not None:
            maybe_update_last_price(
                asset, price, as_of_timestamp(as_of), from_statement=True
            )


def _apply_checkpoint_adjustments(
    db: Session,
    user: User,
    account: Account,
    checkpoint: Checkpoint,
    statement_prices: dict[str, dict[date, float]],
    replaced_prices: dict[tuple[date, str], float],
) -> None:
    as_of = checkpoint.as_of
    targets = checkpoint.targets
    current = {
        pos.asset_id: pos for pos in account_positions(db, account.id, as_of=as_of)
    }
    asset_ids = set(targets) | set(current)
    for asset_id in asset_ids:
        if asset_id in targets:
            asset, target_qty, price = targets[asset_id]
        else:
            asset = db.query(Asset).filter(Asset.id == asset_id).one()
            target_qty, price = 0.0, None
        held = current[asset_id].quantity if asset_id in current else 0.0
        delta = target_qty - held
        if abs(delta) <= QTY_EPS:
            continue
        side = "buy" if delta > 0 else "sell"
        price = (
            price
            or _price_as_of(db, asset, as_of, statement_prices.get(asset.id, {}))
            or replaced_prices.get((as_of, asset.id))
            or asset.last_price
            or PLACEHOLDER_PRICE
        )
        row = Transaction(
            id=str(uuid.uuid4()),
            user_id=user.id,
            asset_id=asset.id,
            account_id=account.id,
            transaction_type=side,
            quantity=abs(delta),
            price_per_unit=price,
            date=as_of_timestamp(as_of),
            source="adjustment",
            import_id=checkpoint.import_id,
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
        if category != "cash":
            # Cash may be stored as one unit worth the whole balance, while a
            # statement counts dollars, so its old value per unit is no guide.
            fill_missing_last_price(db, asset)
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


def _price_as_of(
    db: Session, asset: Asset, as_of: date, statement_prices: dict[date, float]
) -> float | None:
    """
    The newest price known on a date, from stored trades and statements.

    This is worked out again on each rebuild, so correcting a trade corrects the
    adjustments built from it. Only the latest quote is stored, so a quote
    counts only until a newer price replaces it.
    """
    known = [(as_of_timestamp(day), price) for day, price in statement_prices.items()]
    if asset.last_price and asset.last_price_at:
        known.append((utc_datetime(asset.last_price_at), asset.last_price))
    traded = newest_trade_price(db, asset, as_of=as_of)
    if traded is not None:
        known.append((traded[1], traded[0]))
    known = [item for item in known if item[0].date() <= as_of]
    return max(known, key=lambda item: price_rank(item[0]))[1] if known else None


def _fill_missing_prices(db: Session, user: User, held: dict[str, float]) -> None:
    """Run before estimates are deleted: one may date the value it explains."""
    assets = (
        db.query(Asset)
        .filter(
            Asset.user_id == user.id,
            Asset.id.in_(held),
            Asset.last_price.is_(None),
            Asset.category != "cash",
        )
        .all()
    )
    for asset in assets:
        fill_missing_last_price(db, asset)


def _account_quantities(db: Session, account_id: str) -> dict[str, float]:
    return {pos.asset_id: pos.quantity for pos in account_positions(db, account_id)}


def _apply_net_change(
    db: Session, user: User, account: Account, before: dict[str, float]
) -> None:
    """Move each asset by this account's change in position since `before`."""
    after = _account_quantities(db, account.id)
    assets = (
        db.query(Asset)
        .filter(Asset.user_id == user.id, Asset.id.in_(before.keys() | after.keys()))
        .all()
    )
    for asset in assets:
        delta = after.get(asset.id, 0.0) - before.get(asset.id, 0.0)
        apply_quantity_change(db, asset, delta)


def _line_warnings(assets: list[Asset]) -> list[str]:
    """Flag lines that share one asset, and holdings with no known price."""
    counts: dict[str, int] = {}
    by_id: dict[str, Asset] = {}
    for asset in assets:
        counts[asset.id] = counts.get(asset.id, 0) + 1
        by_id[asset.id] = asset
    warnings: list[str] = []
    for asset_id, asset in by_id.items():
        label = asset.symbol or asset.name
        if counts[asset_id] > 1:
            warnings.append(f"summed {counts[asset_id]} statement lines for {label}")
        if asset.quantity and not asset.current_value:
            warnings.append(f"no price known for {label}; valued at 0")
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
