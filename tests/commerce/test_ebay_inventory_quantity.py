import pytest

import src.commerce.ebay_inventory_service as service
from src.commerce import compliance
from types import SimpleNamespace


@pytest.fixture(autouse=True)
def unrelated_verified_quarantine(monkeypatch):
    record = compliance.block_record([{
        "listing_id": compliance.REMOVED_ITEM_ID,
        "sku": "QUARANTINED", "offer_id": "QUARANTINED-OFFER",
    }])
    class Table:
        def scan(self, **kwargs):
            return {"Items": [record]}
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    monkeypatch.setattr(compliance, "DynamoCommerceStore",
                        lambda **kwargs: SimpleNamespace(table=Table()))



def test_update_live_quantity_calls_bulk_endpoint(monkeypatch):
    captured = {}

    def fake_request(method, path, token, payload=None):
        captured["method"] = method
        captured["path"] = path
        captured["token"] = token
        captured["payload"] = payload

        return {
            "responses": [
                {
                    "sku": "SKU-1",
                    "statusCode": 200,
                }
            ]
        }

    monkeypatch.setattr(service, "_request", fake_request)

    result = service.update_live_quantity(
        sku="SKU-1",
        offer_id="12345",
        quantity=1,
        token="TEST-TOKEN",
    )

    assert result["updated"] is True
    assert result["quantity"] == 1
    assert captured["method"] == "POST"
    assert captured["path"] == "/bulk_update_price_quantity"
    assert captured["payload"]["requests"][0]["sku"] == "SKU-1"
    assert (
        captured["payload"]["requests"][0]
        ["shipToLocationAvailability"]["quantity"]
        == 1
    )
    assert (
        captured["payload"]["requests"][0]
        ["offers"][0]["availableQuantity"]
        == 1
    )


def test_update_live_quantity_rejects_negative_quantity():
    with pytest.raises(ValueError):
        service.update_live_quantity(
            sku="SKU-1",
            offer_id="12345",
            quantity=-1,
            token="TEST-TOKEN",
        )


def test_get_inventory_quantity(monkeypatch):
    def fake_request(method, path, token, payload=None):
        assert method == "GET"
        assert path == "/inventory_item/SKU-1"

        return {
            "availability": {
                "shipToLocationAvailability": {
                    "quantity": 0,
                }
            }
        }

    monkeypatch.setattr(service, "_request", fake_request)

    assert service.get_inventory_quantity(
        sku="SKU-1",
        token="TEST",
    ) == 0


def test_update_live_quantity_surfaces_ebay_bulk_error(monkeypatch):
    def fake_request(method, path, token, payload=None):
        return {
            "responses": [
                {
                    "sku": "SKU-1",
                    "statusCode": 400,
                    "errors": [
                        {
                            "message": "Inventory item cannot be updated."
                        }
                    ],
                }
            ]
        }

    monkeypatch.setattr(service, "_request", fake_request)

    with pytest.raises(
        service.EBayInventoryError,
        match="status 400: Inventory item cannot be updated",
    ):
        service.update_live_quantity(
            sku="SKU-1",
            offer_id="12345",
            quantity=1,
            token="TEST-TOKEN",
        )
