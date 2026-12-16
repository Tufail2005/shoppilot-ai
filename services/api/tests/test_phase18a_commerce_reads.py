"""Disposable-stack coverage for the opt-in Phase 18A projections."""

from uuid import uuid4

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue

from app.repositories import orders
from app.repositories import profiles
from tests.conftest import API_DATABASE_URL, TEST_USERS
from tests.test_admin_overview import bearer_accounts, db  # noqa: F401


ORDER = "20000000-0000-0000-0000-000000000001"
TICKET = "30000000-0000-0000-0000-000000000001"
SECOND_TICKET = "30000000-0000-0000-0000-000000000002"
FUNCTION = "shoppilot_ticket.admin_commerce_customer_labels(uuid,text,uuid[])"
LABELS = "select * from shoppilot_ticket.admin_commerce_customer_labels(%s, %s, %s::uuid[])"


def test_owner_order_filters_summary_and_pagination(db, customer_client, monkeypatch):
    first_page = customer_client.get("/orders", params={"limit": 1})
    assert first_page.status_code == 200, first_page.text
    page = first_page.json()
    assert page["total"] == 3
    assert set(page["items"][0]) == {"id", "customer_id", "created_at", "expires_at", "status", "total", "currency"}

    async def unexpected_item_query(*args, **kwargs):
        pytest.fail("Order list must not call the order detail item query")

    detail = customer_client.get(f"/orders/{ORDER}").json()
    monkeypatch.setattr(orders, "list_order_items", unexpected_item_query)
    filters = {"order_id": ORDER, "status": "delivered", "include_item_summary": "true"}
    result = customer_client.get("/orders", params=filters).json()
    assert result["total"] == 1
    assert result["items"][0]["item_summary"] == {
        "line_count": len(detail["items"]), "first_product_name": detail["items"][0]["product_name"],
    }
    assert customer_client.get("/orders", params={**filters, "offset": 1}).json() == {
        "items": [], "total": 1, "limit": 20, "offset": 1,
    }
    assert customer_client.get("/orders", params={**filters, "status": "pending"}).json()["total"] == 0
    assert customer_client.get("/orders", params={**filters, "order_id": ORDER[:-1] + "4",
                                                   "status": "processing"}).json()["total"] == 0
    empty_order = uuid4()
    db.execute(
        "insert into public.orders (id, customer_id, status, total) values (%s,%s,'pending',0)",
        (empty_order, TEST_USERS["customer"]),
    )
    try:
        result = customer_client.get("/orders", params={**filters, "order_id": empty_order, "status": "pending"})
        assert result.json()["items"][0]["item_summary"] == {"line_count": 0, "first_product_name": None}
    finally:
        db.execute("delete from public.orders where id=%s", (empty_order,))


def test_ticket_filters_preserve_default_and_scope(db, customer_client):
    default = customer_client.get("/tickets").json()
    assert default["total"] == 2
    assert default["items"][0]["created_at"] == default["items"][1]["created_at"]
    assert [item["id"] for item in default["items"]] == [SECOND_TICKET, TICKET]
    assert all("customer_label" not in item for item in default["items"])
    filters = {"status": "resolved", "priority": "medium", "order_id": ORDER, "customer_view": "true"}
    assert customer_client.get("/tickets", params=filters).json()["items"] == [default["items"][1]]
    assert customer_client.get("/tickets", params={**filters, "offset": 1}).json()["total"] == 1
    assert customer_client.get("/tickets", params={**filters, "priority": "low"}).json()["total"] == 0
    assert customer_client.get("/tickets", params={"order_id": ORDER[:-1] + "4"}).json()["total"] == 0


@pytest.mark.parametrize(("route", "params"), [
    ("/orders", {"status": "unknown"}),
    ("/orders", {"order_id": "not-a-uuid"}),
    ("/orders", {"order_id": ORDER.replace("-", "")}),
    ("/orders", {"include_item_summary": "maybe"}),
    ("/orders", {"limit": 101}),
    ("/tickets", {"status": "pending"}),
    ("/tickets", {"order_id": "not-a-uuid"}),
    ("/tickets", {"order_id": "{" + ORDER + "}"}),
    ("/tickets", {"priority": "urgent!"}),
])
def test_invalid_query(db, customer_client, route, params):
    assert customer_client.get(route, params=params).status_code == 422


def test_label_projection_real_roles_current_account_and_single_batch(db, client, bearer_accounts, monkeypatch):
    (actor, admin), (customer_id, customer) = bearer_accounts
    order_id = uuid4()
    db.execute(
        "insert into public.orders (id, customer_id, status, total) values (%s,%s,'pending',0)",
        (order_id, customer_id),
    )
    db.execute("update public.profiles set full_name=null where id=%s", (customer_id,))
    calls = []
    load = profiles.commerce_customer_labels

    async def observe(cursor, **kwargs):
        calls.append(kwargs)
        return await load(cursor, **kwargs)

    monkeypatch.setattr(profiles, "commerce_customer_labels", observe)
    params = {"include_customer_label": "true"}
    try:
        for list_route, detail_route in [("/orders", f"/orders/{ORDER}"), ("/tickets", f"/tickets/{TICKET}")]:
            for route in (list_route, detail_route):
                assert client.get(route, headers=customer, params=params).status_code == 403
                assert client.get(route, headers=admin, params={**params, "customer_view": "true"}).status_code == 403
            assert not calls
            detail = client.get(detail_route, headers=admin, params=params)
            assert detail.status_code == 200, detail.text
            assert set(detail.json()["customer_label"]) == {"display_name"}
            assert "customer_label" not in client.get(detail_route, headers=admin).json()
            calls.clear()
            page = client.get(list_route, headers=admin, params={**params, "limit": 2}).json()
            assert len(calls) == 1
            assert [str(value) for value in calls[0]["ids"]] == [item["id"] for item in page["items"]]
            assert all(set(item["customer_label"]) == {"display_name"} for item in page["items"])
            calls.clear()

        order_page = client.get("/orders", headers=admin, params={
            **params, "order_id": order_id, "status": "pending", "include_item_summary": "true",
        }).json()
        assert order_page["total"] == 1
        assert order_page["items"][0]["customer_label"] == {"display_name": None}
        assert order_page["items"][0]["item_summary"] == {"line_count": 0, "first_product_name": None}
        ticket_page = client.get("/tickets", headers=admin, params={
            **params, "order_id": ORDER, "status": "resolved", "priority": "medium",
        }).json()
        assert ticket_page["total"] == 1
        assert ticket_page["items"][0]["id"] == TICKET
        assert set(ticket_page["items"][0]["customer_label"]) == {"display_name"}
        for route, filters in [
            ("/orders", {"order_id": order_id, "status": "pending"}),
            ("/tickets", {"order_id": ORDER, "status": "resolved", "priority": "medium"}),
        ]:
            empty = client.get(route, headers=admin, params={**params, **filters, "offset": 20})
            assert empty.status_code == 200
            assert empty.json() == {"items": [], "total": 1, "limit": 20, "offset": 20}
        db.execute("update auth.users set banned_until=now()+interval '1 hour' where id=%s", (actor,))
        for route in ("/orders", f"/orders/{ORDER}", "/tickets", f"/tickets/{TICKET}"):
            assert client.get(route, headers=admin, params=params).status_code == 403
        with psycopg.connect(API_DATABASE_URL) as api, pytest.raises(InsufficientPrivilege):
            api.execute(LABELS, (actor, "order", [ORDER]))
    finally:
        db.execute("delete from public.orders where id=%s", (order_id,))


def test_label_function_exact_privilege_and_bounds(db):
    assert db.execute(
        "select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner) "
        "from pg_proc where oid=%s::regprocedure", (FUNCTION,),
    ).fetchone() == (True, "s", ['search_path=""'], "postgres")
    assert db.execute(
        "select array_agg(rolname order by rolname) from pg_roles "
        "where not rolsuper and rolname <> 'postgres' and has_function_privilege(oid,%s,'EXECUTE')",
        (FUNCTION,),
    ).fetchone() == (["shoppilot_api"],)
    assert not db.execute(
        "select has_column_privilege('shoppilot_api','public.profiles','full_name','SELECT')"
    ).fetchone()[0]
    for schema, expected in [("public", 19), ("shoppilot_ticket", 8),
                             ("shoppilot_guardrail", 7), ("shoppilot_checkpoint", 5)]:
        assert db.execute(
            "select count(*), count(*) filter (where relrowsecurity) from pg_class "
            "where relnamespace=%s::regnamespace and relkind in ('r','p')", (schema,),
        ).fetchone() == (expected, expected)
    with psycopg.connect(API_DATABASE_URL) as api, pytest.raises(InvalidParameterValue):
        api.execute(LABELS, (TEST_USERS["admin"], "order", [ORDER] * 101))
    with psycopg.connect(API_DATABASE_URL) as api, pytest.raises(InsufficientPrivilege):
        api.execute(LABELS, (TEST_USERS["customer"], "order", [ORDER]))
