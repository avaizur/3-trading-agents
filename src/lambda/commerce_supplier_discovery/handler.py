"""Discover conservative Go Dropship candidates for the commerce pipeline."""

from __future__ import annotations

import os

from src.commerce.workflow_results import commit_result

from src.commerce.dynamo_storage import DynamoCommerceStore
from src.commerce.godropship_discovery import (
    discover_products,
    save_new_products,
)


def lambda_handler(event, context):
    table_name = os.environ["COMMERCE_TABLE_NAME"]

    max_products = int(
        os.environ.get(
            "DISCOVERY_MAX_PRODUCTS",
            "20",
        )
    )

    store = DynamoCommerceStore(
        table_name=table_name,
    )

    progress = {}
    # Reserve half the Lambda runtime for persistence and response handling.
    remaining = context.get_remaining_time_in_millis() / 1000 if context else 120
    products = discover_products(
        max_products=max_products,
        time_budget_seconds=min(60, max(0, remaining - 60)),
        progress=progress,
    )

    result = save_new_products(
        store,
        products,
    )

    response = {
        "ok": not bool(progress.get("fetch_errors")),
        "supplier": "Go Dropship",
        **result,
        **progress,
        "products": [
            {
                "sku": item.sku,
                "title": item.title,
                "supplier_cost": item.cost,
                "stock": item.stock,
                "lane": item.lane.value,
                "source_url": item.url,
            }
            for item in products
        ],
        "publishing_performed": False,
        "ordering_performed": False,
    }

    if event.get("workflow"):
        reference = commit_result(store.table, event["run_id"], "discovery", response)
        return {"ok": response["ok"], "partial": bool(response.get("partial")),
                "reference": reference}
    return response
