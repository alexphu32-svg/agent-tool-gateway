from asyncio import Event
from typing import Literal

from fastapi import FastAPI, Header, Request
from pydantic import BaseModel, Field


app = FastAPI(title="Stub Tool")
app.state.execution_requests = 0
app.state.held_references = {}


class DemoInput(BaseModel):
    reference: str = Field(min_length=1)


class Invocation(BaseModel):
    tool: Literal["demo"]
    input: DemoInput


@app.middleware("http")
async def count_execution_requests(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/invoke":
        app.state.execution_requests += 1
    return await call_next(request)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/invoke")
async def invoke(invocation: Invocation, operation_id: str = Header(alias="X-Operation-ID")):
    hold = app.state.held_references.get(invocation.input.reference)
    if hold is not None:
        await hold.wait()
    return {"reference": invocation.input.reference, "status": "applied"}


@app.get("/_test/request-count")
async def request_count():
    return {"requests": app.state.execution_requests}


@app.put("/_test/held-references/{reference}", status_code=204)
async def hold_reference(reference: str):
    app.state.held_references.setdefault(reference, Event())


@app.delete("/_test/held-references/{reference}", status_code=204)
async def release_reference(reference: str):
    hold = app.state.held_references.pop(reference, None)
    if hold is not None:
        hold.set()
