import audit
from settings import settings


APPROVER_ID = "approver-demo"
RISK_LEVELS = ("read", "write", "destructive")


def initialize(connection):
    connection.execute("""
        ALTER TABLE tools ADD COLUMN IF NOT EXISTS risk_level text
            CHECK (risk_level IN ('read', 'write', 'destructive'))
    """)
    connection.execute("CREATE TABLE IF NOT EXISTS approval_approvers (agent_id text PRIMARY KEY)")
    connection.execute(
        "INSERT INTO approval_approvers VALUES (%s) ON CONFLICT (agent_id) DO NOTHING", (APPROVER_ID,)
    )
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tool_approvals (
            operation_id text PRIMARY KEY REFERENCES tool_calls (operation_id) ON DELETE CASCADE,
            state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'approved', 'rejected', 'expired')),
            expires_at timestamptz NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS tool_approvals_due ON tool_approvals (expires_at) WHERE state = 'pending'
    """)


def request_approval(connection, operation_id, agent_id, tool_name):
    expires_at = connection.execute(
        """
        INSERT INTO tool_approvals (operation_id, expires_at)
        VALUES (%s, clock_timestamp() + %s * interval '1 second') RETURNING expires_at
        """,
        (operation_id, settings.approval_ttl_seconds),
    ).fetchone()["expires_at"]
    log_event(connection, "approval_requested", {
        "operation_id": operation_id, "agent_id": agent_id, "tool_name": tool_name, "expires_at": expires_at,
    }, actor=agent_id)
    return expires_at


def is_approver(connection, agent_id):
    return connection.execute("SELECT 1 FROM approval_approvers WHERE agent_id = %s", (agent_id,)).fetchone() is not None


def lock_for_decision(connection, operation_id):
    approval = connection.execute(
        "SELECT operation_id, state, expires_at FROM tool_approvals WHERE operation_id = %s FOR UPDATE",
        (operation_id,),
    ).fetchone()
    if approval is None:
        return None
    # Read after acquiring the lock so a concurrent expiry's terminal result is already visible.
    saved = connection.execute(
        """
        SELECT agent_id, tool_name, dispatch_url, filter_config, canonical_input, response_status, response_body, background
        FROM tool_calls WHERE operation_id = %s
        """,
        (operation_id,),
    ).fetchone()
    return {**approval, **saved}


def due_approvals(connection):
    return connection.execute("""
        SELECT approval.operation_id, approval.expires_at, saved.agent_id, saved.tool_name
        FROM tool_approvals AS approval JOIN tool_calls AS saved USING (operation_id)
        WHERE approval.state = 'pending' AND approval.expires_at <= clock_timestamp()
        ORDER BY approval.expires_at LIMIT 20 FOR UPDATE OF approval SKIP LOCKED
    """).fetchall()


def record_decision(connection, row, state, actor=None, request_id=None):
    connection.execute(
        "UPDATE tool_approvals SET state = %s WHERE operation_id = %s", (state, row["operation_id"])
    )
    log_event(connection, f"approval_{state}", row, actor=actor, request_id=request_id)


def log_event(connection, event_type, row, *, actor=None, request_id=None, reason=None):
    audit.append_event(connection, {
        "type": event_type,
        "operation_id": row["operation_id"],
        "agent_id": actor,
        "requester_id": row.get("agent_id"),
        "tool_name": row.get("tool_name"),
        "expires_at": row["expires_at"].isoformat() if row.get("expires_at") is not None else None,
        "request_id": request_id,
        "reason": reason,
    })
