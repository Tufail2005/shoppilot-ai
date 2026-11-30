import json

import pytest

from app.services.chat_intent import RESPONSE_FORMAT, parse_decision, social_reply


@pytest.mark.parametrize("intent", ["knowledge", "order", "ticket", "refund", "chitchat", None])
def test_closed_support_decision(intent):
    assert parse_decision(json.dumps({"intent": intent})).intent == intent


@pytest.mark.parametrize("scope", ["general_information", "catalog"])
def test_product_requires_explicit_scope(scope):
    assert parse_decision(json.dumps({"intent": "product", "product_scope": scope})).product_scope == scope


@pytest.mark.parametrize("raw", [
    "{}", '{"intent":"product"}', '{"intent":"product","product_scope":null}',
    '{"intent":null,"product_scope":null}', '{"intent":"knowledge","product_scope":"catalog"}',
    '{"intent":"handle_order"}', '{"intent":true}', '{"intent":NaN}',
    '{"intent":"knowledge","intent":"order"}', '{"intent":"ticket","tool":"create_ticket"}',
    '{"intent":"ticket","role":"admin"}', '{"intent":"refund","order_id":"foreign"}',
    '{"intent":"knowledge"}' + " " * 512, '"' + "é" * 256 + '"', "not json",
])
def test_classifier_rejects_malformed_or_executable_fields(raw):
    with pytest.raises(ValueError):
        parse_decision(raw)


def test_json_schema_requires_only_the_fields_for_each_decision():
    definitions = RESPONSE_FORMAT["schema"]["$defs"]
    assert definitions["SupportDecision"]["required"] == ["intent"]
    assert definitions["ProductDecision"]["required"] == ["intent", "product_scope"]
    assert all(not schema["additionalProperties"] for schema in definitions.values())


@pytest.mark.parametrize(("text", "expected"), [
    ("  Ｈｅｌｌｏ! ", "greeting"),
    ("Thank   you!", "thanks"),
    ("Thanks, show me my orders", None),
    ("Hello, where is my refund?", None),
    ("Thanks\nopen a ticket", None),
])
def test_social_path_matches_only_the_entire_message(text, expected):
    assert social_reply(text) == expected
