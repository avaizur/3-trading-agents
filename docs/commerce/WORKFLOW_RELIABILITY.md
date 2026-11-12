# Daily workflow reliability

Production Step Functions tasks pass `workflow=true` and a stable execution
name as `run_id`. Discovery, Watch and replenishment return small references;
full results are JSON chunks (24,000 ASCII characters) in the commerce table.
Committed references use `DAILY_RUN#<execution name>` / `COMMIT#<stage>#<batch>`.
Only committed results are read by the formatter; incomplete chunk writes are
never reported as completed stages. Retention/cleanup is a separate operational
follow-up: these artifacts currently have no expiry.

Watch processes at most ten products per invocation, in stable supplier/SKU
order, and reserves runtime for persistence. The continuation carries the last
completed product cursor; a product interrupted by a reserve check is retried
in the next batch. Every batch is persisted and included in daily totals and
approval links. A no-progress batch fails instead of looping forever. An abrupt
Lambda kill or infrastructure exception fails visibly and is not automatically
replayed because business side effects may be ambiguous. Completed batches
remain available for investigation. This is cooperative continuation before
runtime exhaustion, not transparent recovery from an arbitrary process kill.

Discovery fetch/robot-verification errors are counted and reported. Replenishment
scans every DynamoDB page and preserves compliance checks before any action.
Summary reads use consistent reads; missing/skipped stages, stage errors and
unfinished batches prevent a successful workflow outcome. Safety blocks are
reported as warnings rather than infrastructure failures. Notifications precede
the terminal Succeed/Fail choice; formatter failure sends an independent fallback
and ends in Fail. SNS acceptance does not prove inbox delivery.

Email content is bounded below 48 KB and truncates only at whole-line boundaries,
with a pointer to the full run artifacts. Detailed artifacts retain all approval
links and warnings; very large emails may omit some of them.

Deployment (not performed): rebuild supplier discovery, Commerce Watch,
replenishment and daily summary together with the commerce package; review and
apply the Terraform state-machine definition in the same maintenance window.
Deploy bounded-response Lambda code before enabling the new workflow definition.
Keep the compliance quarantine and its required DynamoDB record intact. Existing
IAM permits GetItem/PutItem/Query/Scan; no new AWS resources are required.

Live verification remains outstanding: deployed code/configuration, compliance
item mapping and quarantine seeding, SNS subscription confirmation/inbox delivery,
and representative runtime/volume. No live execution was started during repair.
