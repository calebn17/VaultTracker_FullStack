"""
Normalized statement or activity import for one account.

Cash positions live in `payload` the same way holdings do, so a statement can
reconcile brokerage cash as a position.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.database import Base


class AccountImport(Base):
    __tablename__ = "account_imports"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "content_hash",
            name="uq_account_import_account_content_hash",
        ),
    )

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, ForeignKey("users.id"), nullable=False, index=True)
    account_id = Column(String, ForeignKey("accounts.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)  # statement, activity
    period_start = Column(Date, nullable=True)
    as_of = Column(Date, nullable=False)
    source_label = Column(String, nullable=False)
    content_hash = Column(String, nullable=False)
    payload = Column(Text, nullable=False)
    total_value = Column(Float, nullable=True)
    created_at = Column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    user = relationship("User", back_populates="account_imports")
    account = relationship("Account", back_populates="account_imports")
