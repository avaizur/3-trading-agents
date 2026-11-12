from src.commerce.godropship_discovery import _parse_product_page
from src.commerce.schemas import ProductLane


def test_parse_safe_product():
    html = """
    <html>
      <h1>3pcs Radiator Cleaner Brush 78cm Flexible Long Duster</h1>
      <div>
        Item Code : HOM-TEST01
        Weight : 300.00 g
        UK Stock : 99
        Price : £5.74
      </div>
    </html>
    """

    product = _parse_product_page(
        "https://www.godropship.co.uk/test-product",
        html,
    )

    assert product is not None
    assert product.sku == "HOM-TEST01"
    assert product.cost == 5.74
    assert product.stock == 99
    assert product.lane is ProductLane.EVERGREEN


def test_reject_low_stock():
    html = """
    <html>
      <h1>Simple Kitchen Storage Product</h1>
      <div>
        Item Code : HOM-TEST02
        UK Stock : 10
        Price : £6.50
      </div>
    </html>
    """

    assert _parse_product_page(
        "https://www.godropship.co.uk/test",
        html,
    ) is None


def test_reject_risky_product():
    html = """
    <html>
      <h1>Reusable Medical Incontinence Bed Pad</h1>
      <div>
        Item Code : MED-TEST01
        UK Stock : 100
        Price : £7.16
      </div>
    </html>
    """

    assert _parse_product_page(
        "https://www.godropship.co.uk/test",
        html,
    ) is None


def test_seasonal_classification():
    html = """
    <html>
      <h1>Christmas Decorative Storage Ornament</h1>
      <div>
        Item Code : XMS-TEST01
        UK Stock : 100
        Price : £7.00
      </div>
    </html>
    """

    product = _parse_product_page(
        "https://www.godropship.co.uk/test",
        html,
    )

    assert product is not None
    assert product.lane is ProductLane.SEASONAL


def test_discovery_returns_collected_products_when_budget_expires(monkeypatch):
    from src.commerce import godropship_discovery as discovery

    clock = [0.0]
    calls = []
    product = discovery.DiscoveredSupplierProduct(
        "SAFE-1", "Safe household item", 6.0, 99, "https://example.test/item",
        ProductLane.EVERGREEN,
    )

    def fetch(url):
        calls.append(url)
        clock[0] += 10
        return "page"

    monkeypatch.setattr(discovery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(discovery, "_fetch", fetch)
    monkeypatch.setattr(discovery, "_product_links", lambda _: ["item1", "item2", "item3"])
    monkeypatch.setattr(discovery, "_parse_product_page", lambda *_: product)
    progress = {}
    products = discovery.discover_products(
        time_budget_seconds=50, request_pause_seconds=0, progress=progress,
    )
    assert products == [product]
    assert len(calls) == 4  # Three source pages and one product; no extra fetch.
    assert progress == {"partial": True, "stop_reason": "DISCOVERY_TIME_BUDGET", "fetch_errors": 0, "source_pages_fetched": 3}


def test_discovery_completed_batch_is_not_partial(monkeypatch):
    from src.commerce import godropship_discovery as discovery

    monkeypatch.setattr(discovery, "_fetch", lambda _: "page")
    monkeypatch.setattr(discovery, "_product_links", lambda _: [])
    progress = {}
    assert discovery.discover_products(progress=progress) == []
    assert progress == {"partial": False, "stop_reason": None, "fetch_errors": 0, "source_pages_fetched": 3}


def test_discovery_exhausted_budget_does_not_fetch(monkeypatch):
    from src.commerce import godropship_discovery as discovery

    def unexpected_fetch(_):
        raise AssertionError("No time available for a network request")

    monkeypatch.setattr(discovery, "_fetch", unexpected_fetch)
    progress = {}
    assert discovery.discover_products(time_budget_seconds=0, progress=progress) == []
    assert progress["partial"] is True


def test_discovery_handler_reserves_time_and_reports_partial(monkeypatch):
    import importlib
    from types import SimpleNamespace

    handler = importlib.import_module("src.lambda.commerce_supplier_discovery.handler")
    monkeypatch.setenv("COMMERCE_TABLE_NAME", "test")
    monkeypatch.setattr(handler, "DynamoCommerceStore", lambda **_: object())
    captured = {}

    def discover(**kwargs):
        captured.update(kwargs)
        kwargs["progress"].update(partial=True, stop_reason="DISCOVERY_TIME_BUDGET")
        return []

    monkeypatch.setattr(handler, "discover_products", discover)
    monkeypatch.setattr(handler, "save_new_products", lambda *_: {"discovered": 0, "imported": 0})
    result = handler.lambda_handler({}, SimpleNamespace(get_remaining_time_in_millis=lambda: 90000))
    assert captured["time_budget_seconds"] == 30
    assert result["partial"] is True
    assert result["stop_reason"] == "DISCOVERY_TIME_BUDGET"
    assert result["publishing_performed"] is False
    assert result["ordering_performed"] is False
