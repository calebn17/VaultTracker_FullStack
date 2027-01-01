"""
Shared helpers for keeping Asset rows and NetWorthSnapshot rows aligned with
transactions.

Routers and TransactionService both use these so mark-to-market and snapshot
rules stay in one place.
"""

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.asset import Asset
from app.models.household_membership import HouseholdMembership
from app.models.household_networth_snapshot import HouseholdNetWorthSnapshot
from app.models.networth_snapshot import NetWorthSnapshot
from app.models.transaction import Transaction


def _household_total_net_worth(db: Session, household_id: str) -> float:
    """Sum each member's asset ``current_value`` (same basis as per-user snapshots)."""
    member_ids = [
        m.user_id
        for m in db.query(HouseholdMembership)
        .filter(HouseholdMembership.household_id == household_id)
        .all()
    ]
    if not member_ids:
        return 0.0
    assets = db.query(Asset).filter(Asset.user_id.in_(member_ids)).all()
    return sum(a.current_value or 0.0 for a in assets)


def _sync_household_networth_snapshot(
    db: Session, user_id: str, when: datetime
) -> None:
    """
    If the user is in a household, upsert a HouseholdNetWorthSnapshot at `when`
    with the combined member total (same timestamp as the triggering user row).

    ``HouseholdNetWorthSnapshot.date`` is ``DateTime(timezone=True)``, not a
    calendar date type: it intentionally stores the same UTC instant as the
    sibling ``NetWorthSnapshot`` row so upserts align on backdated trades and
    chart aggregation stays consistent with per-user history.
    """
    membership = (
        db.query(HouseholdMembership)
        .filter(HouseholdMembership.user_id == user_id)
        .first()
    )
    if membership is None:
        return
    hid = membership.household_id
    total = _household_total_net_worth(db, hid)
    existing = (
        db.query(HouseholdNetWorthSnapshot)
        .filter(
            HouseholdNetWorthSnapshot.household_id == hid,
            HouseholdNetWorthSnapshot.date == when,
        )
        .first()
    )
    if existing is not None:
        existing.value = total
    else:
        db.add(
            HouseholdNetWorthSnapshot(
                household_id=hid,
                date=when,
                value=total,
            )
        )


def record_networth_snapshot(
    db: Session,
    user_id: str,
    *,
    snapshot_at: datetime | None = None,
) -> None:
    """
    Sum current_value across all user assets and save a NetWorthSnapshot.
    Called after every transaction write so the chart always has fresh data.

    snapshot_at: Time for this snapshot row (UTC). Defaults to "now" (e.g. price
    refresh, delete). Pass the transaction's trade date after create/update so
    backdated trades produce distinct points on the net-worth chart.
    """
    assets = db.query(Asset).filter(Asset.user_id == user_id).all()
    net_worth = sum(a.current_value or 0.0 for a in assets)
    when = snapshot_at if snapshot_at is not None else datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    else:
        when = when.astimezone(timezone.utc)
    snapshot = NetWorthSnapshot(user_id=user_id, value=net_worth, date=when)
    db.add(snapshot)
    _sync_household_networth_snapshot(db, user_id, when)


def _as_utc(when: datetime | None) -> datetime:
    if when is None:
        return datetime.now(timezone.utc)
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def maybe_update_last_price(
    asset: Asset,
    price: float,
    priced_at: datetime | None = None,
) -> None:
    """Keep last_price at the newest known quote or trade."""
    if price is None or price <= 0:
        return
    when = _as_utc(priced_at)
    current_at = asset.last_price_at
    if current_at is not None and current_at.tzinfo is None:
        current_at = current_at.replace(tzinfo=timezone.utc)
    elif current_at is not None:
        current_at = current_at.astimezone(timezone.utc)
    if asset.last_price is None or current_at is None or when >= current_at:
        asset.last_price = price
        asset.last_price_at = when


def newest_trade_price(db: Session, asset: Asset) -> tuple[float, datetime] | None:
    """Return the newest remaining trade price for an asset, if any."""
    rows = db.query(Transaction).filter(Transaction.asset_id == asset.id).all()
    newest: Transaction | None = None
    newest_at: datetime | None = None
    for row in rows:
        when = _as_utc(row.date)
        if newest_at is None or when >= newest_at:
            newest = row
            newest_at = when
    if newest is None or newest_at is None:
        return None
    return newest.price_per_unit, newest_at


def sync_last_price_from_ledger(db: Session, asset: Asset) -> None:
    """Fill an empty last_price from the newest trade; never move it backwards."""
    newest = newest_trade_price(db, asset)
    if newest is None:
        return
    price, when = newest
    if asset.last_price is None or asset.last_price_at is None:
        maybe_update_last_price(asset, price, when)


def mark_price_for(asset: Asset, fallback: float) -> float:
    if asset.last_price is not None:
        return asset.last_price
    return fallback


def revalue_asset(asset: Asset, fallback_price: float) -> None:
    asset.current_value = (asset.quantity or 0.0) * mark_price_for(
        asset, fallback_price
    )
    asset.last_updated = datetime.now(timezone.utc)


def recompute_asset_from_transactions(db: Session, asset: Asset) -> None:
    """Set quantity from the transaction ledger and revalue at the newest price."""
    rows = db.query(Transaction).filter(Transaction.asset_id == asset.id).all()
    quantity = 0.0
    latest_price = asset.last_price
    latest_at: datetime | None = None
    for row in rows:
        if row.transaction_type == "buy":
            quantity += row.quantity
        else:
            quantity -= row.quantity
        when = _as_utc(row.date)
        if latest_at is None or when >= latest_at:
            latest_at = when
            if asset.last_price is None:
                latest_price = row.price_per_unit
    if asset.last_price is None and latest_price is not None and latest_at is not None:
        maybe_update_last_price(asset, latest_price, latest_at)
    asset.quantity = quantity
    fallback = latest_price if latest_price is not None else 0.0
    revalue_asset(asset, fallback)


def update_asset_from_transaction(
    db: Session,
    asset: Asset,
    transaction_type: str,
    quantity: float,
    price_per_unit: float,
    is_reversal: bool = False,
    priced_at: datetime | None = None,
) -> None:
    """
    Adjust an asset's quantity and recompute its current_value after a transaction.

    Pass `is_reversal=True` to undo the effect of an existing transaction (used
    during updates and deletes). After adjusting quantity, current_value is set to
    `quantity * price_per_unit` — mark-to-market, not a running cost-basis sum.
    A newer write updates last_price; a backdated write revalues at last_price
    when that quote is newer.
    """
    if is_reversal:
        if transaction_type == "buy":
            asset.quantity -= quantity
        else:
            asset.quantity += quantity
        revalue_asset(asset, price_per_unit)
        return

    if transaction_type == "buy":
        asset.quantity += quantity
    else:
        asset.quantity -= quantity

    if asset.last_price is None:
        db.flush()
        sync_last_price_from_ledger(db, asset)
    maybe_update_last_price(asset, price_per_unit, priced_at)
    revalue_asset(asset, price_per_unit)


def is_empty_position(asset: Asset) -> bool:
    """
    True when quantity and mark-to-market value are both zero (no visible holding).
    """
    return abs(asset.quantity or 0.0) < 1e-9 and abs(asset.current_value or 0.0) < 1e-9
