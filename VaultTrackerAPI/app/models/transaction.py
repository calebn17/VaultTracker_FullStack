"""
SQLAlchemy model for a financial transaction.

Records a single buy or sell event for an asset in a specific account.
Creating, updating, or deleting a transaction also updates the parent
asset's quantity and current_value via `update_asset_from_transaction`.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Index, String
from sqlalchemy.orm import relationship

from app.database import Base


class Transaction(Base):
    __tablename__ = "transactions"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    asset_id = Column(String, ForeignKey("assets.id"), nullable=False)
    account_id = Column(String, ForeignKey("accounts.id"), nullable=False)
    transaction_type = Column(String, nullable=False)  # buy, sell
    quantity = Column(Float, nullable=False)
    price_per_unit = Column(Float, nullable=False)
    date = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    source = Column(
        String,
        nullable=False,
        default="manual",
        server_default="manual",
    )  # manual, estimate, import, adjustment
    import_id = Column(
        String,
        ForeignKey(
            "account_imports.id",
            ondelete="SET NULL",
            name="transactions_import_id_fkey",
        ),
        nullable=True,
    )
    external_id = Column(String, nullable=True)

    user = relationship("User", back_populates="transactions")
    asset = relationship("Asset", back_populates="transactions")
    account = relationship("Account", back_populates="transactions")

    __table_args__ = (
        Index(
            "uq_transactions_account_external_id",
            "account_id",
            "external_id",
            unique=True,
        ),
    )
