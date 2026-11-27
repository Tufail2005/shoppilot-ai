"""Phase 6.9.9: knowledge-base and RAG authorization verification.

The behaviour under test already exists (Phase 6.4/6.9.4). This module
only adds the assertions Phase 6.9.9 asks for: the trusted role map, the
fail-closed boundary for unknown roles, the AI actor class, and the
admin-only knowledge-base surface. No production code is changed.

The retrieval-level behaviour (public vs internal chunks, distance-0
traps) is covered in ``test_retrieval_integration.py``; the real-JWT
admin-only document checks are in ``test_api_authorization_jwt.py``.
"""

import pytest
from fastapi.testclient import TestClient

from app.services import retrieval
from app.services.retrieval import RetrievalError, _visibility_for_role


def test_role_visibility_map_is_exactly_the_documented_policy():
    assert retrieval._ROLE_VISIBILITY == {
        "customer": ("public",),
        "ai": ("public",),
        "admin": ("public", "internal"),
    }


@pytest.mark.parametrize("role", ["customer", "ai"])
def test_customer_and_ai_see_public_knowledge_only(role):
    assert _visibility_for_role(role) == ("public",)


def test_admin_sees_public_and_internal_knowledge():
    assert _visibility_for_role("admin") == ("public", "internal")


@pytest.mark.parametrize(
    "role", [None, "support_agent", "anonymous", "ADMIN", object()]
)
def test_unknown_roles_fail_closed(role):
    with pytest.raises(RetrievalError) as excinfo:
        _visibility_for_role(role)

    assert excinfo.value.stage == "role_validation"
    # The rejected value is never echoed back.
    assert "support_agent" not in str(excinfo.value)
    assert "anonymous" not in str(excinfo.value)


def test_rag_endpoint_rejects_a_user_without_a_profile(
    unknown_user_client: TestClient,
):
    response = unknown_user_client.post("/rag/query", json={"query": "policy"})
    assert response.status_code == 403


def test_knowledge_base_management_is_admin_only(customer_client: TestClient):
    response = customer_client.post(
        "/admin/documents",
        files={"file": ("probe.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"visibility": "public"},
    )
    assert response.status_code == 403
