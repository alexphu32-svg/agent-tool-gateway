import json
import re
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4


def emit(event, **fields):
    record = {"event": event, "timestamp": datetime.now(UTC).isoformat(), **fields}
    print(json.dumps(record, separators=(",", ":")), flush=True)


def latency_ms(started):
    return round((monotonic() - started) * 1000, 3)


async def http_request(request, call_next, service):
    forwarded = request.headers.get("X-Request-ID", "") if service == "stub" else ""
    request.state.request_id = forwarded if re.fullmatch(r"[0-9a-f]{32}", forwarded) else uuid4().hex
    started = monotonic()
    status = 500
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        emit(
            "http_request", service=service, request_id=request.state.request_id, method=request.method,
            route=route.path if route else "unmatched", status=status, latency_ms=latency_ms(started),
            tool=getattr(request.state, "tool_name", request.path_params.get("tool_name")),
        )
