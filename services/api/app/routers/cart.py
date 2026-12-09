import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from psycopg_pool import AsyncConnectionPool

from app.auth import get_current_user
from app.db import get_db
from app.schemas.cart import CartItemAddIn, CartItemOut, CartItemUpdateIn, CartOut
from app.services import cart as cart_service

router = APIRouter(
    prefix="/cart",
    tags=["cart"],
)


@router.get("", response_model=CartOut)
async def get_cart(
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            return await cart_service.get_cart(cursor, user_id=user_id)


@router.post("/items", response_model=CartItemOut, status_code=status.HTTP_201_CREATED)
async def add_cart_item(
    payload: CartItemAddIn,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                return await cart_service.add_cart_item(
                    cursor,
                    user_id=user_id,
                    product_id=payload.product_id,
                    quantity=payload.quantity,
                )


@router.patch("/items/{item_id}", response_model=CartItemOut)
async def update_cart_item(
    item_id: uuid.UUID,
    payload: CartItemUpdateIn,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                return await cart_service.update_cart_item(
                    cursor,
                    user_id=user_id,
                    item_id=item_id,
                    quantity=payload.quantity,
                )


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_cart_item(
    item_id: uuid.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                await cart_service.remove_cart_item(
                    cursor,
                    user_id=user_id,
                    item_id=item_id,
                )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
