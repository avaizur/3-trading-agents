import importlib.util
from pathlib import Path

import pytest


HANDLER_PATH = (
    Path(__file__).parents[2]
    / "src"
    / "lambda"
    / "commerce_daily_summary"
    / "handler.py"
)

spec = importlib.util.spec_from_file_location("commerce_daily_summary_handler", HANDLER_PATH)
module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(module)


def test_summary_contains_only_actionable_approval_link():
    event = {
        "discovery": {
            "Payload": {
                "discovered": 20,
                "imported": 16,
            }
        },
        "watch": {
            "watch": {
                "watch_counts": {
                    "PASS": 33,
                    "REJECT": 2,
                    "NEEDS_REFRESH": 1,
                },
                "pipeline_counts": {
                    "READY_FOR_HUMAN_REVIEW": 16,
                    "REVIEW": 12,
                    "ALREADY_LIVE": 5,
                },
                "decisions": [
                    {
                        "supplier_sku": "HOM-76522",
                        "product_name": "Christmas Gift Bags",
                        "market_price": 8.35,
                        "expected_profit": 3.24,
                        "expected_margin": 0.388,
                        "pipeline": {
                            "approval_request_created": True,
                            "approval_url": "https://example.test/review?token=abc",
                        },
                    },
                    {
                        "supplier_sku": "NO-LINK",
                        "product_name": "Not Ready",
                        "pipeline": {
                            "approval_request_created": False,
                            "approval_error": "Verified facts not ready.",
                        },
                    },
                ],
            }
        },
        "replenishment": {
            "replenishment": {
                "checked": 2,
                "results": [
                    {
                        "sku": "LIVE-1",
                        "status": "IN_STOCK",
                    },
                    {
                        "sku": "GEM-76624",
                        "status": "BLOCKED",
                        "reason": "Fresh supplier check failed: ValueError",
                    },
                ],
            }
        },
    }

    result = module.lambda_handler(event, None)

    assert result["subject"] == "3 Trading Agents - 1 approval waiting"
    assert "HOM-76522 - Christmas Gift Bags" in result["message"]
    assert "https://example.test/review?token=abc" in result["message"]
    assert "NO-LINK" not in result["message"]
    assert "Market price: £8.35" in result["message"]
    assert "Expected profit: £3.24" in result["message"]
    assert "Margin: 38.8%" in result["message"]
    assert "GEM-76624: WARNING - BLOCKED" in result["message"]
    assert "No automatic supplier orders were placed." in result["message"]


def test_summary_handles_no_approvals():
    event = {
        "discovery": {"Payload": {}},
        "watch": {
            "watch": {
                "watch_counts": {},
                "pipeline_counts": {},
                "decisions": [],
            }
        },
        "replenishment": {
            "replenishment": {
                "checked": 0,
                "results": [],
            }
        },
    }

    result = module.lambda_handler(event, None)

    assert result["subject"] == "3 Trading Agents - Daily Commerce Watch PARTIAL"
    assert "No new approval links require action today." in result["message"]


def test_summary_reports_failure_and_retains_completed_results():
    result = module.build_summary({
        "failure": {"Error": "States.Timeout", "Cause": "internal details"},
        "discovery": {"Payload": {"discovered": 7, "imported": 2}},
    })
    assert "FAILED" in result["subject"]
    assert "Run status: FAILED" in result["message"]
    assert "States.Timeout" in result["message"]
    assert "Upstream workflow stage failed" in result["message"]
    assert "Products discovered: 7" in result["message"]
    assert "internal details" not in result["message"]


def test_summary_reports_partial_discovery_and_watch():
    result = module.build_summary({
        "discovery": {"Payload": {"partial": True}},
        "watch": {"watch": {"partial": True}},
    })
    assert "PARTIAL" in result["subject"]
    assert "discovery: partial completion" in result["message"]
    assert "watch: partial completion" in result["message"]


def test_summary_missing_stages_is_not_success():
    result = module.build_summary({})
    assert "Run status: PARTIAL" in result["message"]
    assert result["ok"] is False


@pytest.mark.parametrize("reason", [
    "Unable to read current eBay quantity: ValueError",
    "eBay quantity update failed: inventory unavailable",
])
def test_summary_reports_replenishment_errors_as_partial_and_preserves_results(reason):
    result = module.build_summary({
        "discovery": {"Payload": {"discovered": 7, "imported": 2}},
        "watch": {"watch": {"watch_counts": {"PASS": 3}}},
        "replenishment": {"replenishment": {
            "checked": 2,
            "results": [
                {"sku": "LIVE-1", "status": "IN_STOCK"},
                {"sku": "LIVE-2", "status": "ERROR", "reason": reason},
            ],
        }},
    })

    assert "PARTIAL" in result["subject"]
    assert "Run status: PARTIAL" in result["message"]
    assert "Products discovered: 7" in result["message"]
    assert "New supplier products imported: 2" in result["message"]
    assert "Market PASS: 3" in result["message"]
    assert "Live listings checked: 2" in result["message"]
    assert "LIVE-1: In stock" in result["message"]
    assert f"LIVE-2: WARNING - ERROR: {reason}" in result["message"]
    assert "Attention: 1 live listing could not be safely replenished." in result["message"]


def test_workflow_failure_takes_precedence_over_replenishment_error():
    result = module.build_summary({
        "failure": {"Error": "States.Timeout"},
        "replenishment": {"replenishment": {
            "results": [{"sku": "LIVE-1", "status": "ERROR", "reason": "Update failed"}],
        }},
    })

    assert "FAILED" in result["subject"]
    assert "Run status: FAILED" in result["message"]
    assert "LIVE-1: WARNING - ERROR: Update failed" in result["message"]


def test_success_with_live_listing_keeps_workflow_status():
    response = module.build_summary({
        'discovery': {'Payload': {'discovered': 1}},
        'watch': {'watch': {'watch_counts': {'PASS': 1}}},
        'replenishment': {'replenishment': {'checked': 1, 'results': [
            {'sku': 'LIVE', 'status': 'IN_STOCK'}]}},
    })
    assert response['ok'] is True
    assert response['status'] == 'SUCCESS'


def test_summary_reports_stock_protection_after_upstream_failure():
    result = module.build_summary({
        "failure": {"Error": "CommerceWatchIncomplete"},
        "replenishment": {"replenishment": {"checked": 1, "results": [{
            "sku": "GEM-76735",
            "status": "STOCK_PROTECTED",
            "reason": "Supplier stock is unavailable.",
        }]}},
    })
    assert result["status"] == "FAILED"
    assert "GEM-76735: eBay quantity set to zero." in result["message"]


def test_summary_reports_both_task_failures():
    result = module.build_summary({
        "failure": {"Error": "UpstreamError"},
        "replenishment_failure": {"Error": "ProtectionError"},
    })
    assert result["status"] == "FAILED"
    assert "UpstreamError" in result["message"]
    assert "ProtectionError" in result["message"]
