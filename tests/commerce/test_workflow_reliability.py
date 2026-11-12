"""Offline integration checks for bounded artifacts and truthful outcomes."""
import importlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.commerce.workflow_results import commit_result, load_result, load_stage


class MemoryTable:
    def __init__(self):
        self.items = {}
        self.updates = []

    def put_item(self, Item):
        assert len(json.dumps(Item).encode()) < 400 * 1024
        self.items[Item['PK'], Item['SK']] = Item

    def get_item(self, Key, **kwargs):
        assert kwargs.get('ConsistentRead')
        return {'Item': self.items.get((Key['PK'], Key['SK']))}

    def query(self, **kwargs):
        assert kwargs['ConsistentRead']
        return {'Items': [v for (_, sk), v in self.items.items() if sk.startswith('COMMIT#' + self.stage + '#')]}

    def update_item(self, **kwargs):
        self.updates.append(kwargs)


def test_large_details_round_trip_with_bounded_items_and_response():
    table = MemoryTable()
    value = {'decisions': [{'evidence': '測試"\\' * 100_000}]}
    ref = commit_result(table, 'run', 'watch', value)
    assert len(json.dumps(ref).encode()) < 1024
    assert load_result(table, ref) == value
    table.stage = 'watch'
    assert load_stage(table, 'run', 'watch') == [value]


def test_uncommitted_chunks_are_not_reported():
    table = MemoryTable()
    from src.commerce.workflow_results import save_result
    save_result(table, 'run', 'watch', {'decisions': [1]})
    table.stage = 'watch'
    assert load_stage(table, 'run', 'watch') == []


def test_stage_query_paginates():
    table = Mock()
    table.query.side_effect = [{'Items': [], 'LastEvaluatedKey': {'PK': 'next'}}, {'Items': []}]
    assert load_stage(table, 'run', 'watch') == []
    assert table.query.call_args.kwargs['ExclusiveStartKey'] == {'PK': 'next'}


def test_discovery_fetch_errors_cannot_be_success(monkeypatch):
    from src.commerce import godropship_discovery as discovery
    monkeypatch.setattr(discovery, '_fetch', Mock(side_effect=TimeoutError()))
    progress = {}
    assert discovery.discover_products(progress=progress) == []
    assert progress['fetch_errors'] == len(discovery.SOURCE_URLS)
    assert progress['partial']
    summary = importlib.import_module('src.lambda.commerce_daily_summary.handler')
    response = summary.build_summary({'discovery': {'Payload': progress}})
    assert response['ok'] is False
    assert response['status'] == 'FAILED'
    assert 'Discovery fetch errors: 3' in response['message']


def test_robot_verification_counts_as_fetch_failure(monkeypatch):
    from src.commerce import godropship_discovery as discovery
    monkeypatch.setattr(discovery, '_fetch', lambda url: 'VERYFICATIONROBOTFORM')
    progress = {}
    assert discovery.discover_products(progress=progress) == []
    assert progress['fetch_errors'] == len(discovery.SOURCE_URLS)


def test_discovery_handler_returns_small_reference(monkeypatch):
    handler = importlib.import_module('src.lambda.commerce_supplier_discovery.handler')
    table = MemoryTable()
    monkeypatch.setenv('COMMERCE_TABLE_NAME', 'test')
    monkeypatch.setattr(handler, 'DynamoCommerceStore', lambda **kw: SimpleNamespace(table=table))
    monkeypatch.setattr(handler, 'discover_products', lambda **kw: [])
    monkeypatch.setattr(handler, 'save_new_products', lambda *a: {'large_details': 'x' * 300_000})
    response = handler.lambda_handler({'workflow': True, 'run_id': 'run'}, None)
    assert len(json.dumps(response)) < 1024
    assert load_result(table, response['reference'])['large_details'] == 'x' * 300_000


def test_replenishment_paginates_and_preserves_compliance_blocks(monkeypatch):
    handler = importlib.import_module('src.lambda.commerce_replenishment.handler')
    from src.commerce.compliance import ComplianceBlocked
    table = MemoryTable()
    calls = []
    def scan(**kwargs):
        calls.append(kwargs)
        if 'ExclusiveStartKey' not in kwargs:
            return {'Items': [], 'LastEvaluatedKey': {'PK': 'next'}}
        return {'Items': [{'sku': 'BLOCKED', 'offer_id': 'OFFER'}]}
    table.scan = scan
    monkeypatch.setenv('COMMERCE_TABLE_NAME', 'test')
    monkeypatch.setattr(handler, 'DynamoCommerceStore', lambda **kw: SimpleNamespace(table=table))
    monkeypatch.setattr(handler, 'require_compliance_clear', Mock(side_effect=ComplianceBlocked('quarantined')))
    token = Mock(side_effect=AssertionError('No eBay'))
    monkeypatch.setattr(handler, 'load_access_token', token)
    response = handler.lambda_handler({'workflow': True, 'run_id': 'run'}, None)
    result = load_result(table, response['reference'])
    assert result['checked'] == 1
    assert result['results'][0]['status'] == 'COMPLIANCE_BLOCKED'
    assert calls[1]['ExclusiveStartKey'] == {'PK': 'next'}
    assert len(json.dumps(response)) < 1024
    token.assert_not_called()


def test_summary_aggregates_continuations_and_keeps_all_approval_links(monkeypatch):
    handler = importlib.import_module('src.lambda.commerce_daily_summary.handler')
    batches = {
        'discovery': [{'discovered': 2, 'imported': 1}],
        'watch': [
            {'partial': True, 'watch_counts': {'PASS': 1}, 'decisions': [{
                'supplier_sku': 'A', 'pipeline': {'approval_request_created': True, 'approval_url': 'https://example.test/A'}}]},
            {'partial': False, 'watch_counts': {'PASS': 2}, 'decisions': [{
                'supplier_sku': 'B', 'pipeline': {'approval_request_created': True, 'approval_url': 'https://example.test/B'}}]}],
        'replenishment': [{'checked': 0}],
    }
    monkeypatch.setenv('COMMERCE_TABLE_NAME', 'test')
    monkeypatch.setattr(handler, 'DynamoCommerceStore', lambda **kw: SimpleNamespace(table=object()))
    monkeypatch.setattr(handler, 'load_stage', lambda table, run_id, stage: batches[stage])
    response = handler.lambda_handler({'run_id': 'run'}, None)
    assert response['ok'] is True
    assert 'Market PASS: 3' in response['message']
    assert 'https://example.test/A' in response['message']
    assert 'https://example.test/B' in response['message']
    assert '2 approvals waiting' in response['subject']


def test_email_is_bounded_without_cutting_urls():
    handler = importlib.import_module('src.lambda.commerce_daily_summary.handler')
    decisions = [{'supplier_sku': str(i), 'product_name': 'x' * 100,
                  'pipeline': {'approval_request_created': True,
                               'approval_url': 'https://example.test/' + str(i)}} for i in range(1000)]
    response = handler.lambda_handler({'watch': {'watch': {'decisions': decisions}}}, None)
    assert len(json.dumps(response).encode()) < 64 * 1024
    assert 'Email detail truncated' in response['message']
    assert '1000 approvals waiting' not in response['subject']  # Missing stages are partial.
