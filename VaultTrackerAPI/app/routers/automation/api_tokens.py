"""
Agent API token management (/api/v1/api-tokens).

Firebase (or debug) sign-in only. A `vtk_` token cannot list, create, or
revoke tokens.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.rate_limit import (
    coerce_json_response,
    limiter,
    rate_limit_read,
    rate_limit_write,
)
from app.schemas.api_token import ApiTokenCreate, ApiTokenCreated, ApiTokenResponse
from app.services.api_token_service import (
    create_api_token,
    list_api_tokens,
    revoke_api_token,
)

router = APIRouter(prefix="/api-tokens", tags=["API tokens"])


@router.get("", response_model=list[ApiTokenResponse])
@limiter.limit(rate_limit_read)
@coerce_json_response
async def get_api_tokens(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List the current user's tokens. Plaintext is never included."""
    # coerce_json_response returns a JSONResponse, so FastAPI never applies
    # response_model. Convert ORM rows here so token_hash and user_id stay off
    # the wire.
    return [
        ApiTokenResponse.model_validate(row)
        for row in list_api_tokens(db, current_user)
    ]


@router.post("", response_model=ApiTokenCreated, status_code=status.HTTP_201_CREATED)
@limiter.limit(rate_limit_write)
@coerce_json_response(json_status_code=201)
async def post_api_token(
    request: Request,
    body: ApiTokenCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a token. The plaintext `vtk_…` value is returned once."""
    row, plaintext = create_api_token(db, current_user, body.name)
    return ApiTokenCreated(
        id=row.id,
        name=row.name,
        prefix=row.prefix,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
        token=plaintext,
    )


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(rate_limit_write)
@coerce_json_response
async def delete_api_token(
    request: Request,
    token_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke a token owned by the current user."""
    row = revoke_api_token(db, current_user, token_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API token not found",
        )
