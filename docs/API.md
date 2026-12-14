# API specification

The gateway supports synchronous tool calls, durable background calls, approvals, and audit verification. On startup, it seeds `demo`, `slow`, `flaky`, `personal-data`, `hostile`, and `destructive`, grants `agent-demo` permission to call them, and seeds `approver-demo` as an approver. Postgres stores agent-scoped keys, dispatch intent, and terminal responses. The gateway resumes background work and pending webhook deliveries after restart.

## Gateway API

Base URL for local Compose: `http://localhost:8000`. Request and response bodies use JSON.

| Header | Where | Meaning |
| --- | --- | --- |
| `X-Agent-ID` | Required on tool calls, background polling, approval decisions, and credential rotation | Local interview identity by header. Caller permissions, approval membership, and credential administration are stored separately. |
| `Idempotency-Key` | Required on tool calls | A nonempty, case-sensitive key unique to the agent's logical call. Generate a new key for a new operation. |
| `X-Webhook-URL` | Optional on background submissions | Destination for a signed terminal-result notification. |
| `Content-Type: application/json` | JSON requests | Use for registration and execution requests. |
| `X-Request-ID` | Gateway responses | Gateway-generated ID for the HTTP request. Replays get a new request ID while sharing the original operation ID. |
| `Retry-After` | Rate-limit responses | Seconds until capacity is expected to be available, rounded up. |

### Health

```http
GET /health HTTP/1.1
Host: localhost:8000
```

Postgres responding returns `200 {"status":"ok"}`. A failed database check returns `503 {"status":"unavailable"}`.

### Register and list tools

Register and list tools in Postgres. Registration accepts a nonempty name that fits in one URL path segment, an absolute HTTP or HTTPS execution URL, and a Draft 2020-12 JSON Schema for input. An optional positive integer `concurrency_limit` overrides the gateway default for that tool. An optional `filters` object configures that tool's input and output checks. The optional `risk_level` is `read`, `write`, or `destructive` and defaults to `read` when omitted. Calls to newly registered tools require a separate stored permission. The `demo` tool and its `agent-demo` permission are available after startup.

```http
POST /tools HTTP/1.1
Host: localhost:8000
Content-Type: application/json

{"name":"apply-reference","url":"http://stub:8000/invoke","input_schema":{"type":"object","properties":{"reference":{"type":"string","minLength":1}},"required":["reference"],"additionalProperties":false}}
```

A successful registration returns `201` and the registered object. Invalid registration returns `422 invalid_registration`. A duplicate name returns `409 tool_already_registered`. An unavailable registry returns `503 service_unavailable`.

```http
GET /tools HTTP/1.1
Host: localhost:8000
```

Returns `200` with a `tools` array of registered objects. An empty registry returns `{"tools":[]}`.

Registration can include an optional `audit_input_allowlist`. It maps exact input paths to explicitly approved JSON scalar values. For example, `{"audit_input_allowlist":{"/action":["preview"],"/options/format":["summary"],"/items/0/enabled":[true]}}` permits those specific values at those paths. Paths start with `/` and use slash-separated keys or zero-based array indices. Segments use letters, digits, dots, underscores, and hyphens. Approvals apply to individual values and require an exact type match. The policy is accepted at registration and omitted from registry responses.

### Set or rotate a tool credential

`PUT /tools/{tool_name}/credential` accepts a JSON object with a `credential` field containing a bearer token up to 4096 characters. It returns `200` with only the tool name and the new version, for example `{"tool_name":"demo","version":1}`. The first successful request creates version 1. Each subsequent successful request creates the next version. Compose seeds `credential-admin-demo` in the credential administrator role. Call permission or approval membership alone does not confer that role.

Set `TOOL_CREDENTIAL_ENCRYPTION_KEY` to a padded URL-safe Base64 encoding of 32 random bytes before configuring credentials. All gateway instances sharing the database need the same key, including after restart. Postgres stores AES-256-GCM ciphertext and its nonce. Tool credentials can rotate independently of the encryption key. Keep old versions available while interrupted operations may still need them.

An operation pins the latest committed version at its first permitted execution attempt. Retries and replay-safe recovery use that version, including for the recovery lookup. A tool with no credential at that point receives no bearer header for that operation. The gateway sends the token in `Authorization: Bearer …` only to the execution or recovery endpoint and blocks JSON results that echo the pinned token. Use HTTPS for credential-bearing requests outside the local Compose demo. The rotation event stores only tool, actor, request ID, and version metadata.

Rotation returns `403 forbidden` for callers outside the admin role, `404 tool_not_found` for unknown tools, `422 invalid_credential` for malformed bodies or tokens, and `503 credential_unavailable` when the key is missing or invalid. A database failure returns `503 service_unavailable`.

### Run a tool

```http
POST /tools/demo/calls HTTP/1.1
Host: localhost:8000
Content-Type: application/json
X-Agent-ID: agent-demo
Idempotency-Key: demo-call-001

{"reference":"example-123"}
```

A successful call returns `200`.

```json
{"operation_id":"op_7f03","status":"succeeded","result":{"reference":"example-123","status":"applied"}}
```

Before looking up the tool, the gateway limits call bodies to 64 KiB (65,536 raw bytes) and parsed JSON to 32 levels of container nesting. The root container has depth one. Both limits apply to new calls and replays. A tool can specify stricter input limits for new calls.

New calls require a stored permission. The gateway admits up to ten new operations per rolling 60 seconds for each agent/tool pair by default. Admissions survive a gateway restart. A `429 rate_limited` response includes `Retry-After`, sends no request to the stub, and leaves the key available for a later submission.

For a valid, authorized request, the first accepted call binds the agent's key to the tool, canonical JSON input, execution mode, callback URL, and one stable operation ID. JSON object key order and formatting do not change input identity. Reusing the key with different call details returns `409 idempotency_conflict` after permission is checked. An authorized matching replay uses the original admission even at full quota and skips current tool schema checks, input filters, and DNS resolution. It waits for the original result or returns the stored HTTP status and body if the call finished. A wait that times out returns `503 service_unavailable`. Resend the same call details to check again. The gateway performs recovery at startup, and matching replays use its stored result.

A pre-admission denial has no operation ID. A terminal failure of an accepted call carries its operation ID and `status: "failed"`.

```json
{"error":{"code":"schema_invalid","message":"reference must be a string","field":"/reference"}}
```

```json
{"operation_id":"op_7f03","status":"failed","error":{"code":"outcome_unknown","message":"The tool may have committed. This operation will not be replayed automatically."}}
```

| HTTP status | Error code | When returned |
| --- | --- | --- |
| 400 | `invalid_request` | A required header is missing or the JSON is malformed. |
| 403 | `forbidden`, `input_blocked` | The agent lacks permission, or an enabled input filter blocks the request or fails closed. |
| 404 | `tool_not_found` | No tool is registered under that name. |
| 409 | `idempotency_conflict` | The agent's key is already bound to a different tool or input. |
| 413 | `input_too_large` | Input exceeds a gateway or applicable per-tool byte or nesting limit. |
| 422 | `schema_invalid`, `tool_rejected` | Input fails its schema, with the offending field in `error.field`, or the tool returns a permanent 4xx and the accepted call fails without a retry. |
| 429 | `rate_limited` | An agent/tool pair already admitted ten new calls in the past 60 seconds. |
| 503 | `gateway_busy`, `tool_busy`, `circuit_open`, `credential_unavailable`, `service_unavailable` | The gateway ingress queue is full or timed out, the tool has no free execution slot, the circuit is cooling down or probing, the required credential cannot be decrypted, or the gateway cannot complete admission. |
| 502 | `retries_exhausted`, `outcome_unknown`, `output_blocked` | The retry budget ends after a confirmed non-timeout failure, an attempt may have applied an effect that the gateway could not verify, or an output check blocks the result. |
| 504 | `tool_timeout` | The attempt budget ends on a timeout and the gateway knows no request applied an effect. |

Every execution attempt has a deadline and uses the same operation ID. The delay before the first retry is `TOOL_RETRY_BASE_SECONDS` and doubles on each retry up to five seconds. `TOOL_MAX_ATTEMPTS` includes the initial attempt. The gateway retries failures before a connection is established and retries ambiguous failures only for the configured stub at `STUB_URL/invoke`. Tool `4xx` ends execution attempts immediately. `outcome_unknown` means an effect may exist. A new key creates a separate operation.

HTTP ingress allows 32 active requests and 64 waiting requests per gateway process by default. Set `GATEWAY_MAX_IN_FLIGHT`, `GATEWAY_MAX_QUEUED`, and `GATEWAY_QUEUE_TIMEOUT_SECONDS` to configure it. The default queue deadline is two seconds. A `503 gateway_busy` is logged before database admission, so it creates no call record, audit row, or tool request.

Every execution attempt, including retries and recovery resends, acquires a slot for its tool. The gateway returns `503 tool_busy` at tool capacity. The default cap is `TOOL_CONCURRENCY_LIMIT` (20). An operation or webhook delivery holds its database lease for its full advisory-lock lifetime. Returning a lease clears its session locks before reuse. A crashed process loses the connections and Postgres releases their locks. The read-only result lookup uses no execution slot.

The breaker opens after `TOOL_BREAKER_FAILURE_THRESHOLD` consecutive unhealthy outcomes (10 by default) and waits `TOOL_BREAKER_COOLDOWN_SECONDS` (10 seconds by default). Transport failures, timeouts, tool `5xx`, and unusable responses count as unhealthy. A usable success or tool `4xx` resets the failure count. After cooldown, one execution attempt probes the tool across all gateway instances. A healthy probe closes the circuit, and an unhealthy probe starts a new cooldown. The gateway returns `503 circuit_open` to competing attempts during the probe.

Blocked attempts consume zero execution attempts. A cap or breaker rejection after admission is stored under the original key. If an earlier attempt may have committed, the gateway uses a known committed result or stores `outcome_unknown`.

Healthy closed-circuit calls with a zero failure count leave the breaker row untouched. Failure increments and state transitions are conditional on the reservation's generation and are atomic. The half-open probe holds its advisory lease through the transition commit. If an execution-control query times out before dispatch, the gateway stores `503 service_unavailable`. A timeout while recording an outcome releases the advisory slots and preserves a known tool response. The gateway stops retries when it cannot persist a breaker update.

### Submit and poll a background call

```http
POST /tools/demo/calls?background=true HTTP/1.1
Host: localhost:8000
Content-Type: application/json
X-Agent-ID: agent-demo
Idempotency-Key: background-001
X-Webhook-URL: https://receiver.example.com/result

{"reference":"example-123"}
```

The gateway commits the call before returning `202 {"operation_id":"op_7f03","status":"queued"}`. Background calls use the same admission, filters, attempt budget, and execution locks as synchronous calls. A destructive call starts in `pending_approval`, and valid approval queues it. Background mode and the webhook URL are part of the idempotency binding. To retry a submission, use the same key, input, mode, and callback URL.

```http
GET /calls/op_7f03 HTTP/1.1
Host: localhost:8000
X-Agent-ID: agent-demo
```

Only the submitting agent can poll. An unknown operation, an operation belonging to a different agent, or a synchronous operation returns `404 call_not_found`. Incomplete work returns `202` with `queued`, `running`, or `pending_approval`. The approval state also includes its deadline. A terminal poll returns `200` with the stored result or error, the operation ID, and `http_status` for the original outcome. Polling works whether or not a webhook was requested.

### Receive a signed webhook

`X-Webhook-URL` is optional and requires `background=true`. The gateway applies the URL guard both at submission and before delivery. It connects directly to a validated public IP with the original HTTP authority and TLS identity. Redirects are treated as failed responses.

The terminal result and its outbox row commit together. The callback receives a JSON body with `delivery_id`, `operation_id`, `http_status`, and `outcome`, which contains the stored result or error. The gateway sends the following headers:

| Header | Value |
| --- | --- |
| `X-Webhook-Delivery-ID` | The stable delivery ID, also present in the body. |
| `X-Webhook-Signature` | `sha256=` followed by the hexadecimal HMAC-SHA256 signature. |

Verify the signature with `WEBHOOK_SIGNING_SECRET` over the delivery ID encoded as UTF-8, one literal `.` byte, then the exact HTTP body bytes. Compare with a constant-time equality check, then use the delivery ID to deduplicate. Compose provides a local demo key. Set a private key for a deployed receiver.

A `2xx` response acknowledges delivery. Connection failures, non-`2xx` responses, and destinations blocked at delivery time are retried with durable exponential backoff. `WEBHOOK_RETRY_BASE_SECONDS` defaults to one second and `WEBHOOK_RETRY_MAX_SECONDS` defaults to 60 seconds. A restart can cause redelivery if the receiver got a callback before the gateway stored its acknowledgment. The callback body and delivery ID stay the same, and a webhook retry leaves the tool outcome intact.

### Approve or reject a destructive call

A permitted call to a `destructive` tool uses the caller's existing admission and returns `202` with the operation ID, `status: "pending_approval"`, and `expires_at`. The approval window is `APPROVAL_TTL_SECONDS` (default `300`). Retrying the same key and input returns the pending state or the stored terminal response. A pending approval remains pending across gateway restarts.

```http
POST /approvals/op_7f03 HTTP/1.1
Host: localhost:8000
Content-Type: application/json
X-Agent-ID: approver-demo

{"decision":"approve"}
```

Use `approve` or `reject`. Only stored approvers can decide, and a caller cannot decide their own request even if they are an approver. An approval resumes the original call through its stored input filters and normal execution controls. The approval request returns the terminal result for a synchronous call or `202 queued` for a background call. Concurrent decisions share a Postgres row lock, and a second decision receives `409 approval_decided`.

| HTTP status | Error code | When returned |
| --- | --- | --- |
| 403 | `self_approval` | The requester tries to decide their own approval. |
| 403 | `approver_required` | The decision maker is outside the stored approver list. |
| 403 | `approval_rejected` | The approver rejects the operation. The gateway stores this terminal response. |
| 404 | `approval_not_found` | The operation has no approval record. |
| 410 | `approval_expired` | The approval window ended. The gateway stores this terminal response. |

Expiry is processed by the gateway at startup, during a periodic sweep, and when a decision or replay encounters an elapsed deadline. The gateway audits approval requests, decisions, expiry, and denied decision attempts. Rejection and expiry record a terminal failure with zero execution attempts.

### Configure tool filters

Pass `filters` when registering a tool. Operators can also update the tool's `filters` JSON object in Postgres. Omitted filters are disabled. Unknown filters, malformed options, and invalid output schemas are rejected at registration. The gateway snapshots the policy for each admitted operation, including its retries and recovery. An idempotent replay returns the stored, filtered result. Stored results keep the policy they were processed under.

```json
{
  "url_guard": true,
  "mask_personal_data": true,
  "input_limits": {"max_bytes": 4096, "max_depth": 6},
  "input_injection": true,
  "untrusted_output": {"max_bytes": 8192, "schema": {"type": "object"}}
}
```

| Filter | Behavior |
| --- | --- |
| `url_guard` | Checks HTTP(S) URLs in input text and URL-like fields. It rejects non-web schemes, credentials, internal names, and IP literals or DNS answers that include non-public addresses. DNS failures block the request. |
| `mask_personal_data` | Replaces recognized email addresses and phone numbers with `[EMAIL]` and `[PHONE]` in the result before storage. |
| `input_limits` | Applies tighter raw byte and container nesting budgets for new calls before schema validation. |
| `input_injection` | Blocks recognizable path traversal, shell, and SQL patterns in input text. |
| `untrusted_output` | Bounds the decoded response body, requires JSON matching the configured schema, and blocks recognizable prompt-injection text. |

For new calls, the gateway checks per-tool limits before schema validation, then applies URL and injection checks before admission and dispatch. Authorized matching replays return the original outcome without repeating those checks. Output validation runs before masking, including when recovery retrieves a committed result. Output blocks are terminal with no further execution attempt. An enabled filter that cannot complete blocks the input or output. A blocked retry with an earlier ambiguous attempt keeps `outcome_unknown` and records the filter block.

URL checks examine the supplied input and its DNS answers at validation time. A tool that fetches URLs must pin the validated destination and check every redirect and connection, since the gateway cannot observe the tool's outgoing connections. Text patterns can miss obfuscated attacks and may block legitimate text. Masking covers recognized emails and phone numbers, so tools must handle names and other sensitive values separately. Schema references can resolve within the supplied schema document.

### Verify the audit chain

```http
GET /audit/verify HTTP/1.1
Host: localhost:8000
```

A completed check returns `200` with `{"status":"ok"}` or the first broken record or gap, for example `{"status":"broken","sequence":12,"reason":"hash_mismatch"}` or `{"status":"broken","sequence":12,"reason":"missing_record"}`. Verification uses a consistent Postgres snapshot. It validates new rows from the last verified checkpoint and compares the resulting sequence and hash with the stored append head in that snapshot. A suffix deletion produces a gap against that head. Audit-row updates, deletions, and truncation invalidate the checkpoint in the mutation transaction. After invalidation, verification starts from genesis. A verifier that cannot run returns `503 service_unavailable`.

A Postgres row lock on the chain head serializes appends. Each record hashes its sequence, predecessor hash, and canonical JSON event with SHA-256. The event and updated head commit together.

- The gateway commits one `operation_terminal` event with each operation's terminal result, including results recovered at startup. The event includes the operation ID, agent and tool identifiers, input summary, HTTP status, outcome, admission and event timestamps, and the durable attempt count. Read-only lookups consume zero attempts. Completed operations from before audit was enabled have no backfilled terminal events.
- Each denied call writes a `request_denied` event with its request ID, reason, and original operation ID when applicable. Each matching replay writes a `request_replayed` event with its request ID and the original operation ID, including while it waits for the result. These request events leave the terminal event count unchanged.
- Input summaries record the top-level shape and, for objects or arrays, the field or item count. Denials and replays use that shape-only summary. Requests rejected before parsing have a `null` summary. The audit log omits result bodies, idempotency keys, and free-form error text. A filter block or change adds a `filters` array with its `name`, `action` (`blocked` or `changed`), and machine-readable `reason` to the denial or terminal audit event.
- Terminal events use the redacted input snapshot stored at admission. Without an allowlist or a matching safe value, the snapshot is shape-only. Matching approved scalars appear in `input.values` keyed by their configured paths. Nested containers and unapproved fields are omitted. Sensitive paths and recognizable email, phone, and secret-like literals are rejected when configuring the allowlist. Any match containing a current or retained credential for that tool is omitted at admission. If stored credentials cannot be decrypted, the snapshot stays shape-only. Recovery and policy changes use the saved snapshot, and calls admitted before this feature keep their shape-only summaries.

### List audit events

```http
GET /audit?agent_id=agent-demo&tool_name=demo&from_time=2026-12-14T00:00:00Z&limit=20 HTTP/1.1
Host: localhost:8000
```

Filters are optional and combine with AND. `agent_id` and `tool_name` match the stored event identifiers exactly. `from_time` is inclusive and `to_time` is exclusive. Both accept ISO 8601 timestamps with a timezone. `limit` defaults to 50 and accepts 1–200.

The response is `200` with `events` ordered by sequence. Each row contains `sequence`, `previous_hash`, `event_hash`, and the sanitized `event` object. `snapshot_sequence` is the append head captured for the first page. To continue, pass the opaque `next_cursor` from that response as a query parameter. The cursor retains the filters and original sequence ceiling while new events are appended. The last page returns `next_cursor: null`. Start a new listing to include later events.

If audit history is updated, deleted, or truncated during pagination, the next page returns `409 audit_snapshot_changed`. Start again without a cursor. Invalid cursors, conflicting filters, and changes to a cursor's filters return `422 invalid_audit_query`. Malformed query parameters also return `422`. If the log is unavailable, the gateway returns `503 service_unavailable`.

## Tool contract

All named stubs share the same Compose service and execution URL, `http://stub:8000/invoke`. The `tool` field selects behavior. [README.md](../README.md#demo-calls) has runnable gateway requests.

| Name | Input | Behavior |
| --- | --- | --- |
| `slow` | `reference`, optional `delay_seconds` from 0 to 10 | Waits 1–10 seconds by default, with the default delay derived from the operation ID. Its gateway cap is five. |
| `flaky` | `reference`, optional `failure_rate` from 0 to 1 | Returns a pre-execution `503` on 30% of unscripted attempts by default. The override supports deterministic demonstrations. |
| `personal-data` | `reference` | Returns a fictional name, email, and phone number. The gateway masks the email and phone. |
| `hostile` | `url`, optional `reference` and `mode` | Selects `safe`, `injection`, `oversized`, or `wrong_shape`. Omit `mode` for a selection based on the operation ID. The gateway checks URLs and validates output. The stub never fetches the URL. |
| `destructive` | `reference` | Records a simulated deletion and returns `status: "deleted"` after the gateway approval flow. |

The existing stub test endpoints control named tools by reference. Use `PUT /_test/scripts/{reference}` with an array of steps such as `["unavailable", "success"]`, `PUT /_test/held-references/{reference}` to pause an execution before it applies, and `DELETE` on either route to release it. For `hostile`, its URL is the control key when `reference` is omitted. `GET /_test/request-count` reports execution and lookup totals. These endpoints are on the internal stub service.

### Execute

The gateway sends the operation ID, tool name, and canonical input to the registered execution URL. It uses the same operation ID for every execution attempt and recovery replay. It forwards the gateway request ID as `X-Request-ID` on execution requests and lookups. Startup recovery generates a request ID for each recovered operation. The original client key stays at the gateway.

```http
POST /invoke HTTP/1.1
Host: stub:8000
Content-Type: application/json
X-Operation-ID: op_7f03
X-Request-ID: 226b2cc28833427091c363b31a3054ac

{"tool":"demo","input":{"reference":"example-123"}}
```

```json
{"reference":"example-123","status":"applied"}
```

The example result is returned with `200`. A replay-safe stub serializes execution by operation ID, binds the ID to the tool and input, and commits its simulated action and stored response status and body in one transaction. A repeat with the same tool and input returns that response, including when execution requests overlap. A repeat with a different tool or input returns `409 operation_conflict` without applying an effect. Tool 4xx responses are permanent. Tool 5xx, dropped connections, and timeouts are transient signals and can occur after a commit. The configured stub uses `X-Operation-Not-Applied: true` on a transient response when that attempt ended before applying an effect.

### Look up a committed result

The replay-safe stub exposes a read-only lookup on the same origin. At startup, the gateway looks up interrupted calls by their original operation ID. A committed result completes the call immediately. An explicit `result_not_found` permits a resend with the same ID if a durable attempt remains. A recorded intent consumes an attempt even when the gateway crashes before sending. If a prior attempt may have run and the lookup or remaining budget cannot resolve it, the gateway stores `502 outcome_unknown`. For other tools, dispatch can resume only if the durable record shows zero attempts.

```http
GET /operations/op_7f03 HTTP/1.1
Host: stub:8000
```

```json
{"operation_id":"op_7f03","status":"committed","execution_status":200,"execution_body":{"reference":"example-123","status":"applied"}}
```

A committed result returns `200`. `404 result_not_found` means no committed result is visible at lookup time, including while an earlier attempt may still be running. A lookup never performs the action. At the execution attempt limit, recovery uses a found result and sends no further execution request. If the outcome remains ambiguous, the gateway stores `failed` with `outcome_unknown`.

Stub errors use the same `{"error":{"code":"…","message":"…"}}` envelope without gateway operation state.

### Request logs

Gateway and stub requests emit JSON `http_request` records with a request ID, route template, HTTP status, and `latency_ms`. The gateway emits a JSON `tool_attempt` record for each outbound execution attempt, including retries. It has the request ID, operation ID, tool name, attempt number, upstream HTTP status when available, timeout flag, and attempt latency in milliseconds. These logs omit request and result bodies, idempotency keys, query strings, and identity headers.

Gateway request latency includes ingress wait. Logs record `ingress_queue_ms` and, for phases that ran, cumulative `worker_queue_ms`, `db_acquire_ms`, and `audit_head_acquire_ms` with counts for those three phases. The audit-head timing includes the lock query round trip. An ingress rejection sets `ingress_rejected`.

## Changelog

- 2026-12-14 — Initial draft covering synchronous execution, agent-scoped idempotency, HTTP errors, stub execution and recovery lookup, and separate terminal, denial, and replay audit events.
- 2026-12-14 — Implemented seeded tool listing, input validation, and one HTTP execution attempt for `demo`.
- 2026-12-14 — Added seeded permissions and a durable rolling quota per agent and tool.
- 2026-12-14 — Added agent-scoped idempotency and stored response replay, including at full quota.
- 2026-12-14 — Added tool registration with schema validation, duplicate-name handling, and separate call permissions.
- 2026-12-14 — Added per-attempt deadlines, exponential backoff, and live result recovery from the replay-safe stub.
- 2026-12-14 — Added startup recovery with durable attempt counts and a result lookup before resending interrupted calls.
- 2026-12-14 — Added the Postgres audit chain, atomic terminal auditing, separate denial and replay events, and `GET /audit/verify`.
- 2026-12-14 — Added per-tool execution caps and a shared circuit breaker for initial attempts, retries, and recovery resends.
- 2026-12-14 — Added configurable input and output filters, fail-closed outcomes, and audit metadata for blocks and masking.
- 2026-12-14 — Added durable approval for destructive calls using a separately seeded approver, with audited decisions and expiry.
- 2026-12-14 — Seeded five named demo stubs in the shared service and added correlated JSON request and per-tool attempt logs.
- 2026-12-14 — Added checkpointed audit verification, suffix deletion detection, and filtered snapshot pagination.
- 2026-12-14 — Added durable background calls, agent-scoped polling, and signed webhook redelivery.
- 2026-12-14 — Added encrypted tool credential versions, admin-only rotation, and version pinning across execution retries and recovery.
