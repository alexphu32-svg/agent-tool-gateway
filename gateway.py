import json
from asyncio import sleep
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from math import ceil
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request as ToolRequest, urlopen
from uuid import uuid4

import psycopg
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from jsonschema import Draft202012Validator, ValidationError
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from settings import settings


DEMO_SCHEMA = {
    "type": "object",
    "properties": {"reference": {"type": "string", "minLength": 1}},
    "required": ["reference"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class CallClaim:
    operation_id: str
    dispatch_url: str | None = None


def connect_db():
    connection = psycopg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        dbname=settings.postgres_db,
        user=settings.postgres_user,
        password=settings.postgres_password,
        connect_timeout=settings.db_connect_timeout_seconds,
        options="-c statement_timeout=2000",
        row_factory=dict_row,
    )
    connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    return connection


@asynccontextmanager
async def lifespan(app: FastAPI):
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS tools (
                name text PRIMARY KEY,
                url text NOT NULL,
                input_schema jsonb NOT NULL
            )
        """)
        connection.execute(
            """
            INSERT INTO tools (name, url, input_schema) VALUES (%s, %s, %s)
            ON CONFLICT (name) DO NOTHING
            """,
            ("demo", f"{settings.stub_url.rstrip('/')}/invoke", Jsonb(DEMO_SCHEMA)),
        )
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
            INSERT INTO tool_permissions (agent_id, tool_name) VALUES ('agent-demo', 'demo')
            ON CONFLICT (agent_id, tool_name) DO NOTHING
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
    yield


app = FastAPI(title="Tool Gateway", lifespan=lifespan)


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request_id = uuid4().hex
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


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


@app.get("/tools")
def list_tools():
    try:
        with connect_db() as connection:
            tools = connection.execute(
                "SELECT name, url, input_schema FROM tools ORDER BY name"
            ).fetchall()
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The tool registry is unavailable.")
    return {"tools": tools}


@app.post("/tools/{tool_name}/calls")
async def run_tool(
    tool_name: str,
    request: Request,
    agent_id: str | None = Header(default=None, alias="X-Agent-ID"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    if not (agent_id or "").strip() or not (idempotency_key or "").strip():
        return error_response(
            400, "invalid_request", "X-Agent-ID and Idempotency-Key are required."
        )
    try:
        tool_input = await request.json()
        canonical_input = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError:
        return error_response(400, "invalid_request", "The body must contain valid JSON.")
    claim = await run_in_threadpool(
        claim_call, agent_id, idempotency_key, tool_name, tool_input, canonical_input
    )
    if isinstance(claim, Response):
        return claim
    if claim.dispatch_url is None:
        return await wait_for_result(claim.operation_id)
    return await run_in_threadpool(dispatch_and_store, claim, tool_name, tool_input)


def claim_call(agent_id: str, key: str, tool_name: str, tool_input: Any, canonical_input: str):
    try:
        with connect_db() as connection:
            tool = connection.execute(
                "SELECT url, input_schema FROM tools WHERE name = %s", (tool_name,)
            ).fetchone()
            if tool is None:
                return error_response(404, "tool_not_found", "The requested tool is not registered.")

            invalid_input = validate_input(tool["input_schema"], tool_input)
            if invalid_input is not None:
                return invalid_input

            permission = connection.execute(
                """
                SELECT 1 FROM tool_permissions WHERE agent_id = %s AND tool_name = %s
                FOR UPDATE
                """,
                (agent_id, tool_name),
            ).fetchone()
            if permission is None:
                return error_response(403, "forbidden", "The agent may not call this tool.")

            operation_id = f"op_{uuid4().hex}"
            created = connection.execute(
                """
                INSERT INTO tool_calls
                    (agent_id, idempotency_key, tool_name, canonical_input, operation_id)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (agent_id, idempotency_key) DO NOTHING
                RETURNING operation_id
                """,
                (agent_id, key, tool_name, canonical_input, operation_id),
            ).fetchone()
            if created is None:
                saved = connection.execute(
                    """
                    SELECT tool_name, canonical_input, operation_id, response_status, response_body
                    FROM tool_calls WHERE agent_id = %s AND idempotency_key = %s
                    """,
                    (agent_id, key),
                ).fetchone()
                if saved["tool_name"] != tool_name or saved["canonical_input"] != canonical_input:
                    return error_response(
                        409, "idempotency_conflict", "This idempotency key belongs to a different call."
                    )
                if saved["response_status"] is not None:
                    return stored_response(saved)
                return CallClaim(saved["operation_id"])

            denial = check_admission(connection, agent_id, tool_name)
            if denial is not None:
                connection.rollback()
                return denial
            return CallClaim(operation_id, tool["url"])
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The gateway could not check admission.")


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


def dispatch_and_store(claim, tool_name, tool_input):
    response = dispatch(claim.operation_id, tool_name, claim.dispatch_url, tool_input)
    try:
        with connect_db() as connection:
            connection.execute(
                "UPDATE tool_calls SET response_status = %s, response_body = %s WHERE operation_id = %s",
                (response.status_code, response.body, claim.operation_id),
            )
    except psycopg.Error:
        return error_response(503, "service_unavailable", "The gateway could not store the tool result.")
    return response


def validate_input(schema, tool_input):
    try:
        Draft202012Validator(schema).validate(tool_input)
    except ValidationError as exc:
        path = list(exc.absolute_path)
        if exc.validator == "required":
            path.append(next(name for name in exc.validator_value if name not in exc.instance))
        pointer_parts = [str(part).replace("~", "~0").replace("/", "~1") for part in path]
        field = "".join(f"/{part}" for part in pointer_parts)
        return error_response(422, "schema_invalid", exc.message, field=field)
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


def dispatch(operation_id, tool_name, url, tool_input):
    outbound = ToolRequest(
        url,
        data=json.dumps({"tool": tool_name, "input": tool_input}, sort_keys=True).encode(),
        headers={"Content-Type": "application/json", "X-Operation-ID": operation_id},
        method="POST",
    )
    try:
        with urlopen(outbound, timeout=settings.tool_timeout_seconds) as response:
            result = json.load(response)
    except HTTPError as exc:
        exc.close()
        if 400 <= exc.code < 500:
            return error_response(
                422, "tool_rejected", "The tool rejected the call.", operation_id=operation_id
            )
        return error_response(
            502, "tool_unavailable", "The tool returned an error.", operation_id=operation_id
        )
    except (OSError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            return error_response(
                504, "tool_timeout", "The tool request timed out.", operation_id=operation_id
            )
        return error_response(
            502, "tool_unavailable", "The tool did not return a usable result.", operation_id=operation_id
        )

    return JSONResponse({"operation_id": operation_id, "status": "succeeded", "result": result})
