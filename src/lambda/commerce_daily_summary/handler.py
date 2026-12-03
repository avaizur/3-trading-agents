from __future__ import annotations

from typing import Any
from collections import Counter
import os

from src.commerce.dynamo_storage import DynamoCommerceStore
from src.commerce.workflow_results import load_stage


def _payload(event: dict[str, Any], *path: str) -> dict[str, Any]:
    current: Any = event

    for key in path:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)

    return current if isinstance(current, dict) else {}


def _money(value: Any) -> str:
    try:
        return f"£{float(value):.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _margin(value: Any) -> str:
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "n/a"


def build_summary(event: dict[str, Any]) -> dict[str, Any]:
    discovery = _payload(event, "discovery", "Payload")
    watch = _payload(event, "watch", "watch")
    replenishment = _payload(event, "replenishment", "replenishment")

    watch_counts = watch.get("watch_counts") or {}
    pipeline_counts = watch.get("pipeline_counts") or {}
    decisions = watch.get("decisions") or []
    replenishment_results = replenishment.get("results") or []

    approvals: list[dict[str, Any]] = []

    for decision in decisions:
        if not isinstance(decision, dict):
            continue

        pipeline = decision.get("pipeline") or {}

        if (
            pipeline.get("approval_request_created") is True
            and pipeline.get("approval_url")
        ):
            approvals.append(
                {
                    "sku": decision.get("supplier_sku", "UNKNOWN"),
                    "name": decision.get("product_name", "Unnamed product"),
                    "market_price": decision.get("market_price"),
                    "profit": decision.get("expected_profit"),
                    "margin": decision.get("expected_margin"),
                    "url": pipeline["approval_url"],
                }
            )

    blocked = [
        item
        for item in replenishment_results
        if isinstance(item, dict)
        and item.get("status") in {"BLOCKED", "ERROR", "COMPLIANCE_BLOCKED"}
    ]

    subject = (
        f"3 Trading Agents - {len(approvals)} "
        f"approval{'s' if len(approvals) != 1 else ''} waiting"
    )

    failure = event.get("failure")
    replenishment_failure = event.get("replenishment_failure")
    partial_stages = [
        name for name, payload in (("discovery", discovery), ("watch", watch))
        if payload.get("partial")
    ]
    replenishment_errors = any(
        isinstance(item, dict) and item.get("status") == "ERROR"
        for item in replenishment_results
    )
    stage_errors = (discovery.get("fetch_errors", 0)
                    or (watch.get("refresh_counts") or {}).get("ERROR", 0)
                    or any("ERROR" in key and value for key, value in pipeline_counts.items())
                    or any((d.get("pipeline") or {}).get("error") for d in decisions))
    missing = [name for name, payload in (("discovery", discovery), ("watch", watch),
                                          ("replenishment", replenishment)) if not payload]
    explicit_failure = any(p.get("ok") is False for p in (discovery, watch, replenishment))
    status = "FAILED" if failure or replenishment_failure or stage_errors or explicit_failure else "PARTIAL" if partial_stages or replenishment_errors or missing else "SUCCESS"
    if status != "SUCCESS":
        subject = f"3 Trading Agents - Daily Commerce Watch {status}"

    lines = [
        "3 Trading Agents - Daily Commerce Review",
        "",
        f"Run status: {status}",
        "SUMMARY",
        f"Products discovered: {discovery.get('discovered', 0)}",
        f"New supplier products imported: {discovery.get('imported', 0)}",
        f"Market PASS: {watch_counts.get('PASS', 0)}",
        f"Market REJECT: {watch_counts.get('REJECT', 0)}",
        f"Needs refresh: {watch_counts.get('NEEDS_REFRESH', 0)}",
        (
            "Ready for human review: "
            f"{pipeline_counts.get('READY_FOR_HUMAN_REVIEW', 0)}"
        ),
        f"Caution / review: {pipeline_counts.get('REVIEW', 0)}",
        f"Already live: {pipeline_counts.get('ALREADY_LIVE', 0)}",
        "",
        f"ACTIONABLE APPROVALS: {len(approvals)}",
    ]

    lines.append("Missing/skipped stages: " + (", ".join(missing) if missing else "none"))
    lines.append(f"Discovery fetch errors: {discovery.get('fetch_errors', 0)}")
    lines.append(f"Watch refresh errors: {(watch.get('refresh_counts') or {}).get('ERROR', 0)}")
    if failure:
        lines.append(
            f"Upstream workflow stage failed: {failure.get('Error', 'Unknown error')}."
        )
    if replenishment_failure:
        lines.append(
            f"Live listing monitoring failed: {replenishment_failure.get('Error', 'Unknown error')}."
        )
    for stage in partial_stages:
        lines.append(f"{stage}: partial completion; remaining products were deferred.")

    if approvals:
        for approval in approvals:
            lines.extend(
                [
                    "",
                    f"{approval['sku']} - {approval['name']}",
                    (
                        f"Market price: {_money(approval['market_price'])} | "
                        f"Expected profit: {_money(approval['profit'])} | "
                        f"Margin: {_margin(approval['margin'])}"
                    ),
                    f"Review / Approve: {approval['url']}",
                ]
            )
    else:
        lines.append("No new approval links require action today.")

    lines.extend(
        [
            "",
            "LIVE LISTING MONITORING",
            f"Live listings checked: {replenishment.get('checked', 0)}",
        ]
    )

    for item in replenishment_results:
        if not isinstance(item, dict):
            continue

        item_status = item.get("status", "UNKNOWN")
        sku = item.get("sku", "UNKNOWN")

        if item_status == "IN_STOCK":
            lines.append(f"{sku}: In stock")
        elif item_status in {"BLOCKED", "ERROR", "COMPLIANCE_BLOCKED"}:
            lines.append(
                f"{sku}: WARNING - {item_status}: "
                f"{item.get('reason', 'No reason supplied')}"
            )
        elif item_status == "STOCK_PROTECTED":
            lines.append(f"{sku}: eBay quantity set to zero. {item.get('reason', '')}")
        elif item_status == "DRY_RUN_STOCK_PROTECTION":
            lines.append(f"{sku}: Would set eBay quantity to zero. {item.get('reason', '')}")
        elif item_status == "DRY_RUN_REPLENISH":
            lines.append(f"{sku}: Would replenish after safety checks")
        elif item.get("replenished"):
            lines.append(f"{sku}: Replenished safely to quantity 1")
        else:
            lines.append(f"{sku}: {item_status}")

    lines.extend(
        [
            "",
            "SAFETY",
            "No automatic supplier orders were placed.",
            "No product was automatically published without human approval.",
        ]
    )

    if blocked:
        lines.extend(
            [
                "",
                (
                    f"Attention: {len(blocked)} live listing"
                    f"{'s' if len(blocked) != 1 else ''} "
                    "could not be safely replenished."
                ),
            ]
        )

    return {
        "subject": subject,
        "message": "\n".join(lines),
        "ok": status == "SUCCESS",
        "status": status,
    }


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    del context
    if event.get("run_id"):
        table = DynamoCommerceStore(table_name=os.environ["COMMERCE_TABLE_NAME"]).table
        discovery_batches = load_stage(table, event["run_id"], "discovery")
        watch_batches = load_stage(table, event["run_id"], "watch")
        replenishment_batches = load_stage(table, event["run_id"], "replenishment")
        # Commit UUIDs are unordered: final completion is the batch with partial=False.
        watch = {}
        if watch_batches:
            watch = {"partial": not any(not b.get("partial") for b in watch_batches),
                     "decisions": [d for b in watch_batches for d in b.get("decisions", [])]}
            for field in ("watch_counts", "pipeline_counts", "refresh_counts"):
                counts = Counter()
                for batch in watch_batches:
                    counts.update(batch.get(field, {}))
                watch[field] = dict(counts)
        event = {**event,
                 "discovery": {"Payload": discovery_batches[-1] if discovery_batches else {}},
                 "watch": {"watch": watch},
                 "replenishment": {"replenishment": replenishment_batches[-1] if replenishment_batches else {}}}
    response = build_summary(event)
    if event.get("run_id"):
        response["message"] += "\nDetailed results: DAILY_RUN#" + event["run_id"]
    # SNS and Step Functions both have 256 KiB limits. Never split a review URL.
    if len(response["message"].encode("utf-8")) > 48000:
        lines = response["message"].splitlines()
        kept = []
        size = 0
        for line in lines:
            if size + len(line.encode("utf-8")) + 1 > 46000:
                break
            kept.append(line)
            size += len(line.encode("utf-8")) + 1
        response["message"] = "\n".join(kept) + "\nEmail detail truncated; inspect DAILY_RUN#" + str(event.get("run_id", "unknown"))
    return response
