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


def read_state(connection, tool_name):
    return connection.execute(
        """
        SELECT circuit.tool_id, circuit.opened_until, circuit.generation, tools.concurrency_limit,
               clock_timestamp() >= circuit.opened_until AS cooldown_elapsed
        FROM tool_circuits AS circuit JOIN tools ON tools.name = circuit.tool_name
        WHERE circuit.tool_name = %s
        """,
        (tool_name,),
    ).fetchone()


def reserve(connection, tool_name):
    state = read_state(connection, tool_name)
    if state is None:
        connection.execute(
            """
            INSERT INTO tool_circuits (tool_name)
            SELECT name FROM tools WHERE name = %s
            ON CONFLICT (tool_name) DO NOTHING
            """,
            (tool_name,),
        )
        state = read_state(connection, tool_name)
    if state is None:
        return "tool_not_found"

    tool_id = state["tool_id"]
    probe = state["opened_until"] is not None
    if probe:
        # Slot zero reserves the half-open probe independently of the execution cap.
        if not state["cooldown_elapsed"] or not try_lock(connection, tool_id, 0):
            return "circuit_open"

    limit = state["concurrency_limit"] or settings.tool_concurrency_limit
    for slot in range(1, limit + 1):
        if try_lock(connection, tool_id, slot):
            # A breaker transition can commit while the advisory slots are acquired.
            current = read_state(connection, tool_name)
            if current is None or current["tool_id"] != tool_id:
                rejection = "tool_not_found"
            elif current["opened_until"] is None:
                if probe:
                    unlock(connection, tool_id, 0)
                return AttemptPermit(tool_id, slot, current["generation"], False)
            elif probe and current["cooldown_elapsed"]:
                return AttemptPermit(tool_id, slot, current["generation"], True)
            else:
                rejection = "circuit_open"
            unlock(connection, tool_id, slot)
            if probe:
                unlock(connection, tool_id, 0)
            return rejection
    if probe:
        unlock(connection, tool_id, 0)
    return "tool_busy"


def finish(connection, permit, healthy):
    released = False
    try:
        with connection.transaction():
            if healthy is not None:
                update_breaker(connection, permit, healthy)
            if not permit.probe:
                unlock(connection, permit.tool_id, permit.slot)
                released = True
    finally:
        if not released:
            # A failed statement rolls back before cleanup. A probe owns slot zero
            # until its transition is visible to the next reservation.
            with connection.transaction():
                unlock(connection, permit.tool_id, permit.slot)
                if permit.probe:
                    unlock(connection, permit.tool_id, 0)


def update_breaker(connection, permit, healthy):
    # The generation predicate excludes stale completions after a transition.
    if healthy:
        connection.execute(
            """
            UPDATE tool_circuits
            SET failures = 0, opened_until = NULL, generation = generation + %s
            WHERE tool_id = %s AND generation = %s AND (failures <> 0 OR %s)
            """,
            (int(permit.probe), permit.tool_id, permit.generation, permit.probe),
        )
        return
    connection.execute(
        """
        UPDATE tool_circuits
        SET failures = failures + 1,
            generation = generation + (%(probe)s OR failures + 1 >= %(threshold)s)::integer,
            opened_until = CASE WHEN %(probe)s OR failures + 1 >= %(threshold)s
                                THEN clock_timestamp() + %(cooldown)s * interval '1 second' END
        WHERE tool_id = %(tool_id)s AND generation = %(generation)s
        """,
        {"probe": permit.probe, "threshold": settings.tool_breaker_failure_threshold,
         "cooldown": settings.tool_breaker_cooldown_seconds, "tool_id": permit.tool_id, "generation": permit.generation},
    )
