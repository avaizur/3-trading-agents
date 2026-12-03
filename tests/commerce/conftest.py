from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.commerce import compliance


@pytest.fixture
def verified_quarantine(monkeypatch):
    record = compliance.block_record([{
        "listing_id": compliance.REMOVED_ITEM_ID,
        "sku": "QUARANTINED-TEST-SKU",
        "offer_id": "QUARANTINED-TEST-OFFER",
    }])
    table = Mock()
    table.scan.return_value = {"Items": [record]}
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test-commerce")
    monkeypatch.setattr(
        compliance, "DynamoCommerceStore", Mock(return_value=SimpleNamespace(table=table))
    )
