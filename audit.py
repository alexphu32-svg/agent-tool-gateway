import json
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic

from psycopg.types.json import Jsonb

from database import connect_db
from request_logs import record_timing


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
    connection.execute("""
        CREATE TABLE IF NOT EXISTS audit_checkpoint (
            singleton boolean PRIMARY KEY CHECK (singleton),
            sequence bigint NOT NULL,
            event_hash text NOT NULL,
            revision bigint NOT NULL DEFAULT 0
        )
    """)
    connection.execute(
        "INSERT INTO audit_checkpoint (singleton, sequence, event_hash) VALUES (true, 0, %s) "
        "ON CONFLICT (singleton) DO NOTHING", (GENESIS_HASH,)
    )
    connection.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_trigger
                WHERE tgrelid = 'audit_events'::regclass AND tgname = 'audit_events_invalidate_checkpoint'
            ) THEN
                CREATE OR REPLACE FUNCTION invalidate_audit_checkpoint() RETURNS trigger LANGUAGE plpgsql AS $body$
                BEGIN
                    UPDATE audit_checkpoint
                    SET sequence = 0, event_hash = repeat('0', 64), revision = revision + 1 WHERE singleton;
                    RETURN NULL;
                END;
                $body$;
                CREATE TRIGGER audit_events_invalidate_checkpoint
                AFTER UPDATE OR DELETE OR TRUNCATE ON audit_events
                FOR EACH STATEMENT EXECUTE FUNCTION invalidate_audit_checkpoint();
            END IF;
        END $$
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS audit_agent_page ON audit_events ((event->>'agent_id'), sequence)")
    connection.execute("CREATE INDEX IF NOT EXISTS audit_tool_page ON audit_events ((event->>'tool_name'), sequence)")
    connection.execute("""
        CREATE INDEX IF NOT EXISTS audit_time_page ON audit_events ((event->>'occurred_at') COLLATE "C", sequence)
    """)


def event_digest(sequence, previous_hash, event):
    canonical = json.dumps([sequence, previous_hash, event], sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def append_event(connection, event):
    started = monotonic()
    try:
        head = connection.execute(
            "SELECT sequence, event_hash FROM audit_head WHERE singleton FOR UPDATE"
        ).fetchone()
    finally:
        record_timing("audit_head_acquire_ms", started)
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
    with connect_db() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        checkpoint, head = chain_positions(connection)
        sequence = checkpoint["sequence"] + 1
        previous_hash = checkpoint["event_hash"]
        invalid = connection.execute("SELECT sequence FROM audit_events WHERE sequence <= 0 ORDER BY sequence LIMIT 1").fetchone()
        if invalid is not None:
            return broken_record(invalid["sequence"], "hash_mismatch")
        if head["sequence"] < checkpoint["sequence"]:
            return broken_record(head["sequence"], "hash_mismatch")
        with connection.cursor(name="verify_audit_suffix") as rows:
            rows.itersize = 2000
            rows.execute("""
                SELECT sequence, previous_hash, event_hash, event FROM audit_events
                WHERE sequence > %s ORDER BY sequence
            """, (checkpoint["sequence"],))
            for row in rows:
                if row["sequence"] != sequence:
                    return broken_record(sequence, "missing_record")
                if sequence > head["sequence"] or row["previous_hash"] != previous_hash or row["event_hash"] != event_digest(
                    sequence, previous_hash, row["event"]
                ):
                    return broken_record(sequence, "hash_mismatch")
                previous_hash = row["event_hash"]
                sequence += 1
        if sequence <= head["sequence"]:
            return broken_record(sequence, "missing_record")
        if previous_hash != head["event_hash"]:
            return broken_record(head["sequence"], "hash_mismatch")

    if head["sequence"] > checkpoint["sequence"]:
        # Publish only if the rows checked by this snapshot are still eligible for reuse.
        with connect_db() as connection:
            connection.execute("""
                UPDATE audit_checkpoint SET sequence = %s, event_hash = %s
                WHERE singleton AND revision = %s AND sequence < %s
            """, (head["sequence"], head["event_hash"], checkpoint["revision"], head["sequence"]))
    return {"status": "ok"}


def chain_positions(connection):
    checkpoint = connection.execute("SELECT sequence, event_hash, revision FROM audit_checkpoint WHERE singleton").fetchone()
    head = connection.execute("SELECT sequence, event_hash FROM audit_head WHERE singleton").fetchone()
    return checkpoint, head


def broken_record(sequence, reason):
    return {"status": "broken", "sequence": sequence, "reason": reason}


class PageChanged(Exception):
    pass


PAGE_FILTERS = {
    "agent_id": "event->>'agent_id' = %s",
    "tool_name": "event->>'tool_name' = %s",
    "from_time": 'event->>\'occurred_at\' COLLATE "C" >= %s',
    "to_time": 'event->>\'occurred_at\' COLLATE "C" < %s',
}


def read_page(limit, filters, cursor=None):
    after = 0
    if cursor is not None:
        position = decode_cursor(cursor)
        if any(position["filters"].get(key) != value for key, value in filters.items()):
            raise ValueError("Continue with the same audit filters or start a new page.")
        filters = position["filters"]
        after = position["after"]

    with connect_db() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        checkpoint, head = chain_positions(connection)
        high = head["sequence"]
        if cursor is not None:
            high = position["high"]
            if position["revision"] != checkpoint["revision"] or high > head["sequence"]:
                raise PageChanged
        clauses = ["sequence > %s", "sequence <= %s"]
        params = [after, high]
        for key, value in filters.items():
            clauses.append(PAGE_FILTERS[key])
            params.append(value)
        params.append(limit + 1)
        rows = connection.execute(
            "SELECT sequence, previous_hash, event_hash, event FROM audit_events WHERE "
            + " AND ".join(clauses) + " ORDER BY sequence LIMIT %s", params,
        ).fetchall()

    next_cursor = None
    if len(rows) > limit:
        rows.pop()
        position = {"after": rows[-1]["sequence"], "high": high, "revision": checkpoint["revision"], "filters": filters}
        next_cursor = urlsafe_b64encode(json.dumps(position, separators=(",", ":")).encode()).decode()
    return {"events": rows, "snapshot_sequence": high, "next_cursor": next_cursor}


def decode_cursor(cursor):
    try:
        position = json.loads(b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(position, dict) or set(position) != {"after", "high", "revision", "filters"}:
            raise ValueError
        for key in ("after", "high", "revision"):
            if type(position[key]) is not int or not 0 <= position[key] < 2**63:
                raise ValueError
        filters = position["filters"]
        if position["after"] > position["high"] or not isinstance(filters, dict) or filters.keys() - PAGE_FILTERS.keys():
            raise ValueError
        if any(not isinstance(value, str) or "\x00" in value for value in filters.values()):
            raise ValueError
    except (ValueError, Base64Error, RecursionError) as error:
        raise ValueError("The audit cursor is invalid.") from error
    return position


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
