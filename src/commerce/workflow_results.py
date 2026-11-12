"""Bounded workflow responses; detailed results live in DynamoDB chunks."""
import json
import uuid


def save_result(table, run_id, stage, result):
    raw = json.dumps(result, default=str, ensure_ascii=True)
    batch = uuid.uuid4().hex
    chunks = [raw[i:i + 24000] for i in range(0, len(raw), 24000)]
    for index, chunk in enumerate(chunks):
        table.put_item(Item={
            "PK": f"DAILY_RUN#{run_id}", "SK": f"{stage}#{batch}#{index:06d}",
            "entity_type": "DAILY_RUN_RESULT", "data": chunk,
        })
    return {"run_id": run_id, "stage": stage, "batch": batch, "chunks": len(chunks)}


def load_result(table, reference):
    parts = []
    for index in range(reference["chunks"]):
        response = table.get_item(Key={
            "PK": f"DAILY_RUN#{reference['run_id']}",
            "SK": f"{reference['stage']}#{reference['batch']}#{index:06d}",
        }, ConsistentRead=True)
        parts.append(response["Item"]["data"])
    return json.loads("".join(parts))


def load_stage(table, run_id, stage):
    """Load committed batch references, including all Watch continuations."""
    from boto3.dynamodb.conditions import Key
    kwargs = {"KeyConditionExpression": Key("PK").eq(f"DAILY_RUN#{run_id}") &
              Key("SK").begins_with(f"COMMIT#{stage}#"), "ConsistentRead": True}
    results = []
    while True:
        response = table.query(**kwargs)
        results.extend(load_result(table, item["reference"]) for item in response.get("Items", []))
        if not response.get("LastEvaluatedKey"):
            return results
        kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def commit_result(table, run_id, stage, result):
    reference = save_result(table, run_id, stage, result)
    table.put_item(Item={"PK": f"DAILY_RUN#{run_id}",
                         "SK": f"COMMIT#{stage}#{reference['batch']}",
                         "entity_type": "DAILY_RUN_COMMIT", "reference": reference})
    return reference
