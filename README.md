# Agent Tool Gateway

A FastAPI gateway backed by Postgres, with five named demo tools served by one shared HTTP stub. The demo covers the registry, policy, idempotency, retries, crash recovery, checkpointed auditing, concurrency, filters, and human approval for destructive calls. The [design note](docs/DESIGN.md#what-ive-proven) maps these behaviors to passing tests.

| File | Contents |
| --- | --- |
| [Build specification](brief/2-build-spec.md) | Feature list and acceptance checks |
| [Design](docs/DESIGN.md) | Implemented decisions and test evidence |
| [API](docs/API.md) | Call, approval, audit, and tool contracts |
| [AI log](docs/AI-LOG.md) | Decisions, changes, and verification history |

## How to run

From this directory with Docker Desktop running, start FastAPI, Postgres, and the shared HTTP stub service:

```sh
docker compose up --build --wait
```

The gateway is available at `http://localhost:8000/health`. It returns `200` when Postgres answers and `503` when the database check fails. Compose accepts environment overrides from the shell or a local `.env` file. `GATEWAY_PORT` defaults to `8000`, and `RATE_LIMIT_PER_MINUTE` defaults to `10`. Tool retries use `TOOL_TIMEOUT_SECONDS` (default `2`), `TOOL_MAX_ATTEMPTS` including the first attempt (default `3`), and `TOOL_RETRY_BASE_SECONDS` (default `0.2`). The backoff doubles up to five seconds.

## How to test

With the stack running, execute the full integration suite:

```sh
docker compose exec -T gateway python -m unittest discover -s tests
```

The smoke tests check gateway health, call all five named stubs, and verify request ID and tool latency logging. The tool-call tests use the default quota and retry settings. They cover registration, schema and permission denials, concurrent admission, quota persistence across a gateway restart, idempotent replays and conflicts, and scripted retry and timeout outcomes.

To run the suite against a fresh Postgres volume, create a separate Compose project. Its generated name and automatically assigned host port let it run alongside the demo stack.

```powershell
$testProject = 'gateway-check-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
$originalGatewayPort = $env:GATEWAY_PORT
try {
    $env:GATEWAY_PORT = '0'
    docker compose -p $testProject up --build --wait
    if ($LASTEXITCODE -ne 0) { throw 'The test stack did not start.' }
    docker compose -p $testProject exec -T gateway python -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw 'The integration suite failed.' }
} finally {
    docker compose -p $testProject down --volumes
    $env:GATEWAY_PORT = $originalGatewayPort
}
```

The handoff run passed all 42 tests on a fresh Postgres volume. After the suite, `GET /audit/verify` returned `{"status":"ok"}`.

## Demo calls

Compose seeds `slow`, `flaky`, `personal-data`, `hostile`, and `destructive` and grants `agent-demo` permission to call them. All five run in the same `stub` service. The existing `demo` tool is also available.

From PowerShell, with Compose running:

```powershell
$gateway = 'http://localhost:8000'

function Invoke-DemoTool($Name, $Payload) {
    $headers = @{
        'X-Agent-ID' = 'agent-demo'
        'Idempotency-Key' = [guid]::NewGuid().ToString('N')
    }
    Invoke-RestMethod -Uri "$gateway/tools/$Name/calls" -Method Post -Headers $headers `
        -ContentType 'application/json' -Body ($Payload | ConvertTo-Json -Depth 10 -Compress)
}

Invoke-DemoTool slow @{ reference = 'slow-demo'; delay_seconds = 0.25 }
Invoke-DemoTool flaky @{ reference = 'flaky-demo'; failure_rate = 0 }
Invoke-DemoTool personal-data @{ reference = 'contact-demo' }
Invoke-DemoTool hostile @{ url = 'https://8.8.8.8/example'; mode = 'safe' }

$pending = Invoke-DemoTool destructive @{ reference = 'record-demo' }
Invoke-RestMethod -Uri "$gateway/approvals/$($pending.operation_id)" -Method Post `
    -Headers @{ 'X-Agent-ID' = 'approver-demo' } -ContentType 'application/json' -Body '{"decision":"approve"}'
```

Omit `delay_seconds` to demonstrate variable latency from one to ten seconds. With the default two-second deadline, a slow call can time out. Omit `failure_rate` for a 30% failure probability per unscripted attempt, or set it to `1` to force transient failures. For `hostile`, use `injection`, `oversized`, or `wrong_shape` to exercise output blocking. The hostile stub processes the URL as fixture data and makes no outbound fetch. The destructive call returns `pending_approval` before the separately seeded approver authorizes a simulated deletion.

See [API.md](docs/API.md#tool-contract) for the tool contract and test controls. To view JSON request and tool-attempt records, run `docker compose logs --no-log-prefix gateway stub`.

## Decisions and trade-offs

- Tool permissions and approver membership are separate Postgres records. The local demo uses `X-Agent-ID` for the caller and the separately seeded `approver-demo` identity.
- Postgres keeps the admission window, operation ownership, attempt count, and terminal result durable. The gateway reuses the operation ID across attempts and checks for a committed stub result before resending after a crash. An interrupted tool without replay guarantees can end in `outcome_unknown`.
- Postgres advisory locks release execution slots on session loss. The gateway rejects excess attempts immediately with `503 tool_busy` and admits one shared breaker probe after cooldown.
- Audit events store input shape and filter decisions. Terminal results and their audit records commit together. The URL guard checks supplied URL values and DNS answers, and tools that fetch URLs remain responsible for their connection and redirect checks.

## What I cut and why

- **Feature 9, asynchronous calls and webhooks.** The demo uses synchronous execution and durable approval state. It leaves a general background queue and signed, retried webhook delivery for later.
- **Feature 11, tool credentials.** The demo tools use fake data and require no secrets. Encrypted storage, credential injection, and rotation were deferred.
- **Feature 13, sustained performance.** I prioritized feature verification and measured the audit verifier separately. The sustained gateway benchmark is deferred.

## Performance status

The functional suite checks a 50-request burst against the rolling quota and a 20-request burst against a five-slot cap. JSON logs expose gateway request duration and upstream attempt duration for diagnosis. These checks exercise admission and timing instrumentation.

For Feature 12, I timed the `GET /audit/verify` response from inside the gateway container against 100,000 and 1,000,000 synthetic events in separate isolated local Compose databases. Each run started with an empty verified checkpoint. Each measurement includes the HTTP request and any checkpoint write. “Cold” refers to the checkpoint state.

| Verification | Observed latency |
| --- | --- |
| Initial scan of 100,000 events | 4,942.00 ms |
| Ten repeats with no new events | 38.41 ms median, 37.08–43.27 ms range |
| First check after appending 100 events | 72.88 ms |
| Initial scan of 1,000,000 events | 48,960.59 ms |
| Ten repeats at 1,000,000 events with no new events | 39.21 ms median, 37.51–42.59 ms range |

The Feature 13 benchmark remains unmeasured. Its targets are 200 calls per second for five minutes and less than 50 ms of gateway-added p95 latency, with zero errors and flat memory use. The functional suite's elapsed time represents a mix of test setup, intentional failures, delays, and restarts. Sustained throughput, gateway-added latency percentiles, and memory trends require a separate load run.

## What I'd do before production

- Replace the demo identity header with verified caller identity and enforce authorization for approval and tool-registration APIs. Restrict or remove the stub test controls from deployed images.
- Use managed secrets for tool credentials and support audited rotation. Restrict outbound network access and enforce destination pinning and redirect revalidation in tools that fetch URLs.
- Anchor audit checkpoints outside the writable database, restrict audit-list access, set a retention policy, and exercise database backups and restore procedures.
- Benchmark against a fast upstream with all controls enabled. Measure throughput, gateway-added p95 latency, errors, and memory. Profile Postgres connections and audit-head lock contention under load.
