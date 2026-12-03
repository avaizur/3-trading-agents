import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def listing(monkeypatch):
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test-commerce")
    monkeypatch.setenv("AWS_REGION", "eu-west-2")
    monkeypatch.setenv(
        "EBAY_SECRET_ID",
        "3-trading-agents/ebay-production",
    )

    handler = importlib.import_module(
        "src.lambda.commerce_replenishment.handler"
    )

    product = SimpleNamespace(
        supplier_name="Go Dropship",
        supplier_sku="SKU-1",
        supplier_cost=5.00,
        supplier_stock=1,
        source_url="https://example.com/old",
        market_price_validated=True,
        platform_fees_validated=True,
        return_allowance_validated=True,
        expected_margin=0.25,
    )

    saved_products = []

    class FakeTable:
        def scan(self, **kwargs):
            if kwargs.get("ConsistentRead"):
                from src.commerce.compliance import block_record, REMOVED_ITEM_ID
                return {"Items": [block_record([{
                    "listing_id": REMOVED_ITEM_ID, "sku": "QUARANTINED",
                    "offer_id": "QUARANTINED-OFFER",
                }])]}
            return {
                "Items": [
                    {
                        "sku": "SKU-1",
                        "offer_id": "OFFER-1",
                        "listing_id": "LISTING-1",
                        "entity_type": "EBAY_LIVE_LISTING",
                    }
                ]
            }

        def update_item(self, **kwargs):
            return {}

    class FakeStore:
        def __init__(self, *args, **kwargs):
            self.table = FakeTable()

        def get_supplier_backed_product(
            self,
            supplier_name,
            sku,
        ):
            return product

        def save_supplier_backed_product(self, item):
            saved_products.append(item)

    refresh_supplier = Mock(return_value=SimpleNamespace(
        cost=6.50,
        inventory_count=8,
        supplier_url="https://example.com/fresh",
    ))
    supplier_adapter = SimpleNamespace(refresh_product=refresh_supplier)
    monkeypatch.setattr(handler, "DynamoCommerceStore", FakeStore)
    monkeypatch.setattr(handler, "get_supplier_adapter", lambda name, store=None: supplier_adapter)
    monkeypatch.setattr(
        handler,
        "load_access_token",
        lambda **kwargs: "TOKEN",
    )
    monkeypatch.setattr(
        handler,
        "get_inventory_quantity",
        lambda **kwargs: 0,
    )
    monkeypatch.setattr(
        handler,
        "load_ebay_adapter",
        lambda secret_id: object(),
    )

    refresh_market = Mock(return_value=(product, {"refreshed": True}))
    update_quantity = Mock(return_value={"updated": True})
    publish_offer = Mock(return_value={"listing_id": "LISTING-1", "published": True})
    monkeypatch.setattr(handler, "refresh_product_market", refresh_market)
    monkeypatch.setattr(handler, "update_live_quantity", update_quantity)
    monkeypatch.setattr(handler, "get_offer", lambda **kwargs: {"status": "UNPUBLISHED"})
    monkeypatch.setattr(handler, "publish_offer", publish_offer)

    return SimpleNamespace(
        handler=handler,
        product=product,
        store_class=FakeStore,
        saved_products=saved_products,
        refresh_supplier=refresh_supplier,
        refresh_market=refresh_market,
        update_quantity=update_quantity,
        publish_offer=publish_offer,
    )


def test_replenishment_refreshes_supplier_cost_and_stock(listing):
    handler = listing.handler
    product = listing.product
    saved_products = listing.saved_products
    result = handler.lambda_handler({}, None)

    assert result["ok"] is True
    assert result["results"][0]["replenished"] is True
    assert result["results"][0]["republished"] is True
    listing.update_quantity.assert_called_once_with(
        sku="SKU-1", offer_id="OFFER-1", quantity=1, token="TOKEN",
    )
    listing.publish_offer.assert_called_once_with(
        sku="SKU-1", offer_id="OFFER-1", token="TOKEN",
    )

    assert product.supplier_cost == 6.50
    assert product.supplier_stock == 8
    assert product.source_url == "https://example.com/fresh"

    assert saved_products
    assert saved_products[0].supplier_cost == 6.50
    assert saved_products[0].supplier_stock == 8


@pytest.mark.parametrize("supplier_result", ["zero", "unknown", "missing_snapshot", "refresh_error", "missing_product", "lookup_error"])
def test_unsafe_supplier_stock_sets_both_ebay_quantities_to_zero(listing, monkeypatch, supplier_result):
    if supplier_result == "zero":
        listing.refresh_supplier.return_value.inventory_count = 0
    elif supplier_result == "unknown":
        listing.refresh_supplier.return_value.inventory_count = None
    elif supplier_result == "missing_snapshot":
        listing.refresh_supplier.return_value = None
    elif supplier_result == "refresh_error":
        listing.refresh_supplier.side_effect = TimeoutError
    elif supplier_result == "missing_product":
        monkeypatch.setattr(listing.store_class, "get_supplier_backed_product", Mock(return_value=None))
    else:
        monkeypatch.setattr(listing.store_class, "get_supplier_backed_product", Mock(side_effect=ValueError))

    read_quantity = Mock(return_value=1)
    monkeypatch.setattr(listing.handler, "get_inventory_quantity", read_quantity)
    response = listing.handler.lambda_handler({}, None)

    assert response["ok"] is True
    result = response["results"][0]
    assert result["status"] == "STOCK_PROTECTED"
    assert result["target_quantity"] == 0
    assert result["replenished"] is False
    listing.update_quantity.assert_called_once_with(
        sku="SKU-1", offer_id="OFFER-1", quantity=0, token="TOKEN",
    )
    read_quantity.assert_not_called()
    listing.refresh_market.assert_not_called()
    listing.publish_offer.assert_not_called()


@pytest.mark.parametrize(
    ("supplier_stock", "status", "target_quantity"),
    [(0, "DRY_RUN_STOCK_PROTECTION", 0), (8, "DRY_RUN_REPLENISH", 1)],
)
def test_dry_run_leaves_ebay_unchanged(listing, supplier_stock, status, target_quantity):
    listing.refresh_supplier.return_value.inventory_count = supplier_stock
    result = listing.handler.lambda_handler({"dry_run": True}, None)["results"][0]
    assert result["status"] == status
    assert result["target_quantity"] == target_quantity
    listing.update_quantity.assert_not_called()
    listing.publish_offer.assert_not_called()


def test_failed_stock_protection_is_reported_as_an_error(listing):
    listing.refresh_supplier.return_value.inventory_count = 0
    listing.update_quantity.side_effect = listing.handler.EBayInventoryError("rejected")
    response = listing.handler.lambda_handler({}, None)
    assert response["ok"] is False
    assert response["results"][0]["status"] == "ERROR"
    assert "quantity update to zero failed: rejected" in response["results"][0]["reason"]
    listing.publish_offer.assert_not_called()


def test_replenishment_still_requires_twenty_percent_margin(listing):
    listing.product.expected_margin = 0.199
    result = listing.handler.lambda_handler({}, None)["results"][0]
    assert result["status"] == "BLOCKED"
    assert "20.00%" in result["reason"]
    listing.update_quantity.assert_not_called()
    listing.publish_offer.assert_not_called()
