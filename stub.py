import json
from asyncio import Event
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from database import connect_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    with connect_db() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS stub_operations (
                operation_id text PRIMARY KEY,
                tool_name text NOT NULL,
                canonical_input text NOT NULL,
                execution_status integer NOT NULL,
                execution_body jsonb NOT NULL
            )
        """)
    yield


app = FastAPI(title="Stub Tool", lifespan=lifespan)
app.state.execution_requests = 0
app.state.lookup_requests = 0
app.state.held_references = {}
app.state.scripts = {}


class DemoInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    reference: str = Field(min_length=1)


class Invocation(BaseModel):
    tool: str = Field(min_length=1)
    input: DemoInput


ScriptStep = Literal["unavailable", "timeout", "reject", "commit_timeout", "commit_unavailable", "success"]


@dataclass
class Script:
    steps: deque
    attempts: list = field(default_factory=list)
    release: Event = field(default_factory=Event)


@app.middleware("http")
async def count_tool_requests(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/invoke":
        app.state.execution_requests += 1
    if request.method == "GET" and request.url.path.startswith("/operations/"):
        app.state.lookup_requests += 1
    return await call_next(request)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/invoke")
async def invoke(invocation: Invocation, operation_id: str = Header(alias="X-Operation-ID")):
    reference = invocation.input.reference
    script = app.state.scripts.get(reference)
    step = "success"
    if script is not None:
        script.attempts.append({
            "operation_id": operation_id, "received_at": monotonic(), "lookups": app.state.lookup_requests,
        })
        if script.steps:
            step = script.steps.popleft()
        if step == "timeout":
            await script.release.wait()
        if step in {"unavailable", "timeout"}:
            return stub_error(503, "unavailable", "Scripted failure before execution.", not_applied=True)
        if step == "reject":
            return stub_error(400, "rejected", "Scripted tool rejection.")

    hold = app.state.held_references.get(reference)
    if hold is not None:
        await hold.wait()
    result = await run_in_threadpool(apply_operation, invocation, operation_id)
    if result is None:
        return stub_error(409, "operation_conflict", "The operation ID belongs to a different invocation.")
    if step == "commit_timeout":
        await script.release.wait()
    if step == "commit_unavailable":
        return stub_error(503, "unavailable", "Scripted failure after execution.")
    return JSONResponse(result["execution_body"], status_code=result["execution_status"])


def apply_operation(invocation, operation_id):
    canonical_input = json.dumps(invocation.input.model_dump(), sort_keys=True, separators=(",", ":"))
    result = {"reference": invocation.input.reference, "status": "applied"}
    with connect_db() as connection:
        # Inserting the record is the simulated effect and stores its exact result atomically.
        committed = connection.execute(
            """
            INSERT INTO stub_operations
                (operation_id, tool_name, canonical_input, execution_status, execution_body)
            VALUES (%s, %s, %s, 200, %s)
            ON CONFLICT (operation_id) DO NOTHING
            RETURNING tool_name, canonical_input, execution_status, execution_body
            """,
            (operation_id, invocation.tool, canonical_input, Jsonb(result)),
        ).fetchone()
        if committed is None:
            committed = connection.execute(
                """
                SELECT tool_name, canonical_input, execution_status, execution_body
                FROM stub_operations WHERE operation_id = %s
                """,
                (operation_id,),
            ).fetchone()
    if committed["tool_name"] == invocation.tool and committed["canonical_input"] == canonical_input:
        return committed
    return None


def stub_error(status, code, message, *, not_applied=False):
    headers = {"X-Operation-Not-Applied": "true"} if not_applied else None
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


@app.get("/operations/{operation_id}")
def operation_result(operation_id: str):
    with connect_db() as connection:
        result = connection.execute(
            "SELECT execution_status, execution_body FROM stub_operations WHERE operation_id = %s",
            (operation_id,),
        ).fetchone()
    if result is None:
        return stub_error(404, "result_not_found", "No committed result is visible.")
    return {"operation_id": operation_id, "status": "committed", **result}


@app.put("/_test/scripts/{reference}", status_code=204)
async def install_script(reference: str, steps: list[ScriptStep]):
    previous = app.state.scripts.pop(reference, None)
    if previous is not None:
        previous.release.set()
    app.state.scripts[reference] = Script(deque(steps))


@app.get("/_test/scripts/{reference}")
async def script_attempts(reference: str):
    return app.state.scripts[reference].attempts


@app.delete("/_test/scripts/{reference}", status_code=204)
async def remove_script(reference: str):
    script = app.state.scripts.pop(reference, None)
    if script is not None:
        script.release.set()


@app.get("/_test/request-count")
async def request_count():
    return {"requests": app.state.execution_requests, "lookups": app.state.lookup_requests}


@app.put("/_test/held-references/{reference}", status_code=204)
async def hold_reference(reference: str):
    app.state.held_references.setdefault(reference, Event())


@app.delete("/_test/held-references/{reference}", status_code=204)
async def release_reference(reference: str):
    hold = app.state.held_references.pop(reference, None)
    if hold is not None:
        hold.set()
