import uuid
from decimal import Decimal

from fastapi import HTTPException, status
from psycopg import AsyncCursor

from app.repositories import cart as cart_repository
from app.repositories import products as products_repository
from app.services import auth as auth_service


async def _require_customer(cursor: AsyncCursor, *, user_id: uuid.UUID) -> None:
    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can manage a shopping cart",
        )


def _validate_stock(*, product_name: str, stock: int, requested_quantity: int) -> None:
    if stock <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{product_name} is currently out of stock.",
        )
    if requested_quantity > stock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only {stock} units of {product_name} are available in stock.",
        )


async def get_cart(cursor: AsyncCursor, *, user_id: uuid.UUID) -> dict:
    await _require_customer(cursor, user_id=user_id)
    items = await cart_repository.list_cart_items(cursor, customer_id=user_id)
    item_count = sum(item["quantity"] for item in items)
    total_amount = sum(
        (Decimal(item["subtotal"]) for item in items),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    return {
        "items": items,
        "currency": items[0].get("currency", "INR") if items else "INR",
        "item_count": item_count,
        "total_amount": total_amount,
    }


async def add_cart_item(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    product_id: uuid.UUID,
    quantity: int,
) -> dict:
    await _require_customer(cursor, user_id=user_id)

    product = await products_repository.get_product_by_id(cursor, product_id=product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    existing = await cart_repository.get_cart_item_by_product(
        cursor, customer_id=user_id, product_id=product_id
    )
    new_quantity = (existing["quantity"] if existing is not None else 0) + quantity
    _validate_stock(
        product_name=product["name"],
        stock=product["stock"],
        requested_quantity=new_quantity,
    )

    if existing is None:
        item_id = await cart_repository.insert_cart_item(
            cursor, customer_id=user_id, product_id=product_id, quantity=new_quantity
        )
    else:
        item_id = await cart_repository.update_cart_item_quantity(
            cursor, item_id=existing["id"], customer_id=user_id, quantity=new_quantity
        )

    item = await cart_repository.get_cart_item(cursor, item_id=item_id, customer_id=user_id)
    if item is None:
        raise RuntimeError("Cart item missing after write")
    return item


async def update_cart_item(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    item_id: uuid.UUID,
    quantity: int,
) -> dict:
    await _require_customer(cursor, user_id=user_id)

    existing = await cart_repository.get_cart_item(
        cursor, item_id=item_id, customer_id=user_id
    )
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cart item not found")

    product = await products_repository.get_product_by_id(
        cursor, product_id=existing["product_id"]
    )
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    _validate_stock(
        product_name=product["name"],
        stock=product["stock"],
        requested_quantity=quantity,
    )

    updated_id = await cart_repository.update_cart_item_quantity(
        cursor, item_id=item_id, customer_id=user_id, quantity=quantity
    )
    if updated_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cart item not found")

    item = await cart_repository.get_cart_item(cursor, item_id=updated_id, customer_id=user_id)
    if item is None:
        raise RuntimeError("Cart item missing after update")
    return item


async def remove_cart_item(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    item_id: uuid.UUID,
) -> None:
    await _require_customer(cursor, user_id=user_id)
    deleted = await cart_repository.delete_cart_item(
        cursor, item_id=item_id, customer_id=user_id
    )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cart item not found")
