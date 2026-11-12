"""Persistent, fail-closed eBay compliance quarantine.

No record is automatically cleared and normal product/listing saves cannot erase it.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from src.commerce.dynamo_storage import DynamoCommerceStore

REMOVED_ITEM_ID = "327434222477"
BLOCKED = "COMPLIANCE_BLOCKED"


class ComplianceBlocked(ValueError):
    pass


def block_record(records: list[dict], listing_id: str = REMOVED_ITEM_ID) -> dict:
    """Build a persistent quarantine from trusted local/exported listing records.

    Missing, incomplete or conflicting mappings deliberately quarantine all actions.
    This function does not read or write AWS.
    """
    matches = [r for r in records if str(r.get("listing_id", "")) == listing_id]
    pairs = {(str(r.get("sku") or "").strip(), str(r.get("offer_id") or "").strip())
             for r in matches}
    verified = len(pairs) == 1 and all(next(iter(pairs)))
    sku, offer_id = next(iter(pairs)) if verified else ("", "")
    return {
        "PK": f"COMPLIANCE#EBAY#{listing_id}", "SK": "META",
        "entity_type": "EBAY_COMPLIANCE_BLOCK", "status": BLOCKED,
        "listing_id": listing_id, "sku": sku, "offer_id": offer_id,
        "mapping_verified": bool(verified),
        "reason": "Missing compliance documents; eBay ended listing.",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def persist_block(table, record: dict) -> None:
    """Explicit deployment operation; never invoked by runtime guards.

    Conditional creation prevents an unresolved record replacing a known mapping.
    """
    if record.get("status") != BLOCKED or record.get("entity_type") != "EBAY_COMPLIANCE_BLOCK":
        raise ValueError("Invalid compliance block")
    table.put_item(Item=record, ConditionExpression="attribute_not_exists(PK)")


def require_compliance_clear(*, sku: str = "", offer_id: str = "",
                             listing_id: str = "", table=None) -> None:
    """Read every quarantine consistently before an action. Never fail open."""
    try:
        if table is None:
            table = DynamoCommerceStore(
                table_name=os.environ["COMMERCE_TABLE_NAME"],
                region_name=os.environ.get("AWS_REGION", "eu-west-2"),
            ).table
        records = []
        kwargs = {
            "FilterExpression": "entity_type = :kind",
            "ExpressionAttributeValues": {":kind": "EBAY_COMPLIANCE_BLOCK"},
            "ConsistentRead": True,
        }
        while True:
            response = table.scan(**kwargs)
            records.extend(response.get("Items", []))
            cursor = response.get("LastEvaluatedKey")
            if not cursor:
                break
            kwargs["ExclusiveStartKey"] = cursor
        if not any(r.get("listing_id") == REMOVED_ITEM_ID for r in records):
            raise ComplianceBlocked("Required compliance quarantine is missing")
        if not (sku.strip() or offer_id.strip()):
            raise ComplianceBlocked("Action mapping is missing")
        for r in records:
            if (r.get("status") != BLOCKED or r.get("mapping_verified") is not True
                    or not r.get("sku") or not r.get("offer_id")):
                raise ComplianceBlocked("Compliance mapping is unresolved")
            if ((sku and sku == r["sku"]) or (offer_id and offer_id == r["offer_id"])
                    or (listing_id and listing_id == r.get("listing_id"))):
                raise ComplianceBlocked("Item, SKU or offer is quarantined")
    except ComplianceBlocked:
        raise
    except Exception as exc:
        raise ComplianceBlocked("Compliance state unavailable; no action permitted") from exc
