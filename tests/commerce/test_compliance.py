import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.commerce import compliance as c
from src.commerce import ebay_inventory_service as service


def record():
    return c.block_record([{"listing_id": c.REMOVED_ITEM_ID,
                            "sku": "REMOVED-SKU", "offer_id": "REMOVED-OFFER"}])


class Table:
    def __init__(self, records):
        self.records = records

    def scan(self, **kwargs):
        assert kwargs["ConsistentRead"] is True
        return {"Items": self.records}


@pytest.mark.parametrize("records", [[], [{"listing_id": c.REMOVED_ITEM_ID}],
    [{"listing_id": c.REMOVED_ITEM_ID, "sku": "A", "offer_id": "1"},
     {"listing_id": c.REMOVED_ITEM_ID, "sku": "B", "offer_id": "2"}]])
def test_uncertain_mapping_blocks_all(records):
    block = c.block_record(records)
    assert block["mapping_verified"] is False
    with pytest.raises(c.ComplianceBlocked):
        c.require_compliance_clear(sku="UNRELATED", table=Table([block]))


@pytest.mark.parametrize("identifiers", [
    {"sku": "REMOVED-SKU"}, {"offer_id": "REMOVED-OFFER"},
    {"sku": "OTHER", "listing_id": c.REMOVED_ITEM_ID},
])
def test_each_blocked_identity(identifiers):
    with pytest.raises(c.ComplianceBlocked):
        c.require_compliance_clear(table=Table([record()]), **identifiers)


def test_unrelated_sku_and_offer_allowed():
    c.require_compliance_clear(sku="OTHER", offer_id="OTHER-OFFER", table=Table([record()]))


@pytest.mark.parametrize("records", [[], [dict(record(), status="CLEARED")]])
def test_missing_or_invalid_required_record_blocks(records):
    with pytest.raises(c.ComplianceBlocked):
        c.require_compliance_clear(sku="OTHER", table=Table(records))


def test_unavailable_table_blocks():
    table = Mock()
    table.scan.side_effect = RuntimeError("offline")
    with pytest.raises(c.ComplianceBlocked, match="unavailable"):
        c.require_compliance_clear(sku="OTHER", table=table)


def test_pagination_cannot_hide_block():
    table = Mock()
    table.scan.side_effect = [{"Items": [], "LastEvaluatedKey": {"PK": "next"}},
                              {"Items": [record()]}]
    with pytest.raises(c.ComplianceBlocked):
        c.require_compliance_clear(sku="REMOVED-SKU", table=table)
    assert table.scan.call_args.kwargs["ExclusiveStartKey"] == {"PK": "next"}


def test_persistence_is_separate_and_conditional():
    table = Mock()
    block = record()
    c.persist_block(table, block)
    table.put_item.assert_called_once_with(Item=block, ConditionExpression="attribute_not_exists(PK)")


@pytest.mark.parametrize("operation,kwargs", [
    (service.publish_offer, {"sku": "OTHER", "offer_id": "REMOVED-OFFER"}),
    (service.publish_offer, {"sku": "REMOVED-SKU", "offer_id": "REPLACEMENT"}),
    (service.update_live_quantity, {"sku": "REMOVED-SKU", "offer_id": "NEW", "quantity": 1}),
    (service.prepare_offer, {"sku": "REMOVED-SKU", "price": 10, "facts": {}}),
])
def test_service_blocks_before_any_ebay_request(monkeypatch, operation, kwargs):
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    monkeypatch.setattr(c, "DynamoCommerceStore", lambda **kw: SimpleNamespace(table=Table([record()])))
    request = Mock(side_effect=AssertionError("eBay must not be contacted"))
    monkeypatch.setattr(service, "_request", request)
    with pytest.raises(c.ComplianceBlocked):
        operation(token="unused", **kwargs)
    request.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
def test_replenishment_quarantine_precedes_supplier_and_ebay(monkeypatch, dry_run):
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    handler = importlib.import_module("src.lambda.commerce_replenishment.handler")
    table = Mock()
    table.scan.side_effect = [{"Items": [{"sku": "REMOVED-SKU", "offer_id": "REMOVED-OFFER",
                                          "listing_id": c.REMOVED_ITEM_ID}]}, {"Items": [record()]}]
    store = SimpleNamespace(table=table, get_supplier_backed_product=Mock())
    monkeypatch.setattr(handler, "DynamoCommerceStore", lambda **kw: store)
    token = Mock(side_effect=AssertionError("No token request"))
    monkeypatch.setattr(handler, "load_access_token", token)
    result = handler.lambda_handler({"dry_run": dry_run}, None)
    assert result["results"][0]["status"] == c.BLOCKED
    store.get_supplier_backed_product.assert_not_called()
    token.assert_not_called()


@pytest.mark.parametrize("action", ["prepare", "publish"])
def test_human_approval_cannot_bypass_quarantine(monkeypatch, action):
    import boto3
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    table = Table([record()])
    monkeypatch.setattr(boto3, "resource", lambda *a, **kw: SimpleNamespace(Table=lambda name: table))
    handler = importlib.import_module("src.lambda.commerce_approval.handler")
    monkeypatch.setattr(handler, "store", SimpleNamespace(
        table=table, get_candidate=lambda _: SimpleNamespace(
            sku="REMOVED-SKU", status=handler.CandidateStatus.REVIEW)))
    monkeypatch.setattr(handler, "_validate_approval", lambda *args: {
        "candidate_id": "C", "sku": "REMOVED-SKU", "offer_id": "REMOVED-OFFER", "draft_id": "D"})
    token = Mock(side_effect=AssertionError("No token request"))
    monkeypatch.setattr(handler, "load_access_token", token)
    response = handler.lambda_handler({"requestContext": {"http": {"method": "POST"}},
        "body": f"action={action}&approval_id=A&token=T"}, None)
    assert response["statusCode"] == 400
    assert "quarantined" in response["body"]
    token.assert_not_called()


def test_cli_preparation_blocks_before_token(monkeypatch, tmp_path):
    from src.commerce import prepare_ebay_offer_cli as cli
    import json
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"REMOVED-SKU": {
        "ebay_title": "Example", "ebay_category_id": "1", "image_urls": ["url"],
        "condition": "NEW", "aspects": {"Brand": ["Example"]},
    }}))
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    monkeypatch.setattr(c, "DynamoCommerceStore", lambda **kw: SimpleNamespace(table=Table([record()])))
    monkeypatch.setattr("sys.argv", ["prepare", "--sku", "REMOVED-SKU", "--price", "10", "--facts", str(facts)])
    token = Mock(side_effect=AssertionError("No token request"))
    monkeypatch.setattr(cli, "_load_token", token)
    with pytest.raises(c.ComplianceBlocked):
        cli.main()
    token.assert_not_called()


def test_domain_adapter_blocks_after_human_approval(monkeypatch):
    from src.commerce.adapters.ebay import EBayAdapter
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    monkeypatch.setattr(c, "DynamoCommerceStore", lambda **kw: SimpleNamespace(table=Table([record()])))
    adapter = EBayAdapter()
    monkeypatch.setattr(adapter, "require_human_approval", lambda listing: None)
    listing = SimpleNamespace(sku="REMOVED-SKU", status="APPROVED")
    with pytest.raises(c.ComplianceBlocked):
        adapter.publish_listing(listing)
    assert listing.status == "APPROVED"
