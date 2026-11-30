import json

import pytest

from app.services.chat_intent import RESPONSE_FORMAT, parse_decision, social_reply


@pytest.mark.parametrize("intent", ["knowledge", "chitchat", None])
def test_closed_support_decision(intent):
    assert parse_decision(json.dumps({"intent": intent})).intent == intent


@pytest.mark.parametrize("intent", ["order", "ticket", "refund"])
def test_business_intent_is_intermediate_and_cannot_select_an_action(intent):
    assert parse_decision(json.dumps({"intent": intent})).intent == intent
    with pytest.raises(ValueError):
        parse_decision(json.dumps({"intent": intent, "action": "unsupported"}))


def test_product_requires_explicit_scope_and_catalog_tool():
    assert parse_decision('{"intent":"product","product_scope":"general_information"}').product_scope == "general_information"
    assert parse_decision('{"intent":"product","product_scope":"catalog","tool":"search_products","arguments":{}}').product_scope == "catalog"
    with pytest.raises(ValueError):
        parse_decision('{"intent":"product","product_scope":"catalog"}')


@pytest.mark.parametrize("raw", [
    "{}", '{"intent":"product"}', '{"intent":"product","product_scope":null}',
    '{"intent":null,"product_scope":null}', '{"intent":"knowledge","product_scope":"catalog"}',
    '{"intent":"handle_order"}', '{"intent":true}', '{"intent":NaN}',
    '{"intent":"knowledge","intent":"order"}', '{"intent":"ticket","tool":"create_ticket"}',
    '{"intent":"ticket","role":"admin"}', '{"intent":"refund","order_id":"foreign"}',
    '{"intent":"knowledge"}' + " " * 2048, '{"intent":"knowledge"}' + " " * 2027,
    '"' + "é" * 1024 + '"', "not json",
])
def test_classifier_rejects_malformed_or_executable_fields(raw):
    with pytest.raises(ValueError):
        parse_decision(raw)


def test_json_schema_requires_only_the_fields_for_each_decision():
    definitions = RESPONSE_FORMAT["schema"]["$defs"]
    assert definitions["SupportDecision"]["required"] == ["intent"]
    assert definitions["ProductDecision"]["required"] == ["intent", "product_scope"]
    assert all(schema["additionalProperties"] is False
               for schema in definitions.values() if schema.get("type") == "object")


@pytest.mark.parametrize(("text", "expected"), [
    ("  Ｈｅｌｌｏ! ", "greeting"),
    ("Thank   you!", "thanks"),
    ("Thanks, show me my orders", None),
    ("Hello, where is my refund?", None),
    ("Thanks\nopen a ticket", None),
])
def test_social_path_matches_only_the_entire_message(text, expected):
    assert social_reply(text) == expected
