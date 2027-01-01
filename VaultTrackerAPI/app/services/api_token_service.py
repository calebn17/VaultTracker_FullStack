"""
Create, list, revoke, and authenticate hashed `vtk_` agent tokens.

Plaintext is returned only at creation. The database stores a SHA-256 hash.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.api_token import ApiToken
from app.models.user import User

TOKEN_PREFIX = "vtk_"
DISPLAY_PREFIX_LEN = 12


def hash_api_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return plaintext, plaintext[:DISPLAY_PREFIX_LEN], hash_api_token(plaintext)


def create_api_token(db: Session, user: User, name: str) -> tuple[ApiToken, str]:
    plaintext, prefix, token_hash = generate_api_token()
    row = ApiToken(
        user_id=user.id,
        name=name,
        prefix=prefix,
        token_hash=token_hash,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, plaintext


def list_api_tokens(db: Session, user: User) -> list[ApiToken]:
    return (
        db.query(ApiToken)
        .filter(ApiToken.user_id == user.id)
        .order_by(ApiToken.created_at.desc())
        .all()
    )


def revoke_api_token(db: Session, user: User, token_id: str) -> ApiToken | None:
    row = (
        db.query(ApiToken)
        .filter(ApiToken.id == token_id, ApiToken.user_id == user.id)
        .first()
    )
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(row)
    return row


def authenticate_api_token(db: Session, token: str) -> User | None:
    if not token.startswith(TOKEN_PREFIX) or token == TOKEN_PREFIX:
        return None
    row = (
        db.query(ApiToken)
        .filter(
            ApiToken.token_hash == hash_api_token(token),
            ApiToken.revoked_at.is_(None),
        )
        .first()
    )
    if row is None:
        return None
    row.last_used_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return row.user
