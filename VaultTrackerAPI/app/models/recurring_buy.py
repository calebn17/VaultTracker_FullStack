"""
SQLAlchemy model for a recurring brokerage schedule.

`kind` is `transfer` (outside money in, estimated cash) or `buy` (spend that
account's cash for shares). Asset description is stored on the row because
deleting an asset's last transaction deletes the asset.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    String,
)
from sqlalchemy.orm import relationship

from app.database import Base


class RecurringBuy(Base):
    __tablename__ = "recurring_buys"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('transfer', 'buy')",
            name="ck_recurring_buys_kind",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, ForeignKey("users.id"), nullable=False, index=True)
    account_id = Column(String, ForeignKey("accounts.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)  # transfer, buy
    asset_name = Column(String, nullable=False)
    symbol = Column(String, nullable=True)
    category = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    frequency = Column(String, nullable=False)  # weekly, biweekly, semimonthly, monthly
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=True)
    status = Column(String, nullable=False, default="active")  # active, paused, ended
    created_at = Column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    user = relationship("User", back_populates="recurring_buys")
    account = relationship("Account", back_populates="recurring_buys")
    occurrences = relationship(
        "RecurringBuyOccurrence",
        back_populates="recurring_buy",
        cascade="all, delete-orphan",
    )
