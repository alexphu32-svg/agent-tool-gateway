# Design note

Features 1–6 first. Choices beyond the agreed idempotency and recovery contract are proposals.

## 1. Data model

- Postgres tables for tools (name, URL, schema, settings), permissions (agent, tool), admissions (agent, tool, time), calls (agent, key, tool, canonical input, operation ID, state, attempts, result), and audit (sequence, previous hash, event).

## 2. Rate limit

- Sliding 60-second window. Serialize admissions per agent and tool in Postgres and check and record them in one transaction using database time. Admit ten new calls per window across restarts. Authorized replays use the original admission.

## 3. No double runs

- Unique on agent and key. Duplicates wait for or return the original result. A changed tool or input returns `409 Conflict` before dispatch.
- Persist one operation ID per accepted call and reuse it across retries and restarts. Each stub commits the simulated action and result together. Replays return the stored result.
- Persist the dispatch URL and attempt count. Commit each attempt's intent before sending. A Postgres session lock gives one gateway ownership of the operation until it stores the result or loses its connection. At startup, the gateway looks up an interrupted stub operation before any resend and uses the remaining attempt budget. For tools without the atomic guarantee, a known unstarted call can resume, while an ambiguous call ends in `failed` with `outcome_unknown`.
- Set per-attempt timeouts, exponential backoff, and a configurable attempt limit. Stop execution attempts on tool `4xx`. The gateway retries ambiguous live failures only at the configured replay-safe stub and looks up committed results when execution attempts end. For other tools, an ambiguous live failure is stored as `outcome_unknown`.

## 4. Audit chain

- Lock the chain head during append. Hash the sequence, previous hash, agent, tool, redacted input, outcome, timestamps, and attempt count. Commit terminal state, result, and audit together. Log denials and replays. Omit personal-data values.

## 5. Concurrency

- Use Postgres session advisory locks for per-tool execution slots. Postgres releases slots on session loss, and the gateway releases them before retry backoff. Return `503 tool_busy` at capacity so slow calls cannot create a gateway queue. Persist the breaker state per tool and use a separate session lock to allow one probe after cooldown. Check both controls before every execution attempt.

## 6. Safety filters

- Snapshot each tool's configured filters at admission. Check input bytes and nesting before schema validation, then check input URLs and injection before dispatch. Validate output size, schema, and prompt text before masking recognized emails and phone numbers and storing the result. Blocks and masking add fixed audit codes. Pattern checks have false positives and can miss obfuscated text. The URL guard checks DNS answers, and tools that fetch URLs must pin the checked destination and validate every redirect themselves.
- Verified URL guard coverage for URL-valued strings in nested JSON. Free-text URL coverage remains unconfirmed.

## 7. Order of checks

- Size/depth → schema → input filters → permission → replay or admission → breaker/cap → dispatch → output filters → terminal commit. Validate early and authorize access to stored results.

## 8. Features 9–13

- Destructive calls persist an approval record and deadline in Postgres. `approver-demo` is seeded separately from the requester and uses the existing `X-Agent-ID` header. Balaji approved this identity setup for the local demo. Row locks serialize decisions and expiry. Approval resumes the original operation under its existing execution lock. Rejection and expiry commit a zero-attempt terminal result with their audit events.
- Extend calls with durable background work, a signed webhook outbox, and versioned encrypted credentials. Add audit pagination, tail verification, and checkpoints. Measure throughput and gateway latency under load.

## 9. Not building

- Defer 7–13 until 1–6 pass to protect time for failure and concurrency tests.

## Changes during the day

- I asked how to handle a crash that leaves the tool call outcome ambiguous. Balaji delegated the design decision to me.
- At 11:31 I asked whether Feature 1 requires a registration endpoint for full credit after seeding, listing, and schema checks were in place. Balaji Nagaraj Kumar replied “yes!” I added `POST /tools` and kept call permissions as separate Postgres grants.

## What I've proven

Verification scenarios for Features 1–6.

1. **Registry (4)** — The Compose suite verifies registration, listing, and execution by an authorized agent. Invalid registrations return `422`, duplicate names return `409`, and invalid call input gets a field-specific `422` with zero stub requests.
2. **Policy (10)** — Check 403 and a 50-call burst with 10 admitted and 40 responses with 429. Throttling persists after restart within the window.
3. **Idempotency (10)** — Replay in flight and after completion. Check matching results, one delivery, and one effect. Changed tool or input returns 409 with no dispatch.
4. **Retries (6)** — Script 5xx, timeout, then success. Check increasing delays, stable ID, retry exhaustion, and immediate stop on 4xx.
5. **Crash safety (10)** — The Compose tests kill a gateway process after the tool applies the request and before the gateway stores the result. For the replay-safe stub, startup recovers the original result with one execution, one lookup, and one durable effect. For a tool without replay guarantees, startup stores `failed` with `outcome_unknown` and the tool receives exactly one execution request in total. Another test verifies lookup before resend and preservation of the remaining attempt budget. Crash points before dispatch and after gateway commit, plus audit verification, remain planned.
6. **Audit (10)** — Verify one complete chain under concurrent writes. Edit and delete an interior row in separate runs. Expect the broken record or gap from `GET /audit/verify`.
