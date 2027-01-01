"""
Per-account positions derived from transactions.

`Asset` is one row per user, symbol, and category, so an account's holdings
are the signed sum of that account's transactions grouped by asset.
Dates compare as UTC calendar dates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session, joinedload

from app.models.asset import Asset
from app.models.transaction import Transaction

QTY_EPS = 1e-9


@dataclass(frozen=True)
class Position:
    asset_id: str
    symbol: str | None
    name: str
    category: str
    quantity: float


def utc_calendar_date(value: datetime | date | str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        raw = value.replace("Z", "+00:00")
        if "T" not in raw and len(raw) == 10:
            return date.fromisoformat(raw)
        value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.date()


def utc_datetime(value: datetime | date | str) -> datetime:
    if isinstance(value, str):
        raw = value.replace("Z", "+00:00")
        if "T" not in raw and len(raw) == 10:
            parsed_date = date.fromisoformat(raw)
            return datetime(
                parsed_date.year,
                parsed_date.month,
                parsed_date.day,
                23,
                59,
                59,
                tzinfo=timezone.utc,
            )
        value = datetime.fromisoformat(raw)
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime(
            value.year, value.month, value.day, 23, 59, 59, tzinfo=timezone.utc
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def as_of_timestamp(as_of: date | str) -> datetime:
    day = utc_calendar_date(as_of)
    return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)


def signed_quantity(transaction_type: str, quantity: float) -> float:
    if transaction_type == "buy":
        return quantity
    return -quantity


def account_transactions(
    db: Session,
    account_id: str,
    *,
    as_of: date | str | None = None,
) -> list[Transaction]:
    rows = (
        db.query(Transaction)
        .options(joinedload(Transaction.asset))
        .filter(Transaction.account_id == account_id)
        .all()
    )
    if as_of is None:
        return rows
    cutoff = utc_calendar_date(as_of)
    return [row for row in rows if utc_calendar_date(row.date) <= cutoff]


def account_positions(
    db: Session,
    account_id: str,
    *,
    as_of: date | str | None = None,
) -> list[Position]:
    totals: dict[str, float] = {}
    assets: dict[str, Asset] = {}
    for row in account_transactions(db, account_id, as_of=as_of):
        totals[row.asset_id] = totals.get(row.asset_id, 0.0) + signed_quantity(
            row.transaction_type, row.quantity
        )
        if row.asset is not None:
            assets[row.asset_id] = row.asset
        elif row.asset_id not in assets:
            asset = db.query(Asset).filter(Asset.id == row.asset_id).first()
            if asset is not None:
                assets[row.asset_id] = asset

    positions: list[Position] = []
    for asset_id, quantity in totals.items():
        asset = assets.get(asset_id)
        if asset is None:
            continue
        positions.append(
            Position(
                asset_id=asset.id,
                symbol=asset.symbol,
                name=asset.name,
                category=asset.category,
                quantity=quantity,
            )
        )
    positions.sort(key=lambda pos: (pos.category, pos.symbol or "", pos.name))
    return positions


def position_quantity(
    db: Session,
    account_id: str,
    asset_id: str,
    *,
    as_of: date | str | None = None,
) -> float:
    total = 0.0
    for row in account_transactions(db, account_id, as_of=as_of):
        if row.asset_id == asset_id:
            total += signed_quantity(row.transaction_type, row.quantity)
    return total
