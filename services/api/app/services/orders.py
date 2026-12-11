import hashlib
import json
import uuid
from decimal import Decimal

from fastapi import HTTPException, status
from psycopg import AsyncCursor, errors

from app.repositories import audit as audit_repository
from app.repositories import cart as cart_repository
from app.repositories import orders as orders_repository
from app.repositories import products as products_repository
from app.schemas.orders import OrderCreateItemIn
from app.services import auth as auth_service, ownership


async def list_orders(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
    customer_view: bool = False,
    status: str | None = None,
    order_id: uuid.UUID | None = None,
    include_item_summary: bool = False,
    include_customer_label: bool = False,
) -> tuple[list[dict], int]:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )

    items, total = await orders_repository.list_orders(
        cursor,
        limit=limit,
        offset=offset,
        customer_id=customer_id,
        status=status,
        order_id=order_id,
        include_item_summary=include_item_summary,
    )
    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="order", rows=items)
    return items, total


async def get_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_view: bool = False,
    item_limit: int | None = None,
    include_customer_label: bool = False,
) -> dict:
    # Ownership or authorized admin access is enforced first and the
    # returned row is the authorized identity. The item query then uses
    # that identity, never the raw request value.
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )
    order = await ownership.require_order(cursor, order_id=order_id, customer_id=customer_id)

    options = {"limit": item_limit} if item_limit is not None else {}
    order["items"] = await orders_repository.list_order_items(cursor, order_id=order["id"], **options)
    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="order", rows=[order])

    return order


def order_creation_fingerprint(
    *,
    mode: str,
    items: list[OrderCreateItemIn],
) -> bytes:
    canonical = json.dumps(
        [
            mode,
            [
                [
                    str(item.product_id),
                    item.quantity,
                    str(item.expected_price) if item.expected_price is not None else None,
                ]
                for item in sorted(items, key=lambda entry: str(entry.product_id))
            ],
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("ascii")).digest()


def _replay_order(existing: dict, fingerprint: bytes | None) -> dict:
    if existing.pop("creation_fingerprint") != fingerprint:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order request was already used with different details",
        )
    return existing


async def create_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    mode: str,
    items: list[OrderCreateItemIn],
    client_request_id: uuid.UUID | None = None,
) -> tuple[dict, bool]:
    role = await auth_service.get_user_role(cursor, user_id=str(user_id))
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )
    if role != "customer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only customers can create orders",
        )

    fingerprint = (
        order_creation_fingerprint(mode=mode, items=items)
        if client_request_id is not None
        else None
    )

    if client_request_id is not None:
        existing = await orders_repository.get_order_by_creation_key(
            cursor, customer_id=user_id, client_request_id=client_request_id
        )
        if existing is not None:
            order = _replay_order(existing, fingerprint)
            order["items"] = await orders_repository.list_order_items(
                cursor, order_id=order["id"]
            )
            return order, True

    product_ids = [item.product_id for item in items]
    locked_products = await products_repository.lock_products_for_update(
        cursor, product_ids=product_ids
    )

    for item in items:
        if item.product_id not in locked_products:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )

    currencies = {product.get("currency", "INR") for product in locked_products.values()}
    if len(currencies) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Mixed-currency orders are not supported.",
        )
    order_currency = next(iter(currencies), "INR")

    price_changed = False
    updated_items: list[dict] = []
    authoritative_total = Decimal("0.00")

    for item in items:
        product = locked_products[item.product_id]
        unit_price = Decimal(product["price"]).quantize(Decimal("0.01"))
        line_total = (unit_price * item.quantity).quantize(Decimal("0.01"))
        authoritative_total += line_total

        if item.expected_price is not None and item.expected_price.quantize(Decimal("0.01")) != unit_price:
            price_changed = True

        updated_items.append(
            {
                "product_id": str(product["id"]),
                "product_sku": product["sku"],
                "product_name": product["name"],
                "quantity": item.quantity,
                "unit_price": str(unit_price),
                "currency": product.get("currency", "INR"),
                "available_stock": product["stock"],
                "subtotal": str(line_total),
            }
        )

    if price_changed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PRICE_CHANGED",
                "message": "One or more product prices have changed. Please review the updated total and confirm again.",
                "items": updated_items,
                "total": str(authoritative_total.quantize(Decimal("0.01"))),
            },
        )

    for item in items:
        product = locked_products[item.product_id]
        if product["stock"] <= 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "OUT_OF_STOCK",
                    "message": f"{product['name']} is currently out of stock.",
                    "product_id": str(product["id"]),
                    "available_stock": product["stock"],
                },
            )
        if product["stock"] < item.quantity:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "INSUFFICIENT_STOCK",
                    "message": f"Insufficient stock for {product['name']}. Available: {product['stock']}.",
                    "product_id": str(product["id"]),
                    "available_stock": product["stock"],
                },
            )

    order = await orders_repository.insert_order(
        cursor,
        customer_id=user_id,
        total=authoritative_total.quantize(Decimal("0.01")),
        currency=order_currency,
        client_request_id=client_request_id,
        creation_fingerprint=fingerprint,
    )

    if order is None:
        if client_request_id is not None:
            existing = await orders_repository.get_order_by_creation_key(
                cursor, customer_id=user_id, client_request_id=client_request_id
            )
            if existing is not None:
                replayed = _replay_order(existing, fingerprint)
                replayed["items"] = await orders_repository.list_order_items(
                    cursor, order_id=replayed["id"]
                )
                return replayed, True
        raise RuntimeError("Order creation returned no row")

    order_item_rows = [
        (
            item.product_id,
            item.quantity,
            Decimal(locked_products[item.product_id]["price"]).quantize(Decimal("0.01")),
        )
        for item in items
    ]
    await orders_repository.insert_order_items(
        cursor, order_id=order["id"], items=order_item_rows
    )

    for item in sorted(items, key=lambda entry: str(entry.product_id)):
        remaining = await products_repository.deduct_product_stock(
            cursor, product_id=item.product_id, quantity=item.quantity
        )
        if remaining is None:
            product = locked_products[item.product_id]
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "INSUFFICIENT_STOCK",
                    "message": f"Insufficient stock for {product['name']}.",
                    "product_id": str(product["id"]),
                    "available_stock": product["stock"],
                },
            )

    if mode == "cart":
        await cart_repository.delete_cart_items_by_products(
            cursor,
            customer_id=user_id,
            product_ids=product_ids,
        )

    await audit_repository.insert_audit_log(
        cursor,
        actor_id=user_id,
        actor_type="customer",
        action="order.created",
        resource="public.orders",
        metadata={
            "order_id": str(order["id"]),
            "status": order["status"],
            "mode": mode,
            "item_count": len(order_item_rows),
        },
    )

    order["items"] = await orders_repository.list_order_items(
        cursor, order_id=order["id"]
    )
    return order, False


async def admin_advance_order_status(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    target_status: str,
) -> dict:
    try:
        order = await orders_repository.admin_advance_order_status(
            cursor,
            actor_id=actor_id,
            order_id=order_id,
            target_status=target_status,
        )
    except errors.InsufficientPrivilege as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        ) from exc
    except errors.NoDataFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        ) from exc
    except errors.CheckViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order cannot transition to the requested fulfilment status.",
        ) from exc
    except errors.InvalidParameterValue as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid fulfilment status request.",
        ) from exc

    order["items"] = await orders_repository.list_order_items(cursor, order_id=order["id"])
    await ownership.attach_commerce_customer_labels(
        cursor, user_id=actor_id, resource="order", rows=[order]
    )
    return order


async def expire_stale_pending_orders(
    cursor: AsyncCursor,
    *,
    limit: int = 100,
) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    return await orders_repository.expire_stale_pending_orders(cursor, limit=limit)


async def get_order_lifecycle(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_view: bool = False,
) -> dict:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view
    )
    order = await ownership.require_order(cursor, order_id=order_id, customer_id=customer_id)
    cancellation = await orders_repository.get_order_cancellation_summary(
        cursor, order_id=order["id"]
    )
    returns = await orders_repository.list_order_returns(cursor, order_id=order["id"])
    refund_decisions = await orders_repository.list_order_refund_decision_summaries(
        cursor, actor_id=user_id, order_id=order["id"]
    )
    return {
        "order_id": order["id"],
        "cancellation": cancellation,
        "returns": returns,
        "refund_decisions": refund_decisions,
    }
