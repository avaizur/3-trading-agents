"""Evaluate the actual Terraform definition locally; never initialize providers."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture(scope="module")
def states(tmp_path_factory):
    terraform = shutil.which("terraform")
    if not terraform:
        pytest.skip("Terraform is required to evaluate the workflow definition")
    source = (Path(__file__).parents[2] / "infra/terraform/commerce_serverless.tf").read_text()
    expression = 'jsonencode(' + source.split('definition = jsonencode(', 1)[1].split('\n  })', 1)[0] + '\n})'
    expression = expression.replace('${var.project_name}', 'test')
    expression = expression.replace('${data.aws_caller_identity.commerce_current.account_id}', '123456789012')
    expression = expression.replace('aws_sns_topic.commerce_daily_watch.arn', '"arn:aws:sns:eu-west-2:123456789012:test"')
    directory = tmp_path_factory.mktemp("workflow")
    (directory / "main.tf").write_text("locals {\nworkflow = " + expression + "\n}\n")
    # No backend or provider configuration; evaluate only a local value.
    result = subprocess.run(
        [terraform, "console"], input='local.workflow\n',
        cwd=directory, text=True, capture_output=True, check=True,
    )
    return json.loads(json.loads(result.stdout))["States"]


def test_success_path_reaches_notification(states):
    assert states["InitializeDailyRun"]["Next"] == "DiscoverSupplierProducts"
    assert states["DiscoverSupplierProducts"]["Next"] == "RunCommerceWatch"
    assert states["RunCommerceWatch"]["Next"] == "CheckWatchProgress"
    assert states["CheckWatchProgress"]["Default"] == "RunReplenishment"
    assert states["RunReplenishment"]["Next"] == "FormatDailySummary"
    assert states["FormatDailySummary"]["Next"] == "SendDailySummary"
    assert states["SendDailySummary"]["ResultPath"] is None
    assert states["SendDailySummary"]["Next"] == "CheckDailyOutcome"
    assert states["CheckDailyOutcome"]["Choices"][0]["Next"] == "DailyRunSucceeded"
    assert states["CheckDailyOutcome"]["Default"] == "DailyRunFailed"
    assert states["DailyRunFailed"]["Type"] == "Fail"
    assert states["DailyRunSucceeded"]["Type"] == "Succeed"


@pytest.mark.parametrize("name", [
    "DiscoverSupplierProducts", "RunCommerceWatch", "ContinueCommerceWatch",
])
def test_upstream_task_failure_preserves_stock_protection(states, name):
    state = states[name]
    assert "Retry" not in state
    assert state["Catch"] == [{
        "ErrorEquals": ["States.ALL"],
        "ResultPath": "$.failure",
        "Next": "RunReplenishment",
    }]


def test_replenishment_failure_reaches_summary_without_overwriting_upstream_error(states):
    state = states["RunReplenishment"]
    assert "Retry" not in state
    assert state["Catch"] == [{
        "ErrorEquals": ["States.ALL"],
        "ResultPath": "$.replenishment_failure",
        "Next": "FormatDailySummary",
    }]


def test_formatter_failure_has_independent_notification(states):
    formatter = states["FormatDailySummary"]
    assert formatter["Retry"][0]["MaxAttempts"] == 2
    assert formatter["Catch"][0]["ErrorEquals"] == ["States.ALL"]
    fallback = states[formatter["Catch"][0]["Next"]]
    assert fallback["Resource"] == "arn:aws:states:::sns:publish"
    assert "Message" in fallback["Parameters"]  # No dependency on formatter output.
    assert fallback["Next"] == "DailyRunFailed"


@pytest.mark.parametrize("name", ["SendDailySummary", "SendFallbackSummary"])
def test_notifications_retry_transient_failures(states, name):
    assert states[name]["Retry"][0]["MaxAttempts"] == 3
    assert "States.TaskFailed" in states[name]["Retry"][0]["ErrorEquals"]


def test_watch_continuation_reuses_run_and_passes_cursor(states):
    choices = states['CheckWatchProgress']['Choices']
    assert choices[0] == {'Variable': '$.watch.watch.ok', 'BooleanEquals': False, 'Next': 'WatchFailed'}
    assert choices[1]['Next'] == 'ContinueCommerceWatch'
    continuation = states['ContinueCommerceWatch']
    assert continuation['Parameters']['Payload']['cursor.$'] == '$.watch.watch.cursor'
    assert continuation['Parameters']['Payload']['run_id.$'] == '$.run_id'
    assert continuation['Next'] == 'CheckWatchProgress'
    assert states['WatchFailed']['ResultPath'] == '$.failure'
    assert states['WatchFailed']['Next'] == 'RunReplenishment'


@pytest.mark.parametrize('name', ['DiscoverSupplierProducts', 'RunCommerceWatch', 'ContinueCommerceWatch', 'RunReplenishment'])
def test_all_workflow_tasks_request_bounded_responses(states, name):
    assert states[name]['Parameters']['Payload']['workflow'] is True
    assert states[name]['Parameters']['Payload']['run_id.$'] == '$.run_id'


def test_sns_success_cannot_erase_stage_failure(states):
    assert states['SendDailySummary']['ResultPath'] is None
    assert states['SendFallbackSummary']['Next'] == 'DailyRunFailed'
    assert states['CheckDailyOutcome']['Default'] == 'DailyRunFailed'
