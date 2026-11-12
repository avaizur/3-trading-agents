# eBay compliance quarantine

Item 327434222477 was ended for missing compliance documents. Its SKU/offer
mapping is unavailable in repository data; AWS credentials were unavailable
when this safeguard was implemented. Do not infer the mapping from product names.
No live record has been created by this change.

`src.commerce.compliance` stores independent `EBAY_COMPLIANCE_BLOCK` records
with PK `COMPLIANCE#EBAY#<item ID>`, SK `META`, and status `COMPLIANCE_BLOCKED`.
Normal product refreshes, approvals and live listing writes cannot erase these
records. Guards use strongly consistent, paginated reads without caching.
Missing required record, unresolved mapping, invalid status or read failure
blocks every eBay publish/quantity action. Verified mappings block matching
SKU, offer or item, including replacement offers for the same SKU. No automatic
release is supported. Human approval cannot override the quarantine.

Deployment procedure (not performed):

1. Stop scheduled replenishment and approval traffic and drain existing workers;
   old deployed code does not enforce the safeguard.
2. Read all production `EBAY_LIVE_LISTING` and approval/history records with
   pagination. Find item 327434222477 and verify its SKU and offer together.
   If unavailable or conflicting, leave the mapping unresolved and keep all
   publication/replenishment disabled.
3. In an explicitly authorized deployment, pass verified exported records to
   `block_record(records)` and use `persist_block(table, record)` to conditionally
   create the quarantine. Empty records create an unresolved global quarantine.
   Review existing records manually if conditional creation fails; never delete
   a block to get traffic running. Preserve all historical affected SKU/offer
   aliases as additional block records if mappings changed.
4. Rebuild and deploy every consumer of the commerce package: approval,
   replenishment, Commerce Watch and local CLI/domain callers. Ensure
   COMMERCE_TABLE_NAME and DynamoDB Scan permissions on the commerce table.
5. Read back the quarantine, verify deployed artifacts and run mocked guard
   checks. Resume unrelated activity only after the mapping is verified.
   Do not test by publishing or changing live quantity.

Focused offline checks:
`.venv/bin/python -m pytest -q tests/commerce/test_compliance.py tests/commerce/test_ebay_inventory_quantity.py tests/commerce/test_replenishment_lambda.py tests/commerce/test_daily_watch_workflow.py`
