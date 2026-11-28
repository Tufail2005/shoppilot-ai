"""Authenticated identity endpoint.

The caller's ID comes from the verified Supabase JWT and the role from
``public.profiles`` through the canonical ``require_role`` dependency.
Nothing is accepted from the request body or client-supplied metadata.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.auth import require_role
from app.schemas.me import MeOut


router = APIRouter(tags=["identity"])

# Same canonical human roles as the rest of the API (Phase 6.9.3).
access = require_role("customer", "admin")


@router.get("/me", response_model=MeOut)
async def read_me(
    response: Response,
    current_user: Annotated[dict, Depends(access)],
):
    # An identity response must never be stored by a browser or proxy.
    response.headers["Cache-Control"] = "no-store"

    return MeOut(
        id=current_user["id"],
        role=current_user["role"],
    )
