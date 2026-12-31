"""
Ledger of scheduled occurrences so a deleted or superseded estimate is not
created again.
"""

import uuid

from sqlalchemy import Column, Date, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import relationship

from app.database import Base


class RecurringBuyOccurrence(Base):
    __tablename__ = "recurring_buy_occurrences"
    __table_args__ = (
        UniqueConstraint(
            "recurring_buy_id",
            "scheduled_for",
            name="uq_recurring_buy_occurrence_buy_date",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    recurring_buy_id = Column(
        String, ForeignKey("recurring_buys.id"), nullable=False, index=True
    )
    scheduled_for = Column(Date, nullable=False)
    status = Column(
        String, nullable=False
    )  # estimated, pending_price, superseded, skipped
    quantity = Column(Float, nullable=True)
    price = Column(Float, nullable=True)
    transaction_id = Column(
        String,
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
    )

    recurring_buy = relationship("RecurringBuy", back_populates="occurrences")
