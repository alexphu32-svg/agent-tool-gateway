from dataclasses import dataclass

from settings import settings


@dataclass(frozen=True)
class AttemptPermit:
    tool_id: int
    slot: int
    generation: int
    probe: bool


def initialize(connection):
    connection.execute("""
        ALTER TABLE tools ADD COLUMN IF NOT EXISTS concurrency_limit integer CHECK (concurrency_limit > 0)
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tool_circuits (
            tool_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tool_name text UNIQUE NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
            failures integer NOT NULL DEFAULT 0,
            opened_until timestamptz,
            generation bigint NOT NULL DEFAULT 0
        )
    """)


def try_lock(connection, tool_id, slot):
    return connection.execute(
        "SELECT pg_try_advisory_lock(%s::integer, %s::integer) AS acquired", (tool_id, slot)
    ).fetchone()["acquired"]


def unlock(connection, tool_id, slot):
    connection.execute("SELECT pg_advisory_unlock(%s::integer, %s::integer)", (tool_id, slot))


def reserve(connection, tool_name):
    connection.execute(
        """
        INSERT INTO tool_circuits (tool_name)
        SELECT name FROM tools WHERE name = %s
          AND NOT EXISTS (SELECT 1 FROM tool_circuits WHERE tool_name = %s)
        ON CONFLICT (tool_name) DO NOTHING
        """,
        (tool_name, tool_name),
    )
    state = connection.execute(
        """
        SELECT circuit.tool_id, circuit.opened_until, circuit.generation, tools.concurrency_limit
        FROM tool_circuits AS circuit JOIN tools ON tools.name = circuit.tool_name
        WHERE circuit.tool_name = %s FOR UPDATE OF circuit
        """,
        (tool_name,),
    ).fetchone()
    if state is None:
        return "tool_not_found"

    tool_id = state["tool_id"]
    probe = state["opened_until"] is not None
    if probe:
        now = connection.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        # Slot zero reserves the half-open probe independently of the execution cap.
        if now < state["opened_until"] or not try_lock(connection, tool_id, 0):
            return "circuit_open"

    limit = state["concurrency_limit"] or settings.tool_concurrency_limit
    for slot in range(1, limit + 1):
        if try_lock(connection, tool_id, slot):
            return AttemptPermit(tool_id, slot, state["generation"], probe)
    if probe:
        unlock(connection, tool_id, 0)
    return "tool_busy"


def finish(connection, permit, healthy):
    with connection.transaction():
        if healthy is not None:
            state = connection.execute(
                "SELECT failures, generation FROM tool_circuits WHERE tool_id = %s FOR UPDATE", (permit.tool_id,)
            ).fetchone()
            # Completions from attempts already in flight when the circuit opened are stale.
            if state is not None and state["generation"] == permit.generation:
                update_breaker(connection, permit, state["failures"], healthy)
        unlock(connection, permit.tool_id, permit.slot)
        if permit.probe:
            unlock(connection, permit.tool_id, 0)


def update_breaker(connection, permit, failures, healthy):
    failures = 0 if healthy else failures + 1
    opening = not healthy and (permit.probe or failures >= settings.tool_breaker_failure_threshold)
    connection.execute(
        """
        UPDATE tool_circuits SET failures = %s, generation = generation + %s,
            opened_until = CASE WHEN %s THEN clock_timestamp() + %s * interval '1 second' END
        WHERE tool_id = %s
        """,
        (failures, int(opening or permit.probe), opening, settings.tool_breaker_cooldown_seconds, permit.tool_id),
    )
