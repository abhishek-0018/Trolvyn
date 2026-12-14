"""Persistence for admin-only dispatch recommendations."""

import json
from backend.dynamo import delete_batches, pages, trace_key


class DynamoDispatchAudit:
    def __init__(self, client, table):
        self.client = client
        self.table = table

    def put(self, report, *, trace_table, generation):
        audit_id = f"{report['planned_at']}#{report['trace_id']}"
        values = {":generation": {"S": generation}} if generation else {}
        current = "generation = :generation" if generation else "attribute_not_exists(generation)"
        check = {"TableName": trace_table, "Key": trace_key(0),
                 "ConditionExpression": f"attribute_not_exists(resetting) AND {current}"}
        if values:
            check["ExpressionAttributeValues"] = values
        try:
            self.client.transact_write_items(TransactItems=[
                {"ConditionCheck": check},
                {"Put": {"TableName": self.table,
                         "Item": {"stream": {"S": "dispatch"}, "audit_id": {"S": audit_id},
                                  "body": {"S": json.dumps(report)}},
                         "ConditionExpression": "attribute_not_exists(audit_id)"}},
            ])
        except self.client.exceptions.TransactionCanceledException as error:
            if not any(reason.get("Code") == "ConditionalCheckFailed"
                       for reason in error.response.get("CancellationReasons", [])):
                raise

    def clear(self):
        keys = pages(self.client.query, TableName=self.table, ConsistentRead=True,
                     KeyConditionExpression="#stream = :stream", ProjectionExpression="#stream, audit_id",
                     ExpressionAttributeNames={"#stream": "stream"},
                     ExpressionAttributeValues={":stream": {"S": "dispatch"}})
        delete_batches(self.client, self.table, keys)

    def page(self, before=None):
        condition = "#stream = :stream"
        values = {":stream": {"S": "dispatch"}}
        if before:
            condition += " AND audit_id < :before"
            values[":before"] = {"S": before}
        result = self.client.query(
            TableName=self.table, KeyConditionExpression=condition,
            ExpressionAttributeNames={"#stream": "stream"}, ExpressionAttributeValues=values,
            Limit=50, ScanIndexForward=False, ConsistentRead=True,
        )
        key = result.get("LastEvaluatedKey")
        return {"records": [json.loads(item["body"]["S"]) for item in result["Items"]],
                "next_before": key["audit_id"]["S"] if key else None}
