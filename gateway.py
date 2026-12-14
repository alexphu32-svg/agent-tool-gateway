import json
from asyncio import CancelledError, Semaphore, create_task, sleep, timeout
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from logging import getLogger
from math import ceil
from time import monotonic
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
import psycopg
from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from jsonschema import Draft202012Validator, SchemaError, ValidationError
from psycopg.types.json import Jsonb
from referencing import Registry
from referencing.exceptions import Unresolvable

import approvals
import audit
import background
import request_logs
import tool_control
import tool_credentials
import tool_filters
from database import ConnectionLease, connect_db, pooled_connections
from demo_tools import DEMO_SCHEMA, DEMO_TOOLS
from request_logs import run_gateway_work as run_in_threadpool
from settings import settings


STUB_INVOKE_URL = f"{settings.stub_url.rstrip('/')}/invoke"
WORKER_POLL_SECONDS = 0.25
ATTEMPT_DENIALS = {
    "tool_busy": (503, "The tool has reached its concurrency limit."),
    "circuit_open": (503, "The tool circuit is open."),
    "tool_not_found": (404, "The requested tool is not registered."),
    "credential_unavailable": (503, "The tool credential is unavailable."),
    "service_unavailable": (503, "Tool execution controls are temporarily unavailable."),
}
logger = getLogger(__name__)


@dataclass(frozen=True)
class CallClaim:
    operation_id: str
    dispatch_url: str | None = None
    connection: psycopg.Connection | ConnectionLease | None = None
    attempts: int | None = 0
    filters: dict | None = None
    request_id: str | None = None


@dataclass(frozen=True)
class CallReplay:
    operation_id: str
    response: Response | None = None


@dataclass(frozen=True)
class CallDenial:
    response: Response
    operation_id: str | None = None


@dataclass(frozen=True)
class FilteredOutcome:
    response: Response
    filter_event: dict


def initialize_gateway():
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tools (
                name text PRIMARY KEY,
                url text NOT NULL,
                input_schema jsonb NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tool_permissions (
                agent_id text NOT NULL,
                tool_name text NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
                PRIMARY KEY (agent_id, tool_name)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tool_admissions (
                agent_id text NOT NULL,
                tool_name text NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
                admitted_at timestamptz NOT NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS tool_admissions_window
            ON tool_admissions (agent_id, tool_name, admitted_at)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tool_calls (
                agent_id text NOT NULL,
                idempotency_key text NOT NULL,
                tool_name text NOT NULL,
                canonical_input text NOT NULL,
                operation_id text NOT NULL UNIQUE,
                response_status integer,
                response_body bytea,
                PRIMARY KEY (agent_id, idempotency_key),
                CHECK ((response_status IS NULL) = (response_body IS NULL))
            )
        """)
        connection.execute("""
            ALTER TABLE tool_calls
                ADD COLUMN IF NOT EXISTS dispatch_url text,
                ADD COLUMN IF NOT EXISTS attempt_count integer,
                ADD COLUMN IF NOT EXISTS admitted_at timestamptz,
                ADD COLUMN IF NOT EXISTS filter_config jsonb,
                ADD COLUMN IF NOT EXISTS audit_input jsonb
        """)
        connection.execute("""
            ALTER TABLE tools
                ADD COLUMN IF NOT EXISTS filters jsonb CHECK (jsonb_typeof(filters) = 'object'),
                ADD COLUMN IF NOT EXISTS audit_input_allowlist jsonb CHECK (jsonb_typeof(audit_input_allowlist) = 'object')
        """)
        audit.initialize(connection)
        tool_control.initialize(connection)
        approvals.initialize(connection)
        background.initialize(connection)
        tool_credentials.initialize(connection)
        seed_demo_tools(connection)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with pooled_connections(), gateway_runtime(app):
        yield


@asynccontextmanager
async def gateway_runtime(app: FastAPI):
    await run_in_threadpool(initialize_gateway)
    async with httpx.AsyncClient(timeout=settings.tool_timeout_seconds) as client:
        app.state.tool_client = client
        await run_in_threadpool(expire_due_approvals)
        await recover_interrupted_calls(client)
        workers = [create_task(sweep_approval_expiry()), create_task(run_background_calls(client)),
                   create_task(run_webhook_deliveries())]
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            for worker in workers:
                with suppress(CancelledError):
                    await worker


def seed_demo_tools(connection):
    for name, spec in DEMO_TOOLS.items():
        filters = Jsonb(spec["filters"]) if "filters" in spec else None
        risk = spec.get("risk_level")
        connection.execute(
            """
            INSERT INTO tools (name, url, input_schema, concurrency_limit, filters, risk_level)
            VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING
            """,
            (name, STUB_INVOKE_URL, Jsonb(spec["input_schema"]), spec.get("concurrency_limit"), filters, risk),
        )
        connection.execute(
            """
            INSERT INTO tool_permissions (agent_id, tool_name)
            SELECT 'agent-demo', name FROM tools WHERE name = %s AND url = %s
                AND filters IS NOT DISTINCT FROM %s AND risk_level IS NOT DISTINCT FROM %s
            ON CONFLICT (agent_id, tool_name) DO NOTHING
            """,
            (name, STUB_INVOKE_URL, filters, risk),
        )


class IngressLimit:
    def __init__(self, app):
        self.app = app
        self.slots = Semaphore(settings.gateway_max_in_flight)
        self.waiting = 0

    async def acquire(self):
        if not self.slots.locked():
            await self.slots.acquire()
            return True
        if self.waiting >= settings.gateway_max_queued:
            return False
        self.waiting += 1
        try:
            async with timeout(settings.gateway_queue_timeout_seconds):
                await self.slots.acquire()
            return True
        except TimeoutError:
            return False
        finally:
            self.waiting -= 1

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = monotonic()
        acquired = await self.acquire()
        scope.setdefault("state", {}).update(
            ingress_started=started,
            ingress_queue_ms=request_logs.latency_ms(started),
            ingress_rejected=not acquired,
        )
        if not acquired:
            async def reject(request):
                return error_response(503, "gateway_busy", "The gateway is at capacity.")

            response = await request_logs.http_request(Request(scope, receive), reject, "gateway")
            await response(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.slots.release()


app = FastAPI(title="Tool Gateway", lifespan=lifespan)


@app.middleware("http")
async def log_gateway_request(request: Request, call_next):
    return await request_logs.http_request(request, call_next, "gateway")


app.add_middleware(IngressLimit)


@app.get("/health")
def health():
    try:
        with connect_db() as connection:
            connection.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse(status_code=503, content={"status": "unavailable"})

    return {"status": "ok"}


def error_response(status_code, code, message, *, field=None, operation_id=None, headers=None):
    error = {"code": code, "message": message}
    if field is not None:
        error["field"] = field
    body = {"error": error}
    if operation_id is not None:
        body.update(operation_id=operation_id, status="failed")
    return JSONResponse(status_code=status_code, content=body, headers=headers)


@app.get("/audit/verify")
def verify_audit():
    try:
        return audit.verify_chain()
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The audit chain is unavailable.")


@app.get("/audit")
def list_audit_events(
    agent_id: str | None = None,
    tool_name: str | None = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, max_length=8192),
):
    try:
        filters = {key: value for key, value in (("agent_id", agent_id), ("tool_name", tool_name)) if value is not None}
        if any("\x00" in value for value in filters.values()):
            raise ValueError("Audit filters must contain valid text.")
        for key, value in (("from_time", from_time), ("to_time", to_time)):
            if value is not None:
                if value.utcoffset() is None:
                    raise ValueError("Audit time filters require a timezone offset.")
                filters[key] = value.astimezone(UTC).isoformat()
        if "from_time" in filters and "to_time" in filters and filters["from_time"] >= filters["to_time"]:
            raise ValueError("from_time must be earlier than to_time.")
        return audit.read_page(limit, filters, cursor)
    except ValueError as error:
        return error_response(422, "invalid_audit_query", str(error))
    except audit.PageChanged:
        return error_response(409, "audit_snapshot_changed", "Audit history changed. Restart without a cursor.")
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The audit log is unavailable.")


@app.get("/tools")
def list_tools():
    try:
        with connect_db() as connection:
            tools = connection.execute(
                "SELECT name, url, input_schema, concurrency_limit, filters, risk_level FROM tools ORDER BY name"
            ).fetchall()
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The tool registry is unavailable.")
    return {"tools": [registered_tool(tool) for tool in tools]}


def registered_tool(row):
    for optional in ("concurrency_limit", "filters", "risk_level"):
        if row[optional] is None:
            del row[optional]
    return row


@app.post("/tools", status_code=201)
async def register_tool(request: Request):
    try:
        registration = await request.json()
    except ValueError:
        return error_response(422, "invalid_registration", "The body must contain valid JSON.")
    if not isinstance(registration, dict) or not {"name", "url", "input_schema"} <= registration.keys():
        return error_response(422, "invalid_registration", "Provide name, url, and input_schema.")

    name = registration["name"]
    url = registration["url"]
    schema = registration["input_schema"]
    limit = registration.get("concurrency_limit")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not name.isprintable()
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
    ):
        return error_response(422, "invalid_registration", "The name must be a single URL path segment.")
    try:
        if not isinstance(url, str) or any(character.isspace() or ord(character) < 32 for character in url):
            raise ValueError
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or not target.hostname or target.username is not None:
            raise ValueError
        if target.port == 0:
            raise ValueError
    except ValueError:
        return error_response(422, "invalid_registration", "Provide an absolute HTTP or HTTPS execution URL.")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        return error_response(422, "invalid_registration", "input_schema must be a valid Draft 2020-12 JSON Schema.")
    if "concurrency_limit" in registration and (type(limit) is not int or not 0 < limit <= 2_147_483_647):
        return error_response(422, "invalid_registration", "concurrency_limit must be a positive Postgres integer.")
    filters = None
    if "filters" in registration:
        try:
            filters = tool_filters.validate_config(registration["filters"])
        except ValueError as error:
            return error_response(422, "invalid_registration", str(error))
    risk_level = registration.get("risk_level")
    if "risk_level" in registration and risk_level not in approvals.RISK_LEVELS:
        return error_response(422, "invalid_registration", "risk_level must be read, write, or destructive.")

    allowlist = registration.get("audit_input_allowlist")
    if "audit_input_allowlist" in registration:
        try:
            audit.validate_input_allowlist(allowlist)
        except ValueError as error:
            return error_response(422, "invalid_registration", str(error))

    return await run_in_threadpool(insert_tool, name, url, schema, limit, filters, risk_level, allowlist)


def insert_tool(name, url, schema, limit, filters, risk_level, allowlist):
    try:
        with connect_db() as connection:
            tool = connection.execute(
                """
                INSERT INTO tools (name, url, input_schema, concurrency_limit, filters, risk_level, audit_input_allowlist)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (name) DO NOTHING
                RETURNING name, url, input_schema, concurrency_limit, filters, risk_level
                """,
                (name, url, Jsonb(schema), limit, Jsonb(filters) if filters is not None else None,
                 risk_level, Jsonb(allowlist) if allowlist is not None else None),
            ).fetchone()
    except (psycopg.DataError, UnicodeError):
        return error_response(422, "invalid_registration", "The registry cannot store this registration.")
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The tool registry is unavailable.")
    if tool is None:
        return error_response(409, "tool_already_registered", "A tool with this name is already registered.")
    return registered_tool(tool)


@app.put("/tools/{tool_name}/credential")
async def rotate_credential(
    tool_name: str, request: Request, agent_id: str | None = Header(default=None, alias="X-Agent-ID")
):
    if not agent_id or not agent_id.strip():
        return error_response(403, "forbidden", "Credential rotation requires a credential administrator.")
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        body = None
    token = body.get("credential") if isinstance(body, dict) else None
    return await run_in_threadpool(save_credential, tool_name, agent_id, token, request.state.request_id)


def save_credential(tool_name, agent_id, token, request_id):
    try:
        with connect_db() as connection:
            if not tool_credentials.is_admin(connection, agent_id):
                return error_response(403, "forbidden", "Credential rotation requires a credential administrator.")
            if not tool_credentials.valid_token(token):
                return error_response(422, "invalid_credential", "Provide a valid bearer token of at most 4096 characters.")
            version = tool_credentials.rotate(connection, tool_name, token)
            if version is None:
                return error_response(404, "tool_not_found", "The requested tool is not registered.")
            audit.append_event(connection, {
                "type": "credential_rotated", "agent_id": agent_id, "tool_name": tool_name,
                "credential_version": version, "request_id": request_id,
            })
    except tool_credentials.CredentialUnavailable:
        return error_response(503, "credential_unavailable", "The tool credential is unavailable.")
    except psycopg.Error:
        return error_response(503, "service_unavailable", "Credential rotation is unavailable.")
    return {"tool_name": tool_name, "version": version}


@app.post("/tools/{tool_name}/calls")
async def run_tool(
    tool_name: str,
    request: Request,
    agent_id: str | None = Header(default=None, alias="X-Agent-ID"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    webhook_url: str | None = Header(default=None, alias="X-Webhook-URL"),
    run_in_background: bool = Query(default=False, alias="background"),
):
    request_details = {
        "request_id": request.state.request_id, "agent_id": agent_id, "tool_name": tool_name, "input": None,
    }
    if not (agent_id or "").strip() or not (idempotency_key or "").strip():
        return await deny_call(
            request_details, error_response(400, "invalid_request", "X-Agent-ID and Idempotency-Key are required.")
        )
    if webhook_url is not None and not run_in_background:
        return await deny_call(request_details, error_response(400, "invalid_request", "Webhooks require background=true."))
    try:
        tool_input, body_size = await tool_filters.read_input(request)
        canonical_input = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except tool_filters.FilterBlock as block:
        return await deny_call(request_details, filter_response(block), filter_event=block.audit_event())
    except (ValueError, RecursionError):
        return await deny_call(
            request_details, error_response(400, "invalid_request", "The body must contain valid JSON.")
        )
    request_details["input"] = audit.sanitized_input(tool_input)
    try:
        tool, existing = await run_in_threadpool(
            lookup_tool_call, agent_id, idempotency_key, tool_name, canonical_input, run_in_background, webhook_url,
        )
    except psycopg.Error:
        return await deny_call(
            request_details, error_response(503, "service_unavailable", "The tool registry is unavailable.")
        )
    if tool is None:
        return await deny_call(request_details, error_response(404, "tool_not_found", "The requested tool is not registered."))
    if existing is not None:
        return await respond_to_replay_or_denial(request_details, existing)
    try:
        policy = tool_filters.load_config(tool["filters"])
        tool_filters.check_input_limits(tool_input, body_size, policy)
    except tool_filters.FilterBlock as block:
        return await deny_call(request_details, filter_response(block), filter_event=block.audit_event())
    invalid_input = await run_in_threadpool(validate_input, tool["input_schema"], tool_input)
    if invalid_input is not None:
        return await deny_call(request_details, invalid_input)
    try:
        await tool_filters.check_input(tool_input, policy)
        if webhook_url is not None:
            await background.checked_destination(webhook_url)
    except tool_filters.FilterBlock as block:
        return await deny_call(request_details, filter_response(block), filter_event=block.audit_event())
    if webhook_url is not None and not settings.webhook_signing_secret:
        return await deny_call(request_details, error_response(503, "service_unavailable", "Webhook signing is unavailable."))
    claim = await run_in_threadpool(
        claim_call, agent_id, idempotency_key, tool_name, canonical_input, tool, policy, request.state.request_id,
        run_in_background, webhook_url,
    )
    if isinstance(claim, (CallDenial, CallReplay)):
        return await respond_to_replay_or_denial(request_details, claim)
    if isinstance(claim, Response):
        return claim
    try:
        outcome = await dispatch(request.app.state.tool_client, claim, tool_name, tool_input)
        return await run_in_threadpool(store_result, claim, outcome)
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The gateway could not persist the tool call.")
    finally:
        claim.connection.close()


async def respond_to_replay_or_denial(request_details, claim):
    if isinstance(claim, CallDenial):
        return await deny_call(request_details, claim.response, claim.operation_id)
    failure = await log_request_event({
        **request_details, "type": "request_replayed", "operation_id": claim.operation_id,
    })
    if failure is not None:
        return failure
    if claim.response is not None:
        return claim.response
    return await wait_for_result(claim.operation_id)


@app.get("/calls/{operation_id}")
def poll_background_call(operation_id: str, agent_id: str | None = Header(default=None, alias="X-Agent-ID")):
    if not (agent_id or "").strip():
        return error_response(400, "invalid_request", "X-Agent-ID is required.")
    try:
        with connect_db() as connection:
            saved = connection.execute("""
                SELECT saved.response_status, saved.response_body, saved.attempt_count,
                       approval.state AS approval_state, approval.expires_at
                FROM tool_calls AS saved LEFT JOIN tool_approvals AS approval USING (operation_id)
                WHERE saved.operation_id = %s AND saved.agent_id = %s AND saved.background
            """, (operation_id, agent_id)).fetchone()
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The background result is unavailable.")
    if saved is None:
        return error_response(404, "call_not_found", "The background call does not exist for this agent.")
    if saved["response_status"] is not None:
        return {**json.loads(saved["response_body"]), "http_status": saved["response_status"]}
    if saved["approval_state"] == "pending":
        return pending_approval(operation_id, saved["expires_at"])
    return background_pending(operation_id, saved["attempt_count"])


def background_pending(operation_id, attempts=0):
    status = "running" if attempts else "queued"
    return JSONResponse({"operation_id": operation_id, "status": status}, status_code=202)


@app.post("/approvals/{operation_id}")
async def decide_approval(
    operation_id: str,
    request: Request,
    actor: str | None = Header(default=None, alias="X-Agent-ID"),
):
    if not (actor or "").strip():
        return error_response(400, "invalid_request", "X-Agent-ID is required.")
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("decision") not in ("approve", "reject"):
        return error_response(400, "invalid_request", "Provide a decision of approve or reject.")

    try:
        decision = await run_in_threadpool(record_approval_decision, operation_id, actor, body["decision"],
                                           request.state.request_id)
        if isinstance(decision, Response):
            return decision
        claim, tool_name, canonical_input = decision
        try:
            result = await dispatch_saved_call(request.app.state.tool_client, claim, tool_name, canonical_input)
            return await run_in_threadpool(store_result, claim, result)
        finally:
            claim.connection.close()
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The gateway could not complete the approval request.")


def pending_approval(operation_id, expires_at):
    return JSONResponse({
        "operation_id": operation_id, "status": "pending_approval", "expires_at": expires_at.isoformat(),
    }, status_code=202)


def approval_elapsed(connection, row):
    now = connection.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    return row["expires_at"] <= now


def expire_approval(connection, row, request_id=None):
    approvals.record_decision(connection, row, "expired", request_id=request_id)
    claim = CallClaim(row["operation_id"], connection=connection)
    return store_result(claim, error_response(
        410, "approval_expired", "The approval window elapsed.", operation_id=claim.operation_id,
    ))


def expire_due_approvals():
    with connect_db() as connection:
        for row in approvals.due_approvals(connection):
            expire_approval(connection, row)


async def sweep_approval_expiry():
    while True:
        await sleep(1)
        try:
            await run_in_threadpool(expire_due_approvals)
        except psycopg.Error:
            logger.warning("Approval expiry sweep failed.")


def approval_denied(connection, row, actor, request_id, status, reason, message):
    approvals.log_event(connection, "approval_denied", row, actor=actor, request_id=request_id, reason=reason)
    return error_response(status, reason, message)


def record_approval_decision(operation_id, actor, decision, request_id):
    connection = connect_db()
    owned = False
    try:
        with connection.transaction():
            row = approvals.lock_for_decision(connection, operation_id)
            if row is None:
                return approval_denied(connection, {"operation_id": operation_id}, actor, request_id,
                                       404, "approval_not_found", "No approval exists for this operation.")
            if actor == row["agent_id"]:
                return approval_denied(connection, row, actor, request_id,
                                       403, "self_approval", "The requesting agent cannot decide its own approval.")
            if not approvals.is_approver(connection, actor):
                return approval_denied(connection, row, actor, request_id,
                                       403, "approver_required", "This agent is not an approver.")
            if row["state"] == "expired":
                approvals.log_event(connection, "approval_denied", row, actor=actor, request_id=request_id,
                                    reason="approval_expired")
                return stored_response(row)
            if row["state"] != "pending":
                return approval_denied(connection, row, actor, request_id,
                                       409, "approval_decided", "This approval already has a decision.")
            if approval_elapsed(connection, row):
                return expire_approval(connection, row, request_id)
            if decision == "reject":
                approvals.record_decision(connection, row, "rejected", actor, request_id)
                return store_result(CallClaim(operation_id, connection=connection), error_response(
                    403, "approval_rejected", "The approver rejected the operation.", operation_id=operation_id,
                ))

            if row["background"]:
                approvals.record_decision(connection, row, "approved", actor, request_id)
                return background_pending(operation_id)
            connection.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (operation_id,))
            approvals.record_decision(connection, row, "approved", actor, request_id)
        owned = True
        claim = CallClaim(operation_id, row["dispatch_url"], connection, filters=row["filter_config"], request_id=request_id)
        return claim, row["tool_name"], row["canonical_input"]
    finally:
        if not owned:
            connection.close()


async def log_request_event(event):
    try:
        await run_in_threadpool(audit.append_request_event, event)
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The gateway could not persist the audit event.")
    return None


async def deny_call(request_details, response, operation_id=None, *, filter_event=None):
    event = {
        **request_details,
        "type": "request_denied",
        "operation_id": operation_id,
        "http_status": response.status_code,
        "reason": json.loads(response.body)["error"]["code"],
    }
    if filter_event is not None:
        event["filters"] = [filter_event]
    failure = await log_request_event(event)
    return failure if failure is not None else response


SAVED_CALL_QUERY = """
    SELECT saved.tool_name, saved.canonical_input, saved.operation_id,
           saved.response_status, saved.response_body, saved.background, saved.webhook_url,
           saved.attempt_count, approval.state AS approval_state
    FROM tool_calls AS saved LEFT JOIN tool_approvals AS approval USING (operation_id)
    WHERE saved.agent_id = %s AND saved.idempotency_key = %s
"""


def lookup_tool_call(agent_id, key, tool_name, canonical_input, run_in_background, webhook_url):
    with connect_db() as connection:
        row = connection.execute(
            f"""
            SELECT tools.url, tools.input_schema, tools.filters, tools.risk_level,
                   permission.agent_id IS NOT NULL AS permitted, saved.*
            FROM tools
            LEFT JOIN tool_permissions AS permission ON permission.tool_name = tools.name AND permission.agent_id = %s
            LEFT JOIN ({SAVED_CALL_QUERY}) AS saved ON true
            WHERE tools.name = %s
            """,
            (agent_id, agent_id, key, tool_name),
        ).fetchone()
        if row is None or row["operation_id"] is None:
            return row, None
        if not row["permitted"]:
            return row, CallDenial(error_response(403, "forbidden", "The agent may not call this tool."))
        return row, replay_saved_call(connection, row, tool_name, canonical_input, run_in_background, webhook_url)


def replay_saved_call(connection, saved, tool_name, canonical_input, run_in_background, webhook_url):
    operation_id = saved["operation_id"]
    if (saved["tool_name"] != tool_name or saved["canonical_input"] != canonical_input
            or saved["background"] != run_in_background or saved["webhook_url"] != webhook_url):
        return CallDenial(
            error_response(409, "idempotency_conflict", "This idempotency key belongs to a different call."),
            operation_id,
        )
    if saved["response_status"] is not None:
        return CallReplay(operation_id, stored_response(saved))
    if saved["approval_state"] == "pending":
        pending = approvals.lock_for_decision(connection, operation_id)
        if pending["state"] == "pending":
            if approval_elapsed(connection, pending):
                return CallReplay(operation_id, expire_approval(connection, pending))
            return CallReplay(operation_id, pending_approval(operation_id, pending["expires_at"]))
        if pending["response_status"] is not None:
            return CallReplay(operation_id, stored_response(pending))
    if saved["background"]:
        return CallReplay(operation_id, background_pending(operation_id, saved["attempt_count"]))
    return CallReplay(operation_id)


def claim_call(agent_id: str, key: str, tool_name: str, canonical_input: str, tool: dict, policy: dict, request_id: str,
               run_in_background: bool, webhook_url: str | None):
    connection = None
    owned = False
    try:
        connection = connect_db()
        with connection.transaction():
            permission = connection.execute(
                """
                SELECT tools.audit_input_allowlist
                FROM tool_permissions AS permission JOIN tools ON tools.name = permission.tool_name
                WHERE permission.agent_id = %s AND permission.tool_name = %s
                FOR UPDATE OF permission
                """,
                (agent_id, tool_name),
            ).fetchone()
            if permission is None:
                return CallDenial(error_response(403, "forbidden", "The agent may not call this tool."))

            operation_id = f"op_{uuid4().hex}"
            tool_input = json.loads(canonical_input)
            created = connection.execute(
                """
                INSERT INTO tool_calls
                    (agent_id, idempotency_key, tool_name, canonical_input, operation_id,
                     dispatch_url, attempt_count, admitted_at, filter_config, background, webhook_url, audit_input)
                VALUES (%s, %s, %s, %s, %s, %s, 0, clock_timestamp(), %s, %s, %s, %s)
                ON CONFLICT (agent_id, idempotency_key) DO NOTHING
                RETURNING operation_id
                """,
                (agent_id, key, tool_name, canonical_input, operation_id, tool["url"], Jsonb(policy),
                 run_in_background, webhook_url, Jsonb(audit.sanitized_input(tool_input))),
            ).fetchone()
            if created is None:
                saved = connection.execute(SAVED_CALL_QUERY, (agent_id, key)).fetchone()
                return replay_saved_call(connection, saved, tool_name, canonical_input, run_in_background, webhook_url)

            denial = check_admission(connection, agent_id, tool_name)
            if denial is not None:
                connection.execute("DELETE FROM tool_calls WHERE operation_id = %s", (operation_id,))
                return CallDenial(denial)
            if permission["audit_input_allowlist"]:
                snapshot = audit.terminal_input_snapshot(
                    connection, tool_name, tool_input, permission["audit_input_allowlist"],
                )
                if "values" in snapshot:
                    connection.execute(
                        "UPDATE tool_calls SET audit_input = %s WHERE operation_id = %s", (Jsonb(snapshot), operation_id),
                    )
            if tool["risk_level"] == "destructive":
                expires_at = approvals.request_approval(connection, operation_id, agent_id, tool_name)
                return pending_approval(operation_id, expires_at)
            if run_in_background:
                return background_pending(operation_id)
            # Hold ownership across the admission commit and all outbound attempts.
            connection.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (operation_id,))
        owned = True
        return CallClaim(operation_id, tool["url"], connection, filters=policy, request_id=request_id)
    except psycopg.Error:
        return CallDenial(error_response(503, "service_unavailable", "The gateway could not check admission."))
    finally:
        if connection is not None and not owned:
            connection.close()


def stored_response(call):
    return Response(
        content=call["response_body"], status_code=call["response_status"], media_type="application/json"
    )


def read_completed_call(operation_id):
    with connect_db() as connection:
        return connection.execute(
            """
            SELECT response_status, response_body FROM tool_calls
            WHERE operation_id = %s AND response_status IS NOT NULL
            """,
            (operation_id,),
        ).fetchone()


async def wait_for_result(operation_id):
    deadline = monotonic() + max(30, settings.tool_timeout_seconds + settings.db_connect_timeout_seconds)
    try:
        while monotonic() < deadline:
            saved = await run_in_threadpool(read_completed_call, operation_id)
            if saved is not None:
                return stored_response(saved)
            await sleep(0.05)
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The stored result is unavailable.")
    return error_response(503, "service_unavailable", "The original result is not ready. Retry with the same key.")


def store_result(claim, result):
    response = result.response if isinstance(result, FilteredOutcome) else result
    outcome = json.loads(response.body)
    with claim.connection.transaction():
        saved = claim.connection.execute(
            """
            UPDATE tool_calls SET response_status = %s, response_body = %s
            WHERE operation_id = %s AND response_status IS NULL
            RETURNING agent_id, tool_name, canonical_input, attempt_count, admitted_at, webhook_url, audit_input
            """,
            (response.status_code, response.body, claim.operation_id),
        ).fetchone()
        if saved is not None:
            event = {
                "type": "operation_terminal",
                "operation_id": claim.operation_id,
                "agent_id": saved["agent_id"],
                "tool_name": saved["tool_name"],
                "input": saved["audit_input"] if saved["audit_input"] is not None
                else audit.sanitized_input(json.loads(saved["canonical_input"])),
                "status": outcome["status"],
                "http_status": response.status_code,
                "reason": outcome.get("error", {}).get("code"),
                "admitted_at": saved["admitted_at"].isoformat() if saved["admitted_at"] is not None else None,
                "attempt_count": saved["attempt_count"],
            }
            if isinstance(result, FilteredOutcome):
                event["filters"] = [result.filter_event]
            audit.append_event(claim.connection, event)
            if saved["webhook_url"] is not None:
                background.enqueue_delivery(claim.connection, claim.operation_id, saved["webhook_url"],
                                            response.status_code, outcome)
    return response


def reserve_attempt(claim, tool_name, *, first_attempt):
    with claim.connection.transaction():
        permit = tool_control.reserve(claim.connection, tool_name)
        if isinstance(permit, str):
            return permit
        try:
            version, token = tool_credentials.for_attempt(
                claim.connection, claim.operation_id, tool_name, first_attempt=first_attempt,
            )
        except tool_credentials.CredentialUnavailable:
            tool_control.finish(claim.connection, permit, healthy=None)
            return "credential_unavailable"
        claim.connection.execute(
            """
            UPDATE tool_calls SET attempt_count = attempt_count + 1, credential_version = %s
            WHERE operation_id = %s
            """,
            (version, claim.operation_id),
        )
        return permit, token


def unfinished_operations(run_in_background=False):
    with connect_db() as connection:
        return [
            row["operation_id"] for row in connection.execute("""
                SELECT saved.operation_id FROM tool_calls AS saved LEFT JOIN tool_approvals USING (operation_id)
                WHERE saved.background = %s AND saved.response_status IS NULL
                  AND (tool_approvals.state IS NULL OR tool_approvals.state = 'approved')
                ORDER BY saved.admitted_at, saved.operation_id LIMIT %s
            """, (run_in_background, 32 if run_in_background else None))
        ]


def claim_recovery(operation_id):
    connection = connect_db()
    call = None
    try:
        with connection.transaction():
            locked = connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked", (operation_id,)
            ).fetchone()["locked"]
            if not locked:
                return None
            row = connection.execute(
                """
                SELECT saved.tool_name, saved.canonical_input, saved.attempt_count,
                       COALESCE(saved.filter_config, tools.filters) AS filter_config,
                       COALESCE(saved.dispatch_url, tools.url) AS dispatch_url
                FROM tool_calls AS saved LEFT JOIN tools ON tools.name = saved.tool_name
                LEFT JOIN tool_approvals ON tool_approvals.operation_id = saved.operation_id
                WHERE saved.operation_id = %s AND saved.response_status IS NULL
                  AND (tool_approvals.state IS NULL OR tool_approvals.state = 'approved')
                """,
                (operation_id,),
            ).fetchone()
        if row is not None:
            call = CallClaim(operation_id, row["dispatch_url"], connection, row["attempt_count"],
                             row["filter_config"], request_id=uuid4().hex)
            return call, row["tool_name"], row["canonical_input"]
    finally:
        if call is None:
            connection.close()


async def recover_interrupted_calls(client):
    for operation_id in await run_in_threadpool(unfinished_operations):
        await resume_saved_call(client, operation_id)


async def resume_saved_call(client, operation_id, *, run_in_background=False):
    recovery = await run_in_threadpool(claim_recovery, operation_id)
    if recovery is None:
        return False
    claim, tool_name, canonical_input = recovery
    try:
        if run_in_background and claim.attempts == 0 and claim.dispatch_url is not None:
            result = await dispatch_saved_call(client, claim, tool_name, canonical_input)
        else:
            result = await recover_call(client, claim, tool_name, canonical_input)
        await run_in_threadpool(store_result, claim, result)
    finally:
        claim.connection.close()
    return True


async def run_background_calls(client):
    while True:
        try:
            for operation_id in await run_in_threadpool(unfinished_operations, True):
                if await resume_saved_call(client, operation_id, run_in_background=True):
                    break
            else:
                await sleep(WORKER_POLL_SECONDS)
        except psycopg.Error:
            logger.warning("Background call processing failed.")
            await sleep(WORKER_POLL_SECONDS)


async def run_webhook_deliveries():
    if not settings.webhook_signing_secret:
        return
    while True:
        try:
            delivery = await run_in_threadpool(background.claim_delivery)
            if delivery is None:
                await sleep(WORKER_POLL_SECONDS)
                continue
            try:
                outcome, block = await background.send_delivery(delivery)
                if outcome == "delivered":
                    await run_in_threadpool(background.acknowledge_delivery, delivery)
                else:
                    await run_in_threadpool(background.schedule_retry, delivery)
                if block is not None:
                    await run_in_threadpool(background.log_block, delivery, block)
                background.log_delivery(delivery, outcome)
            finally:
                delivery.connection.close()
        except psycopg.Error:
            logger.warning("Webhook delivery processing failed.")
            await sleep(WORKER_POLL_SECONDS)


async def recover_call(client, claim, tool_name, canonical_input):
    try:
        claim = replace(claim, filters=tool_filters.load_config(claim.filters))
    except tool_filters.FilterBlock as block:
        return blocked_outcome(claim.operation_id, block)
    can_dispatch = claim.attempts == 0 and claim.dispatch_url is not None
    if claim.dispatch_url == STUB_INVOKE_URL:
        committed, missing = await read_stub_result(client, claim, tool_name, attempted=bool(claim.attempts))
        if committed is not None:
            return committed
        if missing and claim.attempts is not None and claim.attempts < settings.tool_max_attempts:
            can_dispatch = True
    if can_dispatch:
        return await dispatch_saved_call(client, claim, tool_name, canonical_input)
    return unknown_outcome(claim.operation_id)


async def dispatch_saved_call(client, claim, tool_name, canonical_input):
    tool_input = json.loads(canonical_input)
    try:
        claim = replace(claim, filters=tool_filters.load_config(claim.filters))
        tool_filters.check_saved_input(tool_input, claim.filters)
        await tool_filters.check_input(tool_input, claim.filters)
    except tool_filters.FilterBlock as block:
        return blocked_outcome(claim.operation_id, block, ambiguous=bool(claim.attempts))
    return await dispatch(client, claim, tool_name, tool_input)


def validate_input(schema, tool_input):
    try:
        Draft202012Validator(schema, registry=Registry()).validate(tool_input)
    except ValidationError as exc:
        path = list(exc.absolute_path)
        if exc.validator == "required":
            path.append(next(name for name in exc.validator_value if name not in exc.instance))
        pointer_parts = [str(part).replace("~", "~0").replace("/", "~1") for part in path]
        field = "".join(f"/{part}" for part in pointer_parts)
        return error_response(422, "schema_invalid", exc.message, field=field)
    except (Unresolvable, RecursionError):
        return error_response(422, "schema_invalid", "The input schema could not validate this request.")
    return None


def check_admission(connection, agent_id, tool_name):
    pair = (agent_id, tool_name)
    # Sample time after acquiring the lock, so waiting transactions get the current window.
    now = connection.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    cutoff = now - timedelta(minutes=1)
    connection.execute(
        "DELETE FROM tool_admissions WHERE agent_id = %s AND tool_name = %s AND admitted_at <= %s",
        (*pair, cutoff),
    )
    admissions = connection.execute(
        """
        SELECT admitted_at
        FROM tool_admissions WHERE agent_id = %s AND tool_name = %s
        ORDER BY admitted_at
        """,
        pair,
    ).fetchall()
    if len(admissions) >= settings.rate_limit_per_minute:
        next_slot = admissions[len(admissions) - settings.rate_limit_per_minute]["admitted_at"]
        retry_after = ceil((next_slot - cutoff).total_seconds())
        return error_response(
            429,
            "rate_limited",
            "The agent has reached this tool's one-minute limit.",
            headers={"Retry-After": str(retry_after)},
        )
    connection.execute(
        "INSERT INTO tool_admissions (agent_id, tool_name, admitted_at) VALUES (%s, %s, %s)",
        (*pair, now),
    )
    return None


async def dispatch(client, claim, tool_name, tool_input):
    operation_id = claim.operation_id
    url = claim.dispatch_url
    replay_safe = url == STUB_INVOKE_URL
    headers = {"X-Operation-ID": operation_id, "Content-Type": "application/json", "X-Request-ID": claim.request_id}
    body = json.dumps({"tool": tool_name, "input": tool_input}, sort_keys=True).encode()
    delay = settings.tool_retry_base_seconds
    ambiguous = claim.attempts > 0
    blocked = None
    timed_out = False

    for attempt in range(claim.attempts, settings.tool_max_attempts):
        if attempt > claim.attempts:
            try:
                await tool_filters.check_input(tool_input, claim.filters)
            except tool_filters.FilterBlock as block:
                return blocked_outcome(operation_id, block, ambiguous=ambiguous)
        try:
            reserved = await run_in_threadpool(reserve_attempt, claim, tool_name, first_attempt=attempt == 0)
        except psycopg.errors.QueryCanceled:
            request_logs.emit("tool_control_timeout", request_id=claim.request_id, operation_id=operation_id,
                              tool=tool_name, stage="reserve")
            blocked = "service_unavailable"
            break
        if isinstance(reserved, str):
            blocked = reserved
            break
        permit, token = reserved
        attempt_headers = {**headers, "Authorization": f"Bearer {token}"} if token is not None else headers
        timed_out = False
        healthy = None
        upstream_status = None
        upstream_latency = None
        started = monotonic()
        try:
            async with timeout(settings.tool_timeout_seconds):
                async with client.stream("POST", url, content=body, headers=attempt_headers) as response:
                    upstream_status = response.status_code
                    if response.is_success:
                        payload = await tool_filters.read_output(response, claim.filters)
            upstream_latency = request_logs.latency_ms(started)
            if response.is_success:
                result = tool_success(operation_id, payload, claim.filters, token)
                healthy = True
                return result
            if response.is_client_error:
                healthy = True
                if ambiguous:
                    break
                return error_response(
                    422, "tool_rejected", "The tool rejected the call.", operation_id=operation_id
                )
            healthy = False
            if not (replay_safe and response.headers.get("X-Operation-Not-Applied") == "true"):
                ambiguous = True
        except tool_filters.FilterBlock as block:
            healthy = True
            return blocked_outcome(operation_id, block)
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            healthy = False
            timed_out = True
        except httpx.ConnectError:
            healthy = False
        except (TimeoutError, httpx.TimeoutException):
            healthy = False
            timed_out = True
            ambiguous = True
        except (httpx.RequestError, httpx.InvalidURL, ValueError, RecursionError):
            healthy = False
            ambiguous = True
        finally:
            if upstream_latency is None:
                upstream_latency = request_logs.latency_ms(started)
            try:
                await run_in_threadpool(tool_control.finish, claim.connection, permit, healthy)
            except psycopg.errors.QueryCanceled:
                request_logs.emit("tool_control_timeout", request_id=claim.request_id, operation_id=operation_id,
                                  tool=tool_name, stage="finish")
                blocked = "service_unavailable"
            finally:
                request_logs.emit(
                    "tool_attempt", service="gateway", request_id=claim.request_id, operation_id=operation_id,
                    tool=tool_name, attempt=attempt + 1, upstream_status=upstream_status,
                    latency_ms=upstream_latency, timed_out=timed_out,
                )

        if blocked is not None or attempt + 1 == settings.tool_max_attempts or (ambiguous and not replay_safe):
            break
        await sleep(delay)
        delay = min(delay * 2, 5)

    if replay_safe and (blocked is None or ambiguous):
        committed, _ = await read_stub_result(client, claim, tool_name, attempted=True)
        if committed is not None:
            return committed
    if ambiguous:
        return unknown_outcome(operation_id)
    if blocked is not None:
        status, message = ATTEMPT_DENIALS[blocked]
        return error_response(status, blocked, message, operation_id=operation_id)
    if timed_out:
        return error_response(504, "tool_timeout", "The tool request timed out.", operation_id=operation_id)
    return error_response(
        502, "retries_exhausted", "The tool retry budget is exhausted.", operation_id=operation_id
    )


def filter_response(block, operation_id=None):
    code, message = {
        403: ("input_blocked", "An input filter blocked the request."),
        413: ("input_too_large", "The request exceeds the tool's input limits."),
        502: ("output_blocked", "An output filter blocked the tool result."),
    }[block.status]
    return error_response(block.status, code, message, operation_id=operation_id)


def blocked_outcome(operation_id, block, *, ambiguous=False):
    response = unknown_outcome(operation_id) if ambiguous else filter_response(block, operation_id)
    return FilteredOutcome(response, block.audit_event())


def tool_success(operation_id, result, policy, token):
    if token is not None and any(token in value for _, value in tool_filters.strings(result)):
        raise tool_filters.FilterBlock("tool_credentials", "credential_in_output", 502)
    result, event = tool_filters.check_output(result, policy)
    try:
        response = JSONResponse({"operation_id": operation_id, "status": "succeeded", "result": result})
    except (ValueError, RecursionError) as error:
        if policy.get("mask_personal_data"):
            raise tool_filters.FilterBlock("mask_personal_data", "filter_error", 502) from error
        raise
    return FilteredOutcome(response, event) if event is not None else response


def unknown_outcome(operation_id):
    return error_response(
        502, "outcome_unknown", "The tool may have committed. This operation will not be replayed automatically.",
        operation_id=operation_id,
    )


def read_pinned_token(claim, tool_name):
    with claim.connection.transaction():
        return tool_credentials.for_attempt(claim.connection, claim.operation_id, tool_name)[1]


async def read_stub_result(client, claim, tool_name, *, attempted):
    operation_id = claim.operation_id
    successful_lookup = False
    try:
        token = await run_in_threadpool(read_pinned_token, claim, tool_name) if attempted else None
        headers = {"X-Request-ID": claim.request_id}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        async with timeout(settings.tool_timeout_seconds):
            async with client.stream(
                "GET", urljoin(claim.dispatch_url, f"/operations/{operation_id}"),
                headers=headers,
            ) as response:
                successful_lookup = response.is_success
                if successful_lookup or response.status_code == 404:
                    result = await tool_filters.read_output(response, claim.filters, envelope=True)
        if response.is_success:
            if (
                isinstance(result, dict)
                and result.get("operation_id") == operation_id
                and result.get("status") == "committed"
                and result.get("execution_status") == 200
                and "execution_body" in result
            ):
                return tool_success(operation_id, result["execution_body"], claim.filters, token), False
        if response.status_code == 404:
            if isinstance(result, dict) and isinstance(result.get("error"), dict):
                return None, result["error"].get("code") == "result_not_found"
    except tool_filters.FilterBlock as block:
        if successful_lookup:
            return blocked_outcome(operation_id, block), False
    except (tool_credentials.CredentialUnavailable, TimeoutError, httpx.RequestError, ValueError, RecursionError):
        pass
    return None, False
