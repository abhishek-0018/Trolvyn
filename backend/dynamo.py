"""Durable storage for a single TROLVYN demo run."""

import json
import os
from datetime import datetime, timezone
from itertools import islice
from time import sleep
from uuid import uuid4

from scripts.validate_csv import ValidationError

TRACE_PARTITION = "demo"
TABLES = ("Flights", "Tasks", "Telemetry", "Alerts", "Positions", "Trace")


def record_key(key):
    values = [part.astimezone(timezone.utc).isoformat() if isinstance(part, datetime)
              else part for part in key]
    return json.dumps(values, separators=(",", ":"))


def trace_key(sequence):
    return {"run": {"S": TRACE_PARTITION}, "seq": {"N": str(sequence)}}


def pages(operation, **arguments):
    while True:
        response = operation(**arguments)
        yield from response["Items"]
        if not response.get("LastEvaluatedKey"):
            return
        arguments["ExclusiveStartKey"] = response["LastEvaluatedKey"]


class WriteConflict(RuntimeError):
    pass


def delete_batches(client, table, keys):
    while batch := list(islice(keys, 25)):
        pending = {table: [{"DeleteRequest": {"Key": key}} for key in batch]}
        for attempt in range(5):
            pending = client.batch_write_item(RequestItems=pending).get("UnprocessedItems", {})
            if not pending:
                break
            sleep(.1 * 2 ** attempt)
        else:
            raise WriteConflict("Reset is incomplete. Retry reset before replaying.")


class DynamoStore:
    def __init__(self, client, tables):
        self.client = client
        self.tables = tables

    @classmethod
    def from_environment(cls):
        import boto3
        return cls(boto3.client("dynamodb"), {
            table: os.environ[f"TROLVYN_{table.upper()}_TABLE"] for table in TABLES
            if f"TROLVYN_{table.upper()}_TABLE" in os.environ
        })

    def state(self):
        item = self.client.get_item(TableName=self.tables["Trace"], Key=trace_key(0),
                                    ConsistentRead=True).get("Item", {})
        return (int(item.get("head", {"N": "0"})["N"]),
                item.get("generation", {"S": ""})["S"], "resetting" in item)

    def head(self):
        return self.state()[0]

    def reset(self, *, clear_audit=None):
        """Remove demo records while the trace head prevents concurrent commits."""
        if not set(TABLES) <= self.tables.keys():
            raise WriteConflict("All demo tables must be configured before reset")
        table = self.tables["Trace"]
        if not self.state()[2]:
            self.client.update_item(TableName=table, Key=trace_key(0),
                                    UpdateExpression="SET resetting = :lock, generation = :generation",
                                    ExpressionAttributeValues={":lock": {"BOOL": True},
                                                               ":generation": {"S": str(uuid4())}})
        for name in TABLES:
            target = self.tables[name]
            if name == "Trace":
                keys = (trace_key(entry["seq"]) for entry in self.traces_after(0))
            else:
                keys = pages(self.client.scan, TableName=target, ConsistentRead=True,
                             ProjectionExpression="id")
            delete_batches(self.client, target, keys)
        if clear_audit:
            clear_audit()
        self.client.update_item(TableName=table, Key=trace_key(0),
                                UpdateExpression="SET #head = :zero REMOVE resetting",
                                ExpressionAttributeNames={"#head": "head"},
                                ExpressionAttributeValues={":zero": {"N": "0"}})

    def traces_after(self, cursor):
        items = pages(self.client.query, TableName=self.tables["Trace"], ConsistentRead=True,
                      KeyConditionExpression="#run = :run AND seq > :cursor",
                      ExpressionAttributeNames={"#run": "run"},
                      ExpressionAttributeValues={":run": {"S": TRACE_PARTITION},
                                                 ":cursor": {"N": str(cursor)}})
        return [json.loads(item["body"]["S"]) for item in items]

    def trace_at(self, sequence):
        item = self.client.get_item(TableName=self.tables["Trace"], Key=trace_key(sequence),
                                    ConsistentRead=True).get("Item")
        return json.loads(item["body"]["S"]) if item and "body" in item else None

    def apply(self, operation):
        for _ in range(4):
            head, generation, resetting = self.state()
            if resetting:
                raise WriteConflict("Demo reset in progress")
            transaction = Transaction(self, head, generation)
            try:
                result = operation(transaction)
            except ValidationError:
                if self.state() == (head, generation, False):
                    raise
                continue
            try:
                transaction.commit()
            except WriteConflict:
                continue
            return result
        raise WriteConflict("Concurrent demo updates did not settle")


class Transaction:
    def __init__(self, store, head, generation=""):
        self.store = store
        self.head = head
        self.generation = generation
        self.entries = []
        self.pending = {}

    def put(self, table, key, record):
        self.pending[table, record_key(key)] = record.copy()

    def get(self, table, key):
        key = record_key(key)
        if (table, key) in self.pending:
            return self.pending[table, key].copy()
        item = self.store.client.get_item(TableName=self.store.tables[table],
                                          Key={"id": {"S": key}}, ConsistentRead=True).get("Item")
        return json.loads(item["body"]["S"]) if item else None

    def records(self, table):
        items = pages(self.store.client.scan, TableName=self.store.tables[table], ConsistentRead=True)
        ordered = sorted(items, key=lambda item: int(item["order"]["N"]))
        records = {item["id"]["S"]: json.loads(item["body"]["S"]) for item in ordered}
        records.update({key: row for (name, key), row in self.pending.items() if name == table})
        return list(records.values())

    def append_trace(self, record):
        entry = {**record, "seq": self.head + len(self.entries) + 1}
        self.entries.append(entry)
        return entry

    def commit(self):
        if not self.entries:
            if self.pending:
                raise RuntimeError("Database writes require a trace")
            if self.store.state() != (self.head, self.generation, False):
                raise WriteConflict("Demo advanced during read")
            return
        trace_table = self.store.tables["Trace"]
        latest = self.entries[-1]["seq"]
        item = {**trace_key(0), "head": {"N": str(latest)}}
        values = {":previous": {"N": str(self.head)}}
        generation_check = "attribute_not_exists(generation)"
        if self.generation:
            item["generation"] = values[":generation"] = {"S": self.generation}
            generation_check = "generation = :generation"
        head_check = "(attribute_not_exists(#head) OR #head = :previous)" if not self.head else "#head = :previous"
        operations = [{"Put": {
            "TableName": trace_table,
            "Item": item,
            "ConditionExpression": f"{head_check} AND {generation_check} AND attribute_not_exists(resetting)",
            "ExpressionAttributeNames": {"#head": "head"},
            "ExpressionAttributeValues": values,
        }}]
        for index, ((table, key), row) in enumerate(self.pending.items()):
            operations.append({"Put": {"TableName": self.store.tables[table], "Item": {
                "id": {"S": key}, "order": {"N": str(self.head + index + 1)},
                "body": {"S": json.dumps(row)},
            }}})
        operations.extend({"Put": {"TableName": trace_table, "Item": {
            **trace_key(entry["seq"]), "body": {"S": json.dumps(entry)},
        }}} for entry in self.entries)
        try:
            self.store.client.transact_write_items(TransactItems=operations)
        except self.store.client.exceptions.TransactionCanceledException as error:
            reasons = {reason.get("Code") for reason in error.response.get("CancellationReasons", [])}
            if reasons & {"ConditionalCheckFailed", "TransactionConflict"}:
                raise WriteConflict("Another process committed a demo update") from error
            raise
