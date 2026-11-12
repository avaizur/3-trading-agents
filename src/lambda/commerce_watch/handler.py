"""Daily Commerce Watch Lambda.

Reads supplier-backed products from DynamoDB, refreshes stale/missing
market evidence from eBay, applies the deterministic profit gate when
all economics are available, and persists a watch-run summary.

For products whose market_validation_status is PASS, the three-agent
pipeline (Scout -> Seller/Commercial -> Critic) is run and agent
evaluations are persisted in DynamoDB.

A successful three-agent result stops at READY_FOR_HUMAN_REVIEW.
Human approval is required before a candidate can move to
APPROVED_FOR_LISTING and before an eBay draft can be created.

Safety:
- never auto-approves
- never creates a draft before human candidate approval
- never publishes
- never reprices marketplace listings
- never places supplier orders
"""

from __future__ import annotations

import os
import json

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from src.commerce.approval_service import (
    create_candidate_approval,
    create_publish_approval,
    find_active_candidate_approval,
)
from src.commerce.listing_facts_store import ListingFactsStore
from src.commerce.workflow_results import commit_result
from src.commerce.dynamo_storage import DynamoCommerceStore
from src.commerce.live_market_refresh import (
    load_ebay_adapter,
    refresh_product_market,
)
from src.commerce.ebay_inventory_service import (
    load_access_token,
    prepare_offer,
)
from src.commerce.schemas import (
    CandidateStatus,
    MarketValidationStatus,
    PipelineGateStatus,
)
from src.commerce.three_agent_pipeline import ThreeAgentPipeline


MARKET_EVIDENCE_MAX_AGE = timedelta(hours=24)


SUMMARY_RESERVE_MS = 60_000
# Cover the default six-hour async event age plus retries and runtime.
FACTS_REQUEST_LEASE = timedelta(hours=7)


def _time_low(context):
    return context is not None and context.get_remaining_time_in_millis() <= SUMMARY_RESERVE_MS


def _facts_ready(facts):
    return bool(facts) and facts.get("listing_facts_complete") is not False and all(
        facts.get(key)
        for key in ("ebay_title", "ebay_category_id", "image_urls", "condition", "aspects")
    )


def _request_listing_facts(table, product, function_name, region):
    now = _utc_now()
    # Serialize concurrent Watch runs. Retain the lease on ambiguous failures:
    # AWS may have accepted the event even if the response was lost.
    try:
        table.put_item(
            Item={
                "PK": f"LISTING_FACTS_REQUEST#EBAY#{product.supplier_sku}",
                "SK": "META",
                "entity_type": "LISTING_FACTS_REQUEST",
                "expires_at": int((now + FACTS_REQUEST_LEASE).timestamp()),
            },
            ConditionExpression="attribute_not_exists(PK) OR expires_at <= :now",
            ExpressionAttributeValues={":now": int(now.timestamp())},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return "PENDING"
        raise
    client = boto3.client(
        "lambda", region_name=region,
        config=Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1}),
    )
    response = client.invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=json.dumps({
            "supplier_name": product.supplier_name,
            "supplier_sku": product.supplier_sku,
        }).encode("utf-8"),
    )
    if response.get("StatusCode") != 202:
        raise RuntimeError("Listing Facts asynchronous request was not accepted.")
    return "QUEUED"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _watch_status(product, now: datetime) -> tuple[str, str]:
    validations_complete = all(
        (
            product.market_price_validated,
            product.platform_fees_validated,
            product.return_allowance_validated,
        )
    )

    if not validations_complete:
        return (
            "NEEDS_REFRESH",
            "Market price, platform fees, or return allowance needs validation.",
        )

    if product.updated_at is None:
        return (
            "NEEDS_REFRESH",
            "No market evidence timestamp is available.",
        )

    updated_at = product.updated_at

    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)

    age = now - updated_at.astimezone(timezone.utc)

    if age > MARKET_EVIDENCE_MAX_AGE:
        return (
            "NEEDS_REFRESH",
            "Market evidence is older than 24 hours.",
        )

    return (
        product.market_validation_status.value,
        "Existing market validation is still current.",
    )


def _to_dynamo(value):
    if isinstance(value, float):
        return Decimal(str(value))

    if isinstance(value, list):
        return [_to_dynamo(item) for item in value]

    if isinstance(value, dict):
        return {
            key: _to_dynamo(item)
            for key, item in value.items()
        }

    return value


def lambda_handler(event, context):
    event = event or {}
    now = _utc_now()
    run_id = uuid4().hex[:12]
    watch_run_id = f"WATCH#{run_id}"

    table_name = os.environ["COMMERCE_TABLE_NAME"]
    aws_region = os.environ.get("AWS_REGION", "eu-west-2")
    ebay_secret_id = os.environ.get(
        "EBAY_SECRET_ID",
        "3-trading-agents/ebay-production",
    )
    approval_base_url = os.environ.get(
        "APPROVAL_BASE_URL",
        "",
    )

    store = DynamoCommerceStore(
        table_name=table_name,
        region_name=aws_region,
    )

    pipeline = ThreeAgentPipeline(db=store)

    products = sorted(store.list_supplier_backed_products(),
                      key=lambda p: (p.supplier_name, p.supplier_sku))
    cursor = event.get("cursor")
    if event.get("workflow") and cursor:
        products = [p for p in products if [p.supplier_name, p.supplier_sku] > cursor]


    supplier_counts = Counter()
    watch_counts = Counter()
    refresh_counts = Counter()
    pipeline_counts = Counter()

    decisions = []
    adapter = None

    partial = False
    next_cursor = cursor
    for product in products:
        if _time_low(context) or (event.get("workflow") and len(decisions) >= 10):
            partial = True
            break
        supplier_counts[product.supplier_name] += 1

        initial_status, initial_reason = _watch_status(
            product=product,
            now=now,
        )

        refresh_evidence = {
            "attempted": False,
            "refreshed": False,
        }

        if initial_status == "NEEDS_REFRESH":
            refresh_evidence["attempted"] = True

            try:
                if adapter is None:
                    adapter = load_ebay_adapter(ebay_secret_id)

                refreshed_product, evidence = refresh_product_market(
                    product=product,
                    adapter=adapter,
                )

                refresh_evidence.update(evidence)

                if evidence.get("refreshed"):
                    store.save_supplier_backed_product(refreshed_product)
                    product = refreshed_product
                    refresh_counts["REFRESHED"] += 1
                else:
                    refresh_counts["NO_COMPARABLES"] += 1

            except Exception as exc:
                refresh_counts["ERROR"] += 1
                refresh_evidence.update(
                    {
                        "refreshed": False,
                        "reason": (
                            "Live market refresh failed: "
                            f"{type(exc).__name__}"
                        ),
                    }
                )

        watch_status, reason = _watch_status(
            product=product,
            now=now,
        )

        if (
            watch_status == "NEEDS_REFRESH"
            and refresh_evidence.get("attempted")
            and not refresh_evidence.get("refreshed")
        ):
            reason = refresh_evidence.get(
                "reason",
                initial_reason,
            )

        if _time_low(context) or (event.get("workflow") and len(decisions) >= 10):
            partial = True
            break

        watch_counts[watch_status] += 1

        # --------------------------------------------------------------
        # Three-agent pipeline
        #
        # Only products that have passed deterministic market/economics
        # validation are allowed into Scout -> Commercial -> Critic.
        # --------------------------------------------------------------
        pipeline_evidence: dict = {}

        live_listing = store.table.get_item(
            Key={
                "PK": f"LIVE_LISTING#EBAY#{product.supplier_sku}",
                "SK": "META",
            }
        ).get("Item")

        candidate_id = f"CAND-EBAY-{product.supplier_sku}"

        active_approval = None
        approval_lookup_failed = False

        if not live_listing:
            try:
                active_approval = find_active_candidate_approval(
                    table_name=table_name,
                    candidate_id=candidate_id,
                    region_name=aws_region,
                )
            except Exception:
                # Fail safe: if we cannot prove there is no active
                # human approval, do not let background automation
                # alter the candidate lifecycle on this run.
                approval_lookup_failed = True

        if _time_low(context) or (event.get("workflow") and len(decisions) >= 10):
            partial = True
            break

        if live_listing:
            pipeline_evidence = {
                "skipped": True,
                "reason": "SKU already has a recorded LIVE eBay listing.",
                "listing_id": live_listing.get("listing_id"),
                "published": True,
                "human_approval_required": False,
            }
            pipeline_counts["ALREADY_LIVE"] += 1

        elif (
            (existing_candidate := store.get_candidate(candidate_id))
            is not None
            and existing_candidate.status
            is CandidateStatus.APPROVED_FOR_LISTING
            and active_approval
            and active_approval.get("status") == "PENDING_PUBLISH"
        ):
            pipeline_evidence = {
                "skipped": True,
                "reason": (
                    "Candidate already has an active final publish approval."
                ),
                "approval_id": active_approval["approval_id"],
                "approval_expires_at": active_approval.get("expires_at"),
                "approval_already_pending": True,
                "approval_stage": "PUBLISH",
                "human_approval_required": True,
                "auto_approved": False,
                "published": False,
            }

            pipeline_counts[
                "AWAITING_PUBLISH_APPROVAL"
            ] += 1

        elif (
            existing_candidate is not None
            and existing_candidate.status
            is CandidateStatus.APPROVED_FOR_LISTING
        ):
            try:
                draft = store.get_draft_by_candidate_id(
                    candidate_id
                )

                if draft is None:
                    raise ValueError(
                        "Approved candidate has no listing draft."
                    )

                listing_facts = ListingFactsStore(
                    table_name=table_name,
                    region_name=aws_region,
                ).get(
                    sku=product.supplier_sku,
                )

                if not _facts_ready(listing_facts):
                    raise ValueError(
                        "Verified eBay listing facts are not ready."
                    )

                ebay_token = load_access_token(
                    region=aws_region
                )

                prepared = prepare_offer(
                    sku=existing_candidate.sku,
                    price=existing_candidate.target_price,
                    facts=listing_facts,
                    token=ebay_token,
                    quantity=1,
                )

                publish_approval = create_publish_approval(
                    table_name=table_name,
                    candidate_id=candidate_id,
                    draft_id=draft.draft_id,
                    sku=existing_candidate.sku,
                    offer_id=str(prepared["offer_id"]),
                    approval_base_url=approval_base_url,
                    region_name=aws_region,
                )

                pipeline_evidence = {
                    "skipped": True,
                    "reason": (
                        "Candidate is already approved for listing; "
                        "prepared eBay offer refreshed and final "
                        "publish approval issued."
                    ),
                    "approval_id": publish_approval["approval_id"],
                    "approval_expires_at": (
                        publish_approval["expires_at"]
                    ),
                    "approval_request_created": True,
                    "approval_url": publish_approval["review_url"],
                    "approval_stage": "PUBLISH",
                    "draft_id": draft.draft_id,
                    "offer_id": str(prepared["offer_id"]),
                    "human_approval_required": True,
                    "auto_approved": False,
                    "published": False,
                }

                pipeline_counts[
                    "AWAITING_PUBLISH_APPROVAL"
                ] += 1

            except Exception as publish_exc:
                pipeline_evidence = {
                    "skipped": True,
                    "reason": (
                        "Candidate is already approved for listing, "
                        "but final publish approval could not be prepared."
                    ),
                    "approval_request_created": False,
                    "approval_error": (
                        "Publish approval failed: "
                        f"{type(publish_exc).__name__}: "
                        f"{publish_exc}"
                    ),
                    "human_approval_required": True,
                    "auto_approved": False,
                    "published": False,
                }

                pipeline_counts[
                    "PUBLISH_APPROVAL_ERROR"
                ] += 1

        elif active_approval:
            pipeline_evidence = {
                "skipped": True,
                "reason": (
                    "Candidate already has an active human approval; "
                    "background three-agent processing is paused."
                ),
                "approval_id": active_approval["approval_id"],
                "approval_expires_at": active_approval.get("expires_at"),
                "approval_already_pending": True,
                "human_approval_required": True,
                "auto_approved": False,
                "published": False,
            }
            pipeline_counts["AWAITING_HUMAN_APPROVAL"] += 1

        elif approval_lookup_failed:
            pipeline_evidence = {
                "skipped": True,
                "reason": (
                    "Approval status could not be verified; "
                    "background processing was skipped safely."
                ),
                "human_approval_required": True,
                "auto_approved": False,
                "published": False,
            }
            pipeline_counts["APPROVAL_CHECK_ERROR"] += 1

        elif (
            product.market_validation_status
            is MarketValidationStatus.PASS
            and ThreeAgentPipeline.market_evidence_ready(product)
        ):
            try:
                pipeline_result = pipeline.run(
                    product=product,
                    target_price=product.market_price,
                    platform_fee=product.platform_fees,
                    return_allowance=product.return_allowance,
                    persist_history=True,
                )

                if _time_low(context) or (event.get("workflow") and len(decisions) >= 10):
                    partial = True
                    break

                gate_value = pipeline_result.gate_status.value

                pipeline_evidence = {
                    "pipeline_run_id": (
                        pipeline_result.pipeline_run_id
                    ),
                    "gate_status": gate_value,
                    "queue_status": (
                        pipeline_result.queue_status.value
                    ),
                    "scout_recommendation": (
                        pipeline_result.scout_eval.recommendation
                    ),
                    "commercial_margin": (
                        pipeline_result
                        .commercial_eval
                        .expected_margin
                    ),
                    "critic_recommendation": (
                        pipeline_result
                        .critic_eval
                        .recommendation
                        .value
                    ),
                    "reasons": pipeline_result.reasons,
                    "auto_approved": False,
                    "published": False,
                    "human_approval_required": True,
                }

                pipeline_counts[gate_value] += 1

                # IMPORTANT:
                # READY_FOR_HUMAN_REVIEW is intentionally the end of
                # automatic processing.
                #
                # Existing lifecycle:
                #
                # READY_FOR_HUMAN_REVIEW
                # -> human approve_for_listing()
                # -> APPROVED_FOR_LISTING
                # -> create_ebay_draft()
                # -> separate human approval before publish
                #
                # Do not create the draft here.
                if (
                    pipeline_result.gate_status
                    is PipelineGateStatus.READY_FOR_HUMAN_REVIEW
                ):
                    pipeline_evidence["draft_created"] = False
                    pipeline_evidence[
                        "human_review_required"
                    ] = True

                    candidate_id = (
                        pipeline_result.candidate_id
                        if hasattr(pipeline_result, "candidate_id")
                        else f"CAND-EBAY-{product.supplier_sku}"
                    )

                    listing_facts = ListingFactsStore(
                        table_name=table_name,
                        region_name=aws_region,
                    ).get(
                        sku=product.supplier_sku,
                    )

                    listing_facts_function = os.getenv("LISTING_FACTS_FUNCTION_NAME")
                    if not _facts_ready(listing_facts) and listing_facts_function:
                        try:
                            pipeline_evidence["listing_facts_build_status"] = (
                                _request_listing_facts(
                                    store.table, product, listing_facts_function, aws_region
                                ) if not _time_low(context) else "DEFERRED"
                            )
                        except Exception as facts_exc:
                            pipeline_evidence["listing_facts_build_status"] = "ERROR"
                            pipeline_evidence["listing_facts_build_error"] = str(facts_exc)

                    if not _facts_ready(listing_facts):
                        pipeline_evidence[
                            "listing_facts_ready"
                        ] = False
                        pipeline_evidence[
                            "listing_facts_required"
                        ] = True
                        pipeline_evidence[
                            "approval_request_created"
                        ] = False
                        pipeline_evidence[
                            "approval_error"
                        ] = (
                            "Verified eBay listing facts are not ready."
                        )
                        pipeline_evidence["listing_facts_status"] = "PENDING"

                    elif approval_base_url:
                        pipeline_evidence[
                            "listing_facts_ready"
                        ] = True

                        try:
                            approval = create_candidate_approval(
                                table_name=table_name,
                                candidate_id=candidate_id,
                                approval_base_url=approval_base_url,
                                region_name=aws_region,
                            )

                            pipeline_evidence[
                                "approval_id"
                            ] = approval["approval_id"]

                            pipeline_evidence[
                                "approval_expires_at"
                            ] = approval["expires_at"]

                            if approval.get("existing"):
                                pipeline_evidence[
                                    "approval_request_created"
                                ] = False
                                pipeline_evidence[
                                    "approval_already_pending"
                                ] = True
                            else:
                                pipeline_evidence[
                                    "approval_request_created"
                                ] = True
                                pipeline_evidence[
                                    "approval_url"
                                ] = approval["review_url"]

                        except Exception as approval_exc:
                            pipeline_counts["APPROVAL_ERROR"] += 1
                            pipeline_evidence[
                                "approval_request_created"
                            ] = False

                            pipeline_evidence[
                                "approval_error"
                            ] = (
                                "Approval request failed: "
                                f"{type(approval_exc).__name__}"
                            )
                    else:
                        pipeline_evidence[
                            "approval_request_created"
                        ] = False

                        pipeline_evidence[
                            "approval_error"
                        ] = "APPROVAL_BASE_URL is not configured."

            except Exception as pipeline_exc:
                pipeline_counts["ERROR"] += 1

                pipeline_evidence = {
                    "error": (
                        "Pipeline failed: "
                        f"{type(pipeline_exc).__name__}"
                    ),
                    "auto_approved": False,
                    "published": False,
                    "human_approval_required": True,
                }

        decisions.append(
            {
                "supplier_name": product.supplier_name,
                "supplier_sku": product.supplier_sku,
                "product_name": product.product_name,
                "market_validation_status": (
                    product.market_validation_status.value
                ),
                "watch_status": watch_status,
                "reason": reason,
                "profitable": product.profitable,
                "expected_profit": product.expected_profit,
                "expected_margin": product.expected_margin,
                "market_price": product.market_price,
                "refresh": refresh_evidence,
                "pipeline": pipeline_evidence,
                "auto_approved": product.auto_approved,
                "published": product.published,
            }
        )

        next_cursor = [product.supplier_name, product.supplier_sku]

    human_approval_required = any(
        decision.get("pipeline", {}).get("human_approval_required") is True
        for decision in decisions
    )

    # A reserve check can stop midway through a product; only completed
    # decisions count as processed business outcomes.
    watch_counts = Counter(d["watch_status"] for d in decisions)
    supplier_counts = Counter(d["supplier_name"] for d in decisions)
    summary = {
        "watch_run_id": watch_run_id,
        "started_at": now.isoformat(),
        "product_count": len(products),
        "processed_product_count": len(decisions),
        "cursor": next_cursor,
        "partial": partial,
        "stop_reason": "LOW_REMAINING_EXECUTION_TIME" if partial else None,
        "supplier_counts": dict(supplier_counts),
        "watch_counts": dict(watch_counts),
        "refresh_counts": dict(refresh_counts),
        "pipeline_counts": dict(pipeline_counts),
        "decisions": decisions,
        "actions_taken": {
            "published": False,
            "repriced": False,
            "ordered": False,
        },
        "human_approval_required": human_approval_required,
    }

    if event.get("workflow"):
        reference = commit_result(store.table, event["run_id"], "watch", summary)
        errors = refresh_counts.get("ERROR", 0) + sum(v for k, v in pipeline_counts.items() if "ERROR" in k)
        stalled = partial and not decisions
        return {"ok": not bool(errors) and not stalled, "partial": partial,
                "cursor": next_cursor, "reference": reference}

    store.table.put_item(
        Item=_to_dynamo(
            {
                "PK": f"WATCH_RUN#{run_id}",
                "SK": "SUMMARY",
                "entity_type": "COMMERCE_WATCH_RUN",
                **summary,
            }
        )
    )

    return {
        "ok": True,
        "table": table_name,
        **summary,
    }
