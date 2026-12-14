import json
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from starlette.concurrency import run_in_threadpool


request_timings = ContextVar("request_timings", default=None)


def record_timing(name, started):
    timings = request_timings.get()
    if timings is not None:
        timings[name] = timings.get(name, 0) + latency_ms(started)
        timings[f"{name}_count"] = timings.get(f"{name}_count", 0) + 1


async def run_gateway_work(fn, *args, **kwargs):
    started = monotonic()

    def run():
        record_timing("worker_queue_ms", started)
        return fn(*args, **kwargs)

    return await run_in_threadpool(run)


def emit(event, **fields):
    record = {"event": event, "timestamp": datetime.now(UTC).isoformat(), **fields}
    print(json.dumps(record, separators=(",", ":")), flush=True)


def latency_ms(started):
    return round((monotonic() - started) * 1000, 3)


async def http_request(request, call_next, service):
    forwarded = request.headers.get("X-Request-ID", "") if service == "stub" else ""
    request.state.request_id = forwarded if re.fullmatch(r"[0-9a-f]{32}", forwarded) else uuid4().hex
    started = getattr(request.state, "ingress_started", monotonic())
    status = 500
    timings = {
        "ingress_queue_ms": getattr(request.state, "ingress_queue_ms", 0),
    } if service == "gateway" else None
    token = request_timings.set(timings)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        status = response.status_code
        return response
    finally:
        request_timings.reset(token)
        route = request.scope.get("route")
        emit(
            "http_request", service=service, request_id=request.state.request_id, method=request.method,
            route=route.path if route else "unmatched", status=status, latency_ms=latency_ms(started),
            tool=getattr(request.state, "tool_name", request.path_params.get("tool_name")),
            **({name: round(value, 3) for name, value in timings.items()} if timings else {}),
            **({"ingress_rejected": True} if getattr(request.state, "ingress_rejected", False) else {}),
        )
