import json
from datetime import UTC, datetime
from hashlib import sha256

from psycopg.types.json import Jsonb

from database import connect_db


GENESIS_HASH = "0" * 64


def initialize(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS audit_head (
            singleton boolean PRIMARY KEY CHECK (singleton),
            sequence bigint NOT NULL,
            event_hash text NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS audit_events (
            sequence bigint PRIMARY KEY,
            previous_hash text NOT NULL,
            event_hash text NOT NULL,
            event jsonb NOT NULL
        )
    """)
    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS audit_one_terminal_per_operation
        ON audit_events ((event->>'operation_id')) WHERE event->>'type' = 'operation_terminal'
    """)
    connection.execute(
        "INSERT INTO audit_head VALUES (true, 0, %s) ON CONFLICT (singleton) DO NOTHING", (GENESIS_HASH,)
    )


def event_digest(sequence, previous_hash, event):
    canonical = json.dumps([sequence, previous_hash, event], sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def append_event(connection, event):
    head = connection.execute(
        "SELECT sequence, event_hash FROM audit_head WHERE singleton FOR UPDATE"
    ).fetchone()
    sequence = head["sequence"] + 1
    previous_hash = head["event_hash"]
    event = {**event, "occurred_at": datetime.now(UTC).isoformat()}
    digest = event_digest(sequence, previous_hash, event)
    connection.execute(
        "INSERT INTO audit_events (sequence, previous_hash, event_hash, event) VALUES (%s, %s, %s, %s)",
        (sequence, previous_hash, digest, Jsonb(event)),
    )
    connection.execute(
        "UPDATE audit_head SET sequence = %s, event_hash = %s WHERE singleton", (sequence, digest)
    )


def verify_chain():
    sequence = 1
    previous_hash = GENESIS_HASH
    with connect_db() as connection:
        for row in connection.execute("SELECT sequence, previous_hash, event_hash, event FROM audit_events ORDER BY sequence"):
            if row["sequence"] != sequence:
                return {"status": "broken", "sequence": sequence, "reason": "missing_record"}
            if row["previous_hash"] != previous_hash or row["event_hash"] != event_digest(
                sequence, previous_hash, row["event"]
            ):
                return {"status": "broken", "sequence": sequence, "reason": "hash_mismatch"}
            previous_hash = row["event_hash"]
            sequence += 1
    return {"status": "ok"}


def sanitized_input(value):
    # Field names and scalar values are caller-controlled, so keep only top-level shape.
    if isinstance(value, dict):
        return {"type": "object", "field_count": len(value)}
    if isinstance(value, list):
        return {"type": "array", "item_count": len(value)}
    return {"type": "scalar"}


def append_request_event(event):
    with connect_db() as connection:
        append_event(connection, event)
