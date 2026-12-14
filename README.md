# Agent Tool Gateway

A FastAPI gateway backed by Postgres, with five named demo tools served by one shared HTTP stub. The demo covers the registry, policy, idempotency, retries, crash recovery, checkpointed auditing, concurrency, filters, durable background calls, signed webhooks, and human approval for destructive calls. The [design note](docs/DESIGN.md#what-ive-proven) maps these behaviors to passing tests.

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
- Tool credentials are encrypted in Postgres and pinned when execution begins. Configure `TOOL_CREDENTIAL_ENCRYPTION_KEY` and use the seeded `credential-admin-demo` identity for rotation. See [the credential API](docs/API.md#set-or-rotate-a-tool-credential).
- Postgres keeps the admission window, operation ownership, attempt count, and terminal result durable. The gateway reuses the operation ID across attempts and checks for a committed stub result before resending after a crash. An interrupted tool without replay guarantees can end in `outcome_unknown`.
- Postgres advisory locks release execution slots on session loss. The gateway rejects excess attempts immediately with `503 tool_busy` and admits one shared breaker probe after cooldown.
- Each gateway allows 32 active HTTP requests and 64 waiting by default. The queue uses a two-second deadline and returns `503 gateway_busy` if admission fails. Compose caps each gateway and stub database pool at 40 and 16 sessions respectively, with a 0.5-second acquisition deadline. The limits are configurable with `GATEWAY_MAX_IN_FLIGHT`, `GATEWAY_MAX_QUEUED`, `GATEWAY_QUEUE_TIMEOUT_SECONDS`, `GATEWAY_DB_POOL_MAX_CONNECTIONS`, `STUB_DB_POOL_MAX_CONNECTIONS`, and `DB_ACQUIRE_TIMEOUT_SECONDS`. A lease keeps the same Postgres session until the operation or delivery finishes. Pool reset clears advisory locks before reuse.
- Audit events store input shape and filter decisions. A tool can opt in to approved path-value matches in its terminal input snapshot, which is redacted at admission. Denials and replays stay shape-only. Terminal results and their audit records commit together. The URL guard checks supplied URL values and DNS answers, and tools that fetch URLs remain responsible for their connection and redirect checks.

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

### Feature 13 sustained load

**Status — measured, target unmet.**

The Go load driver ran in a separate container on an isolated Compose network with a fresh Postgres volume. It sent 60,000 calls at 200 per second for five minutes, rotated through 2,400 individually authorized agents, and used a unique idempotency key for every call. The fast stub had no injected delay and stored simulated actions in Postgres. The benchmark kept schema validation, all five filter groups, credential lookup, authorization, quotas, idempotency, concurrency limits, the circuit breaker, retries, and terminal audit writes active. It used a synchronous read tool, so calls took the normal path through the approval policy without waiting for a human decision. Docker Desktop reported 28 CPUs and 31.17 GiB of memory.

Gateway-added latency is calculated per request by joining the gateway and stub HTTP logs on request ID and subtracting the stub's measured handler time from the gateway's measured handler time. The difference includes transport between the gateway and stub. Memory is container usage reported by Docker, sampled about every 15 seconds.

| Feature 13 metric | Observed |
| --- | --- |
| Offered traffic | 60,000 requests written to sockets over 300 seconds, 12,000 per minute |
| Achieved successful throughput | 0 calls/sec during the window and after the drain |
| Caller errors | 60,000 timeouts at the 15-second client deadline, zero HTTP responses received |
| Gateway-added p95 under load | Unavailable because no call succeeded |
| Gateway-added p95 in sequential preflight | 130.599 ms across 20 successful calls. The measured stub p95 was 36.177 ms. |

| Time relative to load start | Gateway MiB | Postgres MiB | Stub MiB |
| --- | ---: | ---: | ---: |
| Before load | 53.75 | 36.78 | 46.25 |
| 7 s | 146.40 | 111.10 | 45.90 |
| 64 s | 578.90 | 169.80 | 44.92 |
| 121 s | 1,047.55 | 228.10 | 57.04 |
| 178 s | 1,624.06 | 231.20 | 47.19 |
| 235 s | 2,260.99 | 234.60 | 46.31 |
| 306 s, during drain | 2,929.66 | 238.20 | 47.11 |
| 321 s, after drain | 2,944.00 | 234.10 | 46.77 |

The first visible bottleneck was a gateway request backlog. Client deadlines began expiring at 15 seconds, and the first gateway HTTP completion appeared about 21 seconds after load started. About 3,000 requests were outstanding by 30 seconds. Postgres first logged a connection-limit rejection at 108.5 seconds and logged 24,945 such rejections through the capture. Gateway memory kept rising, reaching 2,825.22 MiB within the five-minute window. The stack missed the throughput, latency, zero-error, and flat-memory targets.

### Feature 13 overload follow-up

The baseline ramp offered 25, 75, 150, 200, and 300 calls/sec for eight seconds per step in one isolated Compose project. All 6,000 requests were written to sockets. The ramp reproduced overload before the limits were applied. Fourteen calls succeeded, 104 returned HTTP 503, and 5,882 reached the client deadline. Postgres logged 3,935 connection rejections.

| Baseline ramp phase | p95 | Observations |
| --- | ---: | ---: |
| Cumulative worker queue per logged request | 46,111.35 ms | 855 |
| Cumulative Postgres connection acquisition per logged request | 111.95 ms | 855 |
| Audit-head acquisition query including round trip | 180.88 ms | 99 |
| Audit-head lock wait from Postgres logs | 108.17 ms | 47 |

The request timings cover captured gateway records, including requests logged during drain. The audit-head lock-wait percentile uses actual Postgres waits logged at a 5 ms threshold, so it describes the contended sample.

After applying the limits, all 52 Compose tests passed. The five-minute rerun used a fresh isolated Compose project and the same fast stub, 2,400 authorized agents, 60,000 unique keys, and all normal checks. The driver wrote all 60,000 requests within the 300-second window.

| Bounded five-minute benchmark | Observed |
| --- | --- |
| Successful throughput | 2,600 successes in the five-minute window (8.67/sec), 2,654 after drain |
| Caller errors | 57,323 `gateway_busy`, 21 `tool_busy`, 2 transport errors, 0 client timeouts |
| Gateway-added p95 | 5,692.70 ms across 2,518 successful calls matched to a single measured stub attempt |
| Gateway queue p95 | 2,155.48 ms at ingress across 59,971 logs, 904.70 ms cumulative in the gateway worker pool across 2,673 logs |
| Postgres acquisition p95 | 0.165 ms cumulative across 2,673 requests, 39 sampled client sessions at peak, 0 connection-limit rejections |
| Audit-head acquisition p95 | 29.60 ms including round trip across 2,673 requests |
| Audit-head lock wait p95 | 48.93 ms across 471 acquisitions logged by Postgres at the 5 ms threshold |

| Time relative to load start | Gateway MiB | Postgres MiB | Stub MiB |
| --- | ---: | ---: | ---: |
| Before load | 54.77 | 54.02 | 48.20 |
| 64 s | 62.81 | 139.10 | 49.75 |
| 121 s | 63.09 | 142.30 | 61.57 |
| 178 s | 72.39 | 145.40 | 50.31 |
| 234 s | 76.91 | 148.00 | 61.04 |
| 291 s | 63.25 | 150.40 | 61.09 |
| 306 s, after drain | 62.96 | 152.90 | 48.98 |

Gateway memory peaked at 79.52 MiB under load. Ingress handled most failures by returning 503, and timer scheduling under load pushed some observed waits past the configured deadline. The audit chain verified after drain, and all 2,675 admitted operations had terminal results. Feature 13 remains measured with the throughput, latency, and zero-error targets unmet.

## What I'd do before production

- Replace the demo identity header with verified caller identity and enforce authorization for approval and tool-registration APIs. Restrict or remove the stub test controls from deployed images.
- Manage the credential encryption key in a production secret manager and plan key rotation. Restrict outbound network access and enforce destination pinning and redirect revalidation in tools that fetch URLs.
- Anchor audit checkpoints outside the writable database, restrict audit-list access, set a retention policy, and exercise database backups and restore procedures.
- Profile the gateway request backlog and Postgres connection usage, then repeat the sustained benchmark with all controls enabled.
