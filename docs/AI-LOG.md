# AI log

Fill this in as you go, not at the end. Short entries are fine.

We're not counting how often you used AI. We want to see that you checked its work.

---

## Entry 1

**What I asked for**

Review features 1-6 and challenge my crash-recovery design while preserving the agreed idempotency contract.

**What it got wrong**

The review recommended scoping keys by agent and tool. That would let an agent reuse a key on a different tool and trigger a second operation.

**How I caught it**

I checked what would happen if one agent used the same key for two tools. The proposed scope would treat those requests as separate calls.

**What I changed**

Idempotency keys stay scoped to the agent. If the same agent reuses a key with a different tool or input, the gateway returns `409 Conflict` without dispatching the tool.

---

## Entry 2

**What I asked for**

Record my crash-recovery decision in the AI log and the design note, and note that Balaji delegated the decision to me.

**What we checked**

Read back both files to verify the decision appears in the requested sections, including the stable operation ID, the atomic stub transaction, and the ambiguous outcome handling. Verified that the design note records Balaji delegating the decision.

---

## Entry 3

**What I asked for**

Draft the one-page design note from the brief and our decisions, including tests for features 1–6.

**What we checked**

Checked the brief's design headings and integration checks against the draft. Verified all six test scenarios, the agent-scoped key and 409 behavior, the crash-recovery contract, and the note about Balaji. The planned tests still need to be built and run.

---

## Entry 4

**What I asked for**

Set up FastAPI, Postgres, and one HTTP stub in Docker Compose with environment settings, `/health`, and a smoke test. Leave gateway features for later.

**What we checked**

Validated the Compose configuration and ran the documented start and test commands. All three services became healthy. The host received `200` from `/health`, and the smoke test passed against the live gateway, Postgres, and stub.

---

## Entry 5

**What I asked for**

Put the design and AI log in the interview repo's `docs/` folder, log the task, commit only those two files, and push if the interview remote is configured.

**What we checked**

Both files are in `candidate/docs/`. Git did not find a checkout in either the workspace root or `candidate/`, and the nearby checkouts did not match the project. The docs are ready, but the commit and push are pending the interview checkout path.

---

## Entry 6

**What I asked for**

Initialize Git in `candidate`, commit only `docs/DESIGN.md` and `docs/AI-LOG.md`, and push to a new private GitHub repository named `agent-tool-gateway`.

**What we checked**

Confirmed the new repository starts on `main` with an empty index. The commit step checks the staged paths against the two requested files. Git Credential Manager listed two accounts, so the repository owner needed confirmation before publishing.

---

## Entry 7

**What I asked for**

Review the remaining changes and commit the files needed for the project.

**What we checked**

Rebuilt the Compose stack and reran the smoke test successfully. Checked that the README points to the three brief files and verified the nested copies are byte-for-byte identical. Left the duplicate brief, its archive, and `.DS_Store` outside Git.

---

## Entry 8

**What I asked for**

Draft the API contract from the design, log the work, commit both docs, and push. Specify one terminal audit outcome per operation and separate denial and replay events.

**What we checked**

Checked the endpoint examples, HTTP statuses, and error bodies against the brief and design. Parsed all JSON examples and checked that execution reuses the operation ID, recovery lookup is read-only, and denial and replay events never add a terminal outcome. The contract is a draft. GitHub sign-in for `alexphu32-svg` was still unavailable, and no `origin` was configured.

---

## Entry 9

**What I asked for**

Build the first tool call from the API contract. Seed and list one Postgres tool, validate its input, call the HTTP stub, and test success and schema rejection.

**What we checked**

Rebuilt the Compose stack and ran all three tests. The gateway listed the seeded `demo` tool and returned the stub result with one outbound request. An invalid `reference` returned `422 schema_invalid` at `/reference`, and the stub's execution request counter stayed unchanged. The existing health smoke test also passed.

---

## Entry 10

**What I asked for**

Commit the tested tool registry first, leave the brief archives out, and add seeded Postgres permissions plus a rolling quota of ten calls per minute per agent and tool.

**What we checked**

Verified the registry commit excluded the archives and duplicate files. All six Compose tests passed. A forbidden call returned `403` with zero stub requests. A simultaneous burst admitted exactly 10 of 50 calls, returned `429` for the other 40, and produced exactly 10 stub deliveries. Restarting the gateway process preserved the exhausted quota. Aging one admission past 60 seconds opened exactly one slot.

---

## Entry 11

**What I asked for**

Commit the tested policy changes, their tests, and the AI log. Keep unrelated files out.

**What we checked**

Reviewed the staged paths against the tested policy change, including the API and README updates that describe it. Checked that the brief archives, duplicate brief files, and local metadata were excluded.

---

## Entry 12

**What I asked for**

Run the six existing Compose tests first, then add Postgres idempotency scoped to the agent and test replays, conflicts, and replay at full quota.

**What we checked**

All six baseline tests passed before edits. All nine tests passed after rebuilding. A duplicate waited while the original stub request was held, and the completed response replayed from another gateway process. Changed tool and input each returned `409`; a different agent could use the same key. At full quota, a matching replay returned the original response while fresh calls got `429`. The stub counter confirmed no extra deliveries for conflicts or replays.

---

## Entry 13

**What I asked for**

Confirm that the replay test counts exactly one stub execution request across the original call, the in-flight duplicate, and the completed replay. Add the assertion and rerun the suite only if it is missing, then commit the idempotency changes.

**What we checked**

The test reads the stub counter before the original call and asserts that it increased by exactly one after both replays. The existing assertion was part of the passing nine-test suite. Verified that only idempotency code, tests, and documentation were staged.

---

## Entry 14

**What I asked for**

Implement `POST /tools` from the API contract, verify that a newly registered tool is listed and callable by an authorized agent, run the full Compose suite, and record Balaji’s answer in the design note.

**What we checked**

Balaji confirmed at 11:31 that full Feature 1 credit requires a registration endpoint. All 12 tests passed after rebuilding the Compose stack. The integration test received `201`, found the same tool in `GET /tools`, and verified that the agent got `403` before a Postgres permission grant and `200` with exactly one stub execution afterward. Other tests verified `422 invalid_registration` for invalid fields and `409 tool_already_registered` without replacing the existing tool.

---

## Entry 15

**What I asked for**

Add configurable tool timeouts and exponential-backoff retries with a stable operation ID. Use a replay-safe stub and run the full Compose suite against scripted recovery, exhaustion, timeout, and tool rejection cases.

**What we checked**

The first build exposed that `.dockerignore` excluded the shared database module. After adding it to the build context, all three services became healthy and all 17 tests passed. The scripted tests verified increasing retry delays, one operation ID across attempts, and one durable effect after a `5xx` and a timeout. They also verified recovery by read-only lookup at the attempt limit, `502 retries_exhausted` for confirmed failures, `502 outcome_unknown` when timed-out requests left no visible result, and one delivery for a tool `4xx`.

---

## Entry 16

**What I asked for**

Log this task and commit the tested retry code, tests, and documentation. Keep unrelated files out and report the commit hash.

**What we checked**

Reviewed the retry changes against the current commit. The earlier registration work shared code, tests, and documentation with the retry changes. Prepared a retry-only snapshot and kept the registration edits, brief archives, duplicate brief, and local metadata outside the commit. All 14 tests in that snapshot passed in a separate Compose project with a fresh Postgres volume.

---

## Entry 17

**What I asked for**

Run the full Compose suite with registration enabled. Verify that a new tool can be registered, listed, and called by an authorized agent, then commit the registration follow-up if the suite passes.

**What we checked**

All 17 tests passed after rebuilding. The registration test received `201` from `POST /tools`, found the same object in `GET /tools`, and verified `403` with zero stub executions before the Postgres permission grant. After the grant, the call returned `200` and executed the stub exactly once. The suite also verified invalid registrations, duplicate names, and the existing policy, idempotency, and retry behavior.

---

## Entry 18

**What I asked for**

Recover interrupted calls at gateway startup. Look up the original operation ID before resending and test a gateway crash after the stub commits.

**What we checked**

The Compose test held the stub response after its Postgres commit and confirmed the gateway still had no terminal response. It killed the gateway process with SIGKILL, leaving the stub and Postgres running. The restarted gateway recovered the original result with exactly one total execution request, one recovery lookup, and one committed action. A second test verified that a lookup miss comes before a resend and that startup preserves the remaining execution budget. The full Compose suite passed all 19 tests.

---

## Entry 19

**What I asked for**

Verify that startup recovery records `failed` with `outcome_unknown` for an interrupted call to a tool without replay guarantees. Add the missing test, run the full Compose suite, and commit the crash-recovery changes.

**What we checked**

The new integration test used an HTTP tool that applies every request. It killed the gateway after the first request was applied while the tool held its response. Startup persisted `502` with `status: failed` and `error.code: outcome_unknown` under the original operation ID. A repeat with the same key returned the stored failure. The tool recorded one execution request in total and zero result lookups. All 20 Compose tests passed.

---

## Entry 20

**What I asked for**

Implement a Postgres audit hash chain and `GET /audit/verify`. Serialize appends, commit terminal results with their audit events, and log denials and replays separately with sanitized input. Test concurrent writes and direct SQL tampering, then run the full Compose suite.

**What we checked**

All 25 Compose tests passed. Concurrent terminal and denial writes produced one verifiable chain. A direct SQL edit reported `hash_mismatch`, and a middle-row deletion reported `missing_record` at the missing sequence. An injected audit insert failure rolled back the terminal result. Startup then recovered the operation and committed one terminal event without a second execution. Separate denial and replay events carried request IDs, and the audit input summaries omitted field names, values, and idempotency keys.

---

## Entry 21

**What I asked for**

Check the terminal audit fields against Feature 6, verify exactly one terminal event for a crash-recovered call, then run the suite and commit the audit changes.

**What we checked**

The audit tests verify the caller, tool, sanitized input, outcome, timezone-aware admission and terminal timestamps, and execution attempt count. The replay-safe crash test found zero terminal events before the crash and exactly one after recovery and a client replay. The crash test for a tool without replay guarantees also found exactly one terminal event, with `failed`, HTTP `502`, and `outcome_unknown`. Both events recorded one execution attempt. All 25 Compose tests passed.

---

## Entry 22

**What I asked for**

Add per-tool concurrency caps and a circuit breaker. Apply both checks to every execution attempt, including retries, and verify the burst limit, crash recovery, and one probe after cooldown.

**What we checked**

All 29 Compose tests passed. A 20-call burst sent five requests to the tool and returned 15 `503 tool_busy` responses. A second gateway saw a slot held by the first, and a fresh call succeeded after the first gateway was killed and restarted. The breaker stopped a retry mid-budget and rejected requests during cooldown. After advancing the stored cooldown timestamp, six callers competed for one probe. Exactly one reached the tool, five received `503 circuit_open`, and a healthy probe closed the circuit. A separate test showed that a retry could not use a slot acquired by another call during backoff.

---

## Entry 23

**What I asked for**

Commit the tested concurrency slice. Then add configurable, fail-closed URL blocking, personal-data masking, input size and depth limits, input injection checks, and untrusted output checks. Verify the gateway and audit behavior in Compose.

**What we checked**

The concurrency slice was committed as `98c10f762214f458ec02a2271137f8c1ec1880f5`. The filter tests verified that private and non-web URLs, oversized or deeply nested input, and injection patterns reach no tool. A mixed public and private DNS answer was blocked. Live and recovered results had recognized email addresses and phone numbers masked before storage and replay. Invalid output shape, size, prompt text, or schema evaluation produced terminal `output_blocked` responses. Denial and terminal events recorded the filter, action, and reason without matched values. Invalid stored filter configuration failed closed. The full Compose suite passed all 35 tests.

---

## Entry 24

**What I asked for**

Confirm the URL-blocking and personal-data masking assertions, log the verification, and commit the filter code, tests, and documentation.

**What we checked**

All six focused filter tests passed in Compose. The URL guard test verifies that internal and non-web URLs return `403 input_blocked`, produce no stub execution requests, and create denial events without the blocked URLs. The masking test verifies that live and recovered results replace emails and phone numbers before storage and replay, and that the terminal event records the masking action without the original values. The full 35-test Compose suite passed before this log-only follow-up.

---

## Entry 25

**What I asked for**

Build the destructive-tool approval flow with a separately seeded approver using the existing identity header. Test self-approval denial, expiry, and one execution after valid approval. Record Balaji's approval of the identity setup and the verified URL guard coverage.

**What we checked**

Balaji approved using `X-Agent-ID` for both the requesting agent and the separately seeded `approver-demo` identity in the local demo. The Compose tests verify that a requester with the approver role still cannot approve their own operation, an expired or rejected call sends zero execution requests, and two concurrent approval requests lead to one execution and one terminal outcome. The URL guard test verifies URL-valued strings in nested JSON. Free-text URL coverage remains unconfirmed. All 40 Compose tests passed.

---

## Entry 26

**What I asked for**

Log and commit the tested approval code, tests, and documentation. Keep unrelated files out and report the commit hash.

**What we checked**

The staged paths cover the approval implementation, Compose and image configuration, approval tests, the requested nested-JSON URL regression, and the API, design, and AI-log updates. The approval and URL test sources match the image used for the passing 40-test Compose run. The brief archives, duplicate brief, and local metadata remain outside the commit.

---

## Entry 27

**What I asked for**

Make the five required stubs callable after Compose startup using the existing shared service and test controls. Add JSON request logs with request IDs and per-tool latency, document the demo calls, and run the full suite.

**What we checked**

All 42 Compose tests passed. The smoke tests called `slow`, `flaky`, `personal-data`, `hostile`, and `destructive` by name as `agent-demo`. They verified a scripted flaky retry, masked personal data, blocked hostile output, and one simulated deletion after approval. The log smoke test matched the response request ID to the gateway request record and the tool's latency record. A separate check of live Compose logs matched the gateway and stub request IDs and per-attempt latency records for all five names. The README documents the demo calls and the API reference documents the existing shared test controls.

---

## Entry 28

**What I asked for**

Log and commit the seeded demo tools, structured request logs, tests, and documentation. Keep unrelated files out and report the commit hash.

**What we checked**

The staged sources match the Compose image that passed all 42 tests. The commit includes the seeded tools, shared stub behaviors, request and latency logs, smoke tests, and demo documentation. The separate approval and URL decision notes remain in the working copy. The brief archives, duplicate brief, and local metadata stay outside the commit.

---

## Entry 29

**What I asked for**

Finish the handoff docs, map Features 1–8 and 10 to passing tests, document scope cuts and performance status, and commit the docs with both pending decision notes after a fresh Compose run.

**What we checked**

Verified all 38 test links in the design map against their source definitions. All 42 tests passed on a separate Compose project with a new Postgres volume. The audit verifier returned `ok` afterward. Removed the test project and its volume while the demo stack continued running. The README records that the sustained performance targets remain unmeasured, and the docs commit includes both pending approval and URL guard decision bullets.

---

## Entry 30

**What I asked for**

Implement Feature 12 with a verified audit checkpoint, invalidate it on audit history mutations, add stable filtered pagination, and test tampering and concurrent appends. Measure cold and repeat verification and update the docs.

**What we checked**

All 47 tests passed in an isolated Compose project with its own Postgres volume. Tests detected newest-row deletion and historical edits after checkpointing, confirmed transactional invalidation on truncate, and showed concurrent appends neither move a page's boundary nor cause a verifier to reread the checked prefix. A historical edit during a scan prevented that scan from publishing a stale checkpoint.

On 100,000 synthetic events, `GET /audit/verify` took 4,942.00 ms with an empty checkpoint. Ten repeats observed a 38.41 ms median and a 37.08–43.27 ms range. Verification after 100 additional appends took 72.88 ms. These are local HTTP timings for the audit verifier. The isolated benchmark volume was removed after the run.

---

## Entry 31

**What I asked for**

Log and commit Feature 12 with its tests, docs, and benchmark notes. If time permits, repeat the benchmark at one million events in an isolated Compose project.

**What we checked**

The Feature 12 slice includes checkpoint invalidation, verification, filtered pagination, and its five tests from the passing 47-test Compose suite. The million-event rerun used a new Postgres volume and started with an empty checkpoint. Cold verification took 48,960.59 ms. Ten repeats took a median of 39.21 ms, with a range of 37.51–42.59 ms. The verified checkpoint ended at sequence 1,000,000 and matched the stored head hash. The isolated Compose project and its volume were removed after the benchmark.

---

## Entry 32

**What I asked for**

Add durable background calls with agent-scoped polling, signed webhook retries with a stable delivery ID, crash recovery, and URL guard checks. Test restart, redelivery, and signature tampering, then run the full Compose suite.

**What we checked**

All 51 Compose tests passed. The gateway recovered a committed background result after a forced restart with one tool execution. Another agent received `404` when polling the operation. The tests also verified that a destructive background call waits for approval and that a private callback URL is rejected before dispatch. After the receiver returned `503` and the gateway restarted, the callback repeated with the same ID, body bytes, and HMAC. Changing one body byte or the ID failed signature verification. The receiver's `204` acknowledgment was stored after the second attempt.

**Decision**

I reused the call record and operation lock as the durable queue and committed the webhook outbox row with the terminal result. Before delivery, the worker rechecks the URL and pins the connection to a validated public address. Receivers can deduplicate redelivery using the signed delivery ID.

---

## Entry 33

**What I asked for**

Log and commit the tested background calls, webhooks, tests, and documentation. Record how the test receiver was reached and the status of the live demo receiver.

**What we checked**

The Compose test submitted a public-literal callback URL and let the production URL guard validate and pin it. A test-only HTTPX hook in the isolated gateway process then rewrote the outbound connection to a loopback HTTP receiver inside the Compose gateway container. The receiver returned `503` on the first delivery and `204` after restart, with the same delivery ID, body, and signature. The live demo receiver is still awaiting confirmation. The committed runtime and test sources match the image that passed all 51 Compose tests.

---

## Entry 34

**What I asked for**

Implement encrypted, versioned tool credentials and admin-only rotation. Hold a call across rotation to verify that its retries use the original credential and a new call uses the replacement. Search responses, logs, and audit rows for both fake secrets, then run the full Compose suite.

**What we checked**

All 52 Compose tests passed in 153.632 seconds. The held call sent two attempts with the original credential and the same operation ID. A new call sent one attempt with the replacement while the original was held. The test confirmed that an authorized caller without the credential admin role could not rotate, a missing key prevented execution and rotation, and reflected credentials were blocked. Neither fake token appeared in the captured response headers or bodies, gateway logs, audit event rows, or stored ciphertext.

**Decision**

The gateway uses AES-256-GCM with a 32-byte encryption key supplied through the environment. I used the existing local identity header with a separately seeded credential administrator. The first permitted attempt records the version in the operation record so retries and crash recovery can reuse it. Rotation writes a new version and an audit event containing only metadata.

---

## Entry 35

**What I asked for**

Check the stub logs for both fake credentials, verify that both stored versions are ciphertext, and commit the credential slice after running the full Compose suite.

**What we checked**

The held-call fixture forwarded five credential-bearing requests to an isolated instance of the real stub running inside Compose. Neither fake token appeared in its captured stdout or stderr. Postgres stored both versions as binary ciphertext. Neither stored value contained either plaintext token, and direct AES-GCM decryption authenticated each value with its tool name and version and recovered the matching test token. The live demo webhook receiver is still awaiting confirmation.

The focused credential test passed, followed by all 52 tests in the full Compose suite in 157.401 seconds.

---

## Entry 36

**What I asked for**

Run Feature 13 at 200 calls per second for five minutes in isolated Compose, using 2,400 authorized agents, unique idempotency keys, and a fast stub with the checks enabled. Record achieved throughput, errors, p95 gateway-added latency excluding measured tool time, and memory over time.

**Method**

I stopped the initial Python/HTTPX run after its load driver fell behind the schedule. I switched to a Go driver that records both scheduling and successful writes to the socket, then started again with a fresh isolated Compose project and Postgres volume.

**What we measured**

The Go driver wrote exactly 12,000 requests per minute for five minutes. All 60,000 calls used unique keys across 2,400 authorized agents. All 60,000 timed out at the 15-second client deadline, so achieved successful throughput was 0 calls/sec. The gateway logs contained 2,180 HTTP 500 and 978 HTTP 503 records from the run capture, but callers received no HTTP responses. No successful under-load requests were available for the gateway-added p95. The 20 sequential preflight calls all succeeded and had a 130.599 ms gateway-added p95, calculated by subtracting the stub handler time from each matched gateway request before taking the percentile.

Across 24 Docker memory samples, the gateway increased from 53.75 MiB before load to a peak of 2,825.22 MiB during the five-minute window and 2,944.00 MiB at the last sample after drain. The gateway had about 3,000 requests outstanding by 30 seconds. PostgreSQL first rejected connections at 108.5 seconds and logged 24,945 connection-limit rejections in the capture. The README includes the time series for the gateway, Postgres, and stub.

I removed both isolated benchmark projects and their Postgres volumes after capturing the measurements.

---

## Entry 37

**What I asked for**

Commit the Feature 13 benchmark results and methodology and mark the target as measured but unmet.

**What we checked**

The README records the isolated Compose setup, the five-minute offered load, the client errors, the latency measurement method, and memory over time. The workload sent 60,000 requests at 200 per second, and all 60,000 timed out. Successful throughput was 0 calls per second, so a successful under-load p95 was unavailable. The commit includes Balaji's approval of the workload with 2,400 seeded agents and the normal quota enabled.

---

## Entry 38

**What I asked for**

Connect the GitHub repository `alexphu32-svg/agent-tool-gateway` as `origin`, push `main`, and verify that the remote includes Feature 13 benchmark commit `7c97027`.

**Handoff**

The handoff is from the local `main` branch. It includes the tested credential changes and the Feature 13 results, which are marked measured with the target unmet. The local archive and untracked files are outside the handoff.

---

## Entry 39

**What I asked for**

Reproduce the overload with a short rate ramp on a separate branch. Measure the gateway queue, Postgres connection acquisition, and audit-head lock wait. Bound ingress and database connections while preserving advisory locks, run all 52 tests, and repeat the five-minute benchmark with all checks enabled.

**Method**

On `perf/bound-gateway-overload`, I ran five eight-second steps at 25, 75, 150, 200, and 300 calls/sec in an isolated Compose project. The gateway logs recorded per-request cumulative thread-pool waiting and connection acquisition. Separately, PostgreSQL logged lock waits of at least 5 ms, which I matched to the audit-head query. Its acquisition query time in the gateway includes the network round trip.

The gateway now caps active and waiting requests and returns `503 gateway_busy` at the ingress boundary. The gateway and stub use bounded per-process Postgres pools. Each operation or delivery retains its session while it owns advisory locks. Reset clears session locks before reuse, and a process crash still closes its sessions.

The initial 750 ms ingress deadline shed 14 requests in the existing 50-call quota burst. I set the default to two seconds and kept the queue capped at 64 requests. The overload test uses a shorter configured deadline to exercise shedding and verifies that a returned single-session lease releases its operation lock.

All 52 Compose tests passed in 151.372 seconds on the final configuration, including crash recovery, replay, the quota burst, ingress expiry, and advisory-lock cleanup.

**Results**

The baseline ramp produced 14 successes, 104 HTTP 503 responses, and 5,882 client timeouts. The p95 cumulative worker queue was 46,111.35 ms and p95 connection acquisition was 111.95 ms across 855 logged requests. The audit-head acquisition query p95 was 180.88 ms. The p95 lock wait among 47 acquisitions logged by Postgres at the 5 ms threshold was 108.17 ms. Postgres logged 3,935 connection rejections.

The five-minute rerun wrote all 60,000 requests on schedule. There were 2,600 successful responses during the window (8.67/sec), 54 more during drain, 57,323 ingress rejections, 21 tool-capacity rejections, two transport errors, and zero client timeouts. Gateway-added p95 was 5,692.70 ms for the 2,518 successful calls paired with a single stub attempt. Cumulative worker queue and connection acquisition p95 fell to 904.70 ms and 0.165 ms. Observed ingress p95 was 2,155.48 ms. Audit-head acquisition query p95 was 29.60 ms, and the actual p95 wait among 471 logged Postgres acquisitions was 48.93 ms.

Gateway memory started at 54.77 MiB, peaked at 79.52 MiB, and finished at 62.96 MiB. Postgres reached 39 sampled clients and logged no connection-limit rejections. Post-load audit verification returned `ok`, and the database contained 2,675 terminal results for admitted benchmark calls. Feature 13 remains measured, with targets unmet. I removed the isolated ramp, suite, and benchmark Compose projects and volumes.

---

## Entry 40

**What I asked for**

Run a short fixed-rate ramp at 5, 10, 20, 50, and 100 calls/sec. Time each request from ingress through terminal audit commit, measure audit-head lock wait in Postgres, and trace several slow successes.

**Method**

An open-loop driver sent five consecutive 15-second steps to the fast replay-safe stub, with unique keys, 2,400 seeded agents, the normal quota, and the configured checks enabled. I added phase timers in a temporary copy of commit `3314990` used by a fresh isolated Compose project. Registry and admission timings include worker scheduling. Dispatch includes slot reservation, the upstream attempt, slot release and breaker bookkeeping, and any retry backoff. Terminal timing includes scheduling and the transaction that stores the result and appends the audit event. The commit column measures the transaction commit round trip within the terminal phase.

Postgres logged actual lock acquisition waits at a 1 ms reporting threshold. I matched audit-head lock events to the terminal request using the retained backend PID and transaction ID. A request without a logged lock wait has no measured wait at that threshold. The audit-head query round trip is available separately in the request traces.

**Results**

All 2,775 requests were written within their scheduled steps, and every response matched a gateway log. All errors were HTTP 503. The two throughput columns show successes among requests issued in the step divided by 15 seconds, and successful responses actually received inside that step, respectively. Responses can cross a step boundary.

| Offered calls/sec | Sent | Successful | Success/sec by cohort | Success/sec during step | Errors |
| ---: | ---: | ---: | ---: | ---: | --- |
| 5 | 75 | 75 | 5.00 | 5.00 | 0 |
| 10 | 150 | 150 | 10.00 | 10.00 | 0 |
| 20 | 300 | 153 | 10.20 | 7.87 | 74 `gateway_busy`, 67 `service_unavailable`, 6 `tool_busy` |
| 50 | 750 | 116 | 7.73 | 7.27 | 578 `gateway_busy`, 53 `service_unavailable`, 3 `tool_busy` |
| 100 | 1,500 | 125 | 8.33 | 7.87 | 1,352 `gateway_busy`, 23 `service_unavailable` |

Successful request phase p95 in milliseconds. The terminal phase includes commit. These percentiles were computed independently.

| Offered calls/sec | Gateway total | Ingress | Registry | Admission | Reserve slot | HTTP attempt | Finish attempt | Backoff | Terminal | Commit |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 5 | 84.98 | 0.02 | 5.98 | 16.37 | 12.19 | 20.54 | 9.29 | 0 | 11.99 | 3.65 |
| 10 | 83.92 | 0.02 | 6.15 | 15.68 | 12.39 | 22.23 | 9.44 | 0 | 12.05 | 3.26 |
| 20 | 5,830.36 | 1,991.36 | 109.10 | 274.85 | 1,973.28 | 74.65 | 1,927.53 | 0 | 181.79 | 24.50 |
| 50 | 6,012.98 | 2,002.04 | 144.66 | 280.80 | 2,073.81 | 228.07 | 1,925.27 | 0 | 219.95 | 24.78 |
| 100 | 6,198.38 | 2,019.71 | 193.76 | 293.10 | 1,986.57 | 318.42 | 1,880.85 | 0 | 245.02 | 23.83 |

No measured audit-head waits were logged at 5 or 10 calls/sec. At 20, 50, and 100 calls/sec, 34, 28, and 39 successful requests had recorded audit waits. The p95 of summed, directly logged lock waits among those requests was 56.13, 91.96, and 103.89 ms respectively. All 619 successes used one tool attempt and no backoff.

Errors began at the 20 calls/sec step. Postgres logged 78 statement timeouts on the circuit query used for slot reservation and 65 on the circuit query used to finish an attempt. These counts match the 143 `service_unavailable` responses and 143 admitted rows still without terminal results at the end of the capture. The audit chain itself verified as `ok`.

**Slow successful traces**

| Offered calls/sec | Request ID | Gateway total | Ingress | Registry / admission | Slot reserve / finish | HTTP attempt | Terminal / commit | Direct audit wait |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 20 | `a5afd4a6a1e141e0a008346cff317cf1` | 6,289.13 ms | 1,984.76 ms | 41.96 / 132.47 ms | 1,973.28 / 2,040.86 ms | 29.37 ms | 67.41 / 12.18 ms | No log at 1 ms |
| 50 | `50325f469bc44cb7bbc30c839f5e88b0` | 6,846.37 ms | 1,969.68 ms | 149.31 / 240.88 ms | 2,238.16 / 1,925.27 ms | 57.25 ms | 155.90 / 28.18 ms | No log at 1 ms |
| 100 | `2656e16570b24282936446c4d1d2925a` | 6,880.76 ms | 1,945.33 ms | 145.68 / 233.53 ms | 1,986.84 / 2,009.86 ms | 333.02 ms | 65.04 / 3.74 ms | No log at 1 ms |
| 50 | `e3fdbff15ef447f1bf7dea7622334a13` | 3,127.67 ms | 1,993.95 ms | 15.61 / 70.99 ms | 265.84 / 441.85 ms | 40.42 ms | 243.60 / 5.78 ms | 120.06 ms |

All four requests used one attempt with no backoff. For the first three traces, Postgres logged seconds of circuit lock waits during dispatch on their retained backend sessions. The fourth trace had three directly measured audit-head waits totaling 120.06 ms within a 243.60 ms terminal phase. The isolated Compose project and its Postgres volume were removed after verification.

---

## Entry 41

**What I asked for**

Remove the exclusive breaker-row lock from healthy closed-circuit calls, preserve atomic failure updates and one half-open probe, and test recovery after a breaker-query timeout. Run the full suite and repeat the five-step load ramp.

**Implementation and tests**

The gateway reads breaker state without a row lock and rechecks it after reserving the advisory slot. A healthy completion with zero recorded failures skips the row update. Failure increments and transitions use generation-guarded atomic SQL updates. The half-open probe keeps its advisory lock until the transition commits.

A statement timeout before dispatch stores a terminal `503 service_unavailable` with zero attempts when there was no earlier attempt. A timeout while updating the breaker after dispatch releases the execution slot and preserves a known tool result. The tests forced both timeout cases, replayed the stored outcomes, and verified that a fresh call could use the slot. A separate test held an exclusive row lock while a normal healthy call completed. All 54 Compose tests passed in 160.486 seconds.

**Load ramp**

I repeated Entry 40's five consecutive 15-second steps in fresh isolated Compose. The run used the same driver, fast replay-safe stub, 2,400 seeded agents, normal quota, per-request phase tracing, and Postgres lock logging at the 1 ms threshold. All 2,775 unique requests were written within their steps and matched a gateway log. Throughput counts settled successes for each group of requests issued during a step, divided by 15 seconds.

| Offered calls/sec | Sent | Previous successes | Rerun successes | Rerun success/sec | Rerun errors | Gateway p95 before → after |
| ---: | ---: | ---: | ---: | ---: | --- | ---: |
| 5 | 75 | 75 | 75 | 5.00 | 0 | 84.98 → 76.53 ms |
| 10 | 150 | 150 | 150 | 10.00 | 0 | 83.92 → 72.85 ms |
| 20 | 300 | 153 | 207 | 13.80 | 93 `gateway_busy` | 5,830.36 → 5,332.43 ms |
| 50 | 750 | 116 | 151 | 10.07 | 599 `gateway_busy` | 6,012.98 → 5,509.59 ms |
| 100 | 1,500 | 125 | 158 | 10.53 | 1,342 `gateway_busy` | 6,198.38 → 5,638.17 ms |

At 100 calls/sec, p95 slot reservation and attempt finish dropped from 1,986.57 and 1,880.85 ms to 442.71 and 305.80 ms. Ingress p95 was 2,064.36 ms and upstream HTTP p95 was 1,724.87 ms. Terminal p95 was 342.30 ms, including a commit phase whose own p95 was 26.85 ms. For the 46 successful requests at that rate with logged audit-head waits, directly measured per-request lock-wait p95 was 67.67 ms. Five successful calls across the whole ramp needed a second attempt. The p95 backoff remained zero at every step.

The rerun completed 741 calls compared with 619 in Entry 40. All 2,034 errors were ingress 503s. Postgres logged zero statement timeouts compared with 143 previously, and two lock acquisitions while updating breaker state. The database recorded 741 terminal successes and zero unfinished benchmark operations. The audit chain verified as `ok`. I removed the isolated test and benchmark projects and their Postgres volumes.

---

## Entry 42

**What I asked for**

Commit the breaker change, timeout regression tests, and ramp results on `perf/bound-gateway-overload`. Keep `main` unchanged.

**What we checked**

The commit includes the 54-test Compose result and both short-ramp measurements for comparison. After removing the healthy-path breaker row lock, the rerun completed 741 of 2,775 calls with zero Postgres statement timeouts and zero unfinished operations. The remaining 2,034 calls received ingress 503s. The audit chain verified after the ramp.

---

## Entry 43

**What I asked for**

Enforce default body size and depth limits before the registry lookup. Return authorized matching replays before rerunning DNS or input filters, then add regression tests, run the full Compose suite, and commit.

**Implementation**

I chose a 64 KiB raw body cap and a maximum parsed JSON container depth of 32 for tool calls. The gateway streams the body and checks these caps before reading the registry. New calls still use any stricter per-tool limits.

The registry query also checks for the agent's saved key and current permission. A matching replay returns the original result or follows the existing in-flight path before loading the current filter policy. The match still includes canonical input, tool name, execution mode, and callback URL. New claims still check permission under lock and handle concurrent inserts through the same replay logic.

**What we checked**

With the registry table locked, an oversized chunked body and overly nested JSON each returned 413 and recorded the corresponding input-limit denial. A body at the exact byte cap reached the locked registry and received 503. The replay regression made DNS fail after the original call, then changed the input filter and revoked the permission. The original response stayed replayable through the DNS and policy changes, while fresh calls still applied those checks. A changed call returned 409, the revoked permission returned 403, and exactly one tool request was sent.

All 56 Compose tests passed in 169.402 seconds. The audit chain verified as `ok`. I removed the isolated test project and its Postgres volume.

---

## Entry 44

**What I asked for**

Add exact Compose tests for build-spec checks 3, 4, 16, and 20 using the existing stub controls. Run the full suite, update the test map, and commit.

**Regression cases**

- Check 3 scripts three initial failures across ten calls to the named flaky tool. The test checks the retry intervals, stable operation IDs, durable terminal results, and the persisted stub effects.
- Check 4 holds a named slow call through its deadline. A fast call completes while the slow request is pending, and the slow attempt records a timeout and a terminal result.
- Check 16 kills only the gateway while a background call with a webhook has committed at the stub and is still waiting to respond. Recovery completes the same operation with one execution and one lookup. The test receiver first returns 503 and then 204, and the two deliveries carry the same ID and body.
- Check 20 deletes the newest three audit rows in one transaction after verifying the chain. The verifier reports the first missing sequence and the test restores all three rows.

**What we checked**

All 60 tests passed in the isolated Compose suite in 195.242 seconds. The audit chain verified as `ok` after the test restored the deleted rows. I added the numbered test map to `DESIGN.md` and removed the isolated Compose project and its Postgres volume.

---

## Entry 45

**What I asked for**

Add a per-tool allowlist for terminal audit inputs. Snapshot the redacted input at admission, keep denial and replay events shape-only, and test safe values, nested redaction, and the absence of emails, phone numbers, and fake secrets. Run the full Compose suite and commit.

**Decision**

I used a registration-only allowlist of exact input paths and approved scalar values, so approving a field cannot enable arbitrary caller text in the audit. The admission transaction stores the shape and any approved safe matches. The terminal event uses that snapshot even if the registry policy changes. The gateway rejects sensitive paths and recognizable private literals and excludes the tool's retained credentials. Older calls without a snapshot keep the shape-only summary.

**What we checked**

The test read the redacted snapshot while the stub was held and verified that the eventual terminal event kept it after the allowlist changed. A later admission used the replacement policy. The stored audit rows included approved nested scalars and no fixture emails, phone numbers, or secrets. A retired synthetic bearer credential was omitted even though it matched an approved literal. Replay and denial rows recorded only the input shape. All 62 Compose tests passed in 200.228 seconds, and the audit chain verified as `ok`. I removed the isolated test project and its Postgres volume.

---

## Entry 46

**What I asked for**

Fast-forward `main` to the tested performance work at `b5e9f5a`, log the merge, push it to GitHub, and verify that `origin/main` includes the tested commit.

**Handoff**

Local `main` and `origin/main` both started at `359eb93`. I verified that both were ancestors of `b5e9f5a` and advanced local `main` with `git merge --ff-only`. The tested tip includes the performance work, the additional Compose acceptance checks, and the terminal audit allowlist. All 62 Compose tests passed at `b5e9f5a`, and the audit chain verified. Only this log entry was added after the tested tip.

---

## Decisions I made myself

- I chose one stable operation ID per accepted call and reuse it across retries and restarts. Each stub commits the simulated action and its result in one transaction. A repeat request with the same operation ID returns the stored result without repeating the action. If a tool lacks that guarantee and an interruption leaves the outcome ambiguous, the call ends in `failed` with `outcome_unknown`. The gateway never automatically replays that call.
- I chose one terminal audit outcome per accepted operation, with separate denial and replay events for individual requests.
- I chose to seed a separate approver identity and use the existing `X-Agent-ID` header for approval requests. Balaji confirmed this setup.
- I chose to use the existing `X-Agent-ID` header with the separately seeded `credential-admin-demo` identity for tool credential rotation.
- I chose to inspect URL-valued strings throughout nested JSON, including arrays. Free-text URL coverage remains unconfirmed.
- For Feature 12, I chose a verified sequence-and-hash checkpoint that Postgres invalidates on audit-row updates, deletes, and truncation. The verifier checks new rows against the stored append head and publishes the checkpoint only while its revision is current. Pagination pins the filters and sequence ceiling so concurrent appends stay outside pages already in progress.
- For Feature 13, I chose to run the workload with 2,400 seeded, authorized agents and the normal quota of 10 calls per agent per tool per rolling minute enabled. Balaji approved the workload.
