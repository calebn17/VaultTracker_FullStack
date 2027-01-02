"""
Shared helpers for keeping Asset rows and NetWorthSnapshot rows aligned with
transactions.

Routers and TransactionService both use these so mark-to-market and snapshot
rules stay in one place.
"""

from datetime import date, datetime, timedelta, timezone
from math import isclose

from sqlalchemy.orm import Session

from app.models.asset import Asset
from app.models.household_membership import HouseholdMembership
from app.models.household_networth_snapshot import HouseholdNetWorthSnapshot
from app.models.networth_snapshot import NetWorthSnapshot
from app.models.transaction import Transaction
from app.services.positions import as_of_timestamp, utc_calendar_date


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


def price_rank(when: datetime) -> tuple:
    """
    Order price observations by UTC day, then statements before trades and quotes.

    A statement is stamped at the last second of its date, but any trade or quote
    from that date beats it, whichever was recorded first.
    """
    day = when.date()
    return day, when != as_of_timestamp(day), when


def _trade_time(when: datetime | None) -> datetime:
    """
    UTC time of a trade or quote, kept off the stamp reserved for statements.

    Date-only imports land on that stamp, so they move just before it.
    """
    when = _as_utc(when)
    if when == as_of_timestamp(when.date()):
        when -= timedelta(microseconds=1)
    return when


def maybe_update_last_price(
    asset: Asset,
    price: float,
    priced_at: datetime | None = None,
    *,
    from_statement: bool = False,
) -> None:
    """
    Keep last_price at the newest known quote, trade, or statement price.

    A statement price must be dated `as_of_timestamp(as_of)`.
    """
    if price is None or price <= 0:
        return
    when = _as_utc(priced_at) if from_statement else _trade_time(priced_at)
    if (
        asset.last_price is None
        or asset.last_price_at is None
        or price_rank(when) >= price_rank(_as_utc(asset.last_price_at))
    ):
        asset.last_price = price
        asset.last_price_at = when


def newest_trade_price(
    db: Session,
    asset: Asset,
    *,
    as_of: date | None = None,
    matching: float | None = None,
) -> tuple[float, datetime] | None:
    """
    Return the newest remaining trade price for an asset, if any, optionally
    ignoring trades after `as_of` or at a price other than `matching`.

    Adjustments are skipped: their price is derived, not observed.
    """
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.asset_id == asset.id,
            Transaction.source != "adjustment",
            Transaction.price_per_unit > 0,
        )
        .all()
    )
    newest: Transaction | None = None
    newest_at: datetime | None = None
    for row in rows:
        if as_of is not None and utc_calendar_date(row.date) > as_of:
            continue
        if matching is not None and not isclose(row.price_per_unit, matching):
            continue
        when = _trade_time(row.date)
        if newest_at is None or when >= newest_at:
            newest = row
            newest_at = when
    if newest is None or newest_at is None:
        return None
    return newest.price_per_unit, newest_at


def fill_missing_last_price(db: Session, asset: Asset) -> None:
    """
    Give an asset valued before last_price existed its known price and date.

    Call this before changing quantity or value, or storing another price. The
    value per unit is dated by the trade that set it. If no trade has that
    price, it came from a quote, dated by the asset's last update. An asset with
    no value falls back to its newest trade.
    """
    if asset.last_price is not None:
        return
    unit_value = _unit_value(asset)
    if unit_value > 0:
        trade = newest_trade_price(db, asset, matching=unit_value)
        when = trade[1] if trade else asset.last_updated
        maybe_update_last_price(asset, unit_value, when)
        return
    newest = newest_trade_price(db, asset)
    if newest is not None:
        maybe_update_last_price(asset, *newest)


def _unit_value(asset: Asset) -> float:
    return (asset.current_value or 0.0) / asset.quantity if asset.quantity else 0.0


def mark_price_for(asset: Asset, fallback: float) -> float:
    if asset.last_price is not None:
        return asset.last_price
    return fallback


def revalue_asset(asset: Asset, fallback_price: float) -> None:
    asset.current_value = (asset.quantity or 0.0) * mark_price_for(
        asset, fallback_price
    )
    asset.last_updated = datetime.now(timezone.utc)


def apply_quantity_change(db: Session, asset: Asset, delta: float) -> None:
    """
    Move quantity by `delta` and revalue at the newest known price.

    The asset may hold a balance that no transaction explains, so quantity is
    never rebuilt from the ledger.
    """
    fill_missing_last_price(db, asset)
    asset.quantity = (asset.quantity or 0.0) + delta
    revalue_asset(asset, 0.0)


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
    db.flush()
    fill_missing_last_price(db, asset)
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

    maybe_update_last_price(asset, price_per_unit, priced_at)
    revalue_asset(asset, price_per_unit)


def is_empty_position(asset: Asset) -> bool:
    """
    True when quantity and mark-to-market value are both zero (no visible holding).
    """
    return abs(asset.quantity or 0.0) < 1e-9 and abs(asset.current_value or 0.0) < 1e-9
