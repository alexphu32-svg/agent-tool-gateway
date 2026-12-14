# Design note

The Compose demo covers Features 1–10 and 12. The test map below records the behavior exercised for each feature.

## 1. Data model

- Postgres stores the tool registry and policy, agent permissions, rolling admissions, operation IDs and results, breaker state, approval decisions and deadlines, and the audit chain.

## 2. Rate limit

- Sliding 60-second window. Serialize admissions per agent and tool in Postgres and check and record them in one transaction using database time. Admit ten new calls per window across restarts. Authorized replays use the original admission.

## 3. No double runs

- Unique on agent and key. Duplicates wait for or return the original result. A changed tool or input returns `409 Conflict` before dispatch.
- Persist one operation ID per accepted call and reuse it across retries and restarts. Each stub commits the simulated action and result together. Replays return the stored result.
- Persist the dispatch URL and attempt count. Commit each attempt's intent before sending. A Postgres session lock gives one gateway ownership of the operation until it stores the result or loses its connection. At startup, the gateway looks up an interrupted stub operation before any resend and uses the remaining attempt budget. For tools without the atomic guarantee, a known unstarted call can resume, while an ambiguous call ends in `failed` with `outcome_unknown`.
- Set per-attempt timeouts, exponential backoff, and a configurable attempt limit. Stop execution attempts on tool `4xx`. The gateway retries ambiguous live failures only at the configured replay-safe stub and looks up committed results when execution attempts end. For other tools, an ambiguous live failure is stored as `outcome_unknown`.

## 4. Audit chain

- Lock the chain head during append. Hash the sequence, previous hash, agent, tool, redacted input, outcome, timestamps, and attempt count. Commit terminal state, result, and audit together. Snapshot shape and approved path-value matches at admission, with sensitive data and retained credentials excluded. Persist that snapshot across retries and recovery. Denials and replays use shape-only summaries.
- Verify the chain in a repeatable-read snapshot. Use the last verified sequence and hash to start the next scan, and compare the result with the append head to catch a missing suffix. A statement trigger on audit-row updates, deletes, and truncation resets the checkpoint and advances a revision in the same transaction. The verifier publishes a new checkpoint only if that revision still matches, so a scan in flight cannot overwrite an invalidation. Appends can proceed while verification reads its snapshot.
- Audit pagination uses a sequence cursor, fixed filters, and a ceiling from the first page's append head. Later appends appear in a new listing. If history is edited or removed, the revision changes and callers restart the listing. The checkpoint, append head, and trigger share the database trust boundary. An external anchor remains a production follow-up.

## 5. Concurrency

- Use Postgres session advisory locks for per-tool execution slots. Postgres releases slots on session loss, and the gateway releases them before retry backoff. Return `503 tool_busy` at capacity so slow calls cannot create a gateway queue. Persist the breaker state per tool and use a separate session lock to allow one probe after cooldown. Check both controls before every execution attempt.

## 6. Safety filters

- Snapshot each tool's configured filters at admission. Check input bytes and nesting before schema validation, then check input URLs and injection before dispatch. Validate output size, schema, and prompt text before masking recognized emails and phone numbers and storing the result. Blocks and masking add fixed audit codes. Pattern checks have false positives and can miss obfuscated text. The URL guard checks DNS answers, and tools that fetch URLs must pin the checked destination and validate every redirect themselves.
- Verified URL guard coverage for URL-valued strings in nested JSON. Free-text URL coverage remains unconfirmed.

## 7. Order of checks

- The gateway enforces default body size and nesting limits before registry lookup. It checks permission and call identity before returning a stored replay, so replay requests skip schema validation and outbound DNS checks. New calls go through per-tool limits, schema validation, input filters, permission and quota checks, breaker and cap checks, dispatch, output filters, and terminal commit.

## 8. Human approval

- Destructive calls persist an approval record and deadline in Postgres. `approver-demo` is seeded separately from the requester and uses the existing `X-Agent-ID` header. Balaji approved this identity setup for the local demo. Row locks serialize decisions and expiry. Approval resumes the original operation under its existing execution lock. Rejection and expiry commit a zero-attempt terminal result with their audit events.

## 9. Background calls and webhooks

- The call record is the durable queue, and submissions return its stable operation ID. Polling uses the owner and operation ID. Workers use the existing Postgres operation lock and crash recovery. Background destructive calls become runnable only after approval.
- The terminal result, audit event, and webhook outbox row commit together. A delivery uses its own Postgres session lock and persists the next attempt time before sending. After a failed delivery, the worker schedules exponential backoff. A restart resumes due work with the same delivery ID and exact signed body. The receiver uses that ID to deduplicate deliveries.
- Reuse the URL guard at submission and delivery. The worker pins the connection to a validated public address, preserves the HTTP authority and TLS hostname, and treats redirects as failed responses. Signing uses HMAC-SHA256 over the delivery ID and exact body bytes with an environment-configured secret.
- The Compose redelivery test validates and pins a public-literal callback URL, then uses a test-only HTTPX hook in the isolated gateway process to reach a loopback receiver inside the gateway container. The live demo receiver is still awaiting confirmation.

## 11. Tool credentials

- Balaji confirmed using the existing `X-Agent-ID` header with the separately seeded `credential-admin-demo` identity for tool credential rotation in the local demo.

## Changes during the day

- I asked how to handle a crash that leaves the tool call outcome ambiguous. Balaji delegated the design decision to me.
- At 11:31 I asked whether Feature 1 requires a registration endpoint for full credit after seeding, listing, and schema checks were in place. Balaji Nagaraj Kumar replied “yes!” I added `POST /tools` and kept call permissions as separate Postgres grants.

## What I've proven

| Feature | Passing Compose tests | Verified behavior |
| --- | --- | --- |
| **1. Tool registry** | [`test_registered_tool_is_listed_and_callable_with_permission`](../tests/test_tool_calls.py#L429), [`test_registration_rejects_invalid_fields`](../tests/test_tool_calls.py#L459), [`test_duplicate_registration_preserves_existing_tool`](../tests/test_tool_calls.py#L475), [`test_schema_rejection_sends_zero_stub_requests`](../tests/test_tool_calls.py#L487) | Registration and listing work through the API. Only the permitted agent dispatches. Invalid registration and invalid call input return `422`, and duplicate registration returns `409` without replacing the tool. |
| **2. Policy engine** | [`test_forbidden_call_sends_zero_stub_requests`](../tests/test_tool_calls.py#L499), [`test_exactly_ten_of_fifty_simultaneous_calls_reach_stub`](../tests/test_tool_calls.py#L508), [`test_quota_survives_gateway_restart_and_reopens_as_a_call_ages_out`](../tests/test_tool_calls.py#L524) | Forbidden calls send zero requests. A burst of 50 allows 10 and returns 40 responses with `429`. The rolling quota survives restart and reopens as admissions age out. |
| **3. Idempotency** | [`test_in_flight_and_completed_replays_return_the_same_stored_result`](../tests/test_tool_calls.py#L563), [`test_key_conflicts_across_tools_and_inputs_but_is_scoped_to_agent`](../tests/test_tool_calls.py#L605), [`test_replay_returns_the_original_result_at_full_quota`](../tests/test_tool_calls.py#L640) | In-flight and completed replays return the original result. Key conflicts return `409` before dispatch. A replay at full quota uses the original admission. |
| **4. Retries** | [`test_retry_recovers_after_5xx_and_timeout_with_one_effect`](../tests/test_tool_calls.py#L183), [`test_final_lookup_recovers_a_commit_without_an_extra_attempt`](../tests/test_tool_calls.py#L206), [`test_retry_budget_exhaustion_is_stored_with_no_effect`](../tests/test_tool_calls.py#L214), [`test_timed_out_attempts_without_a_visible_commit_remain_ambiguous`](../tests/test_tool_calls.py#L224), [`test_tool_4xx_gets_no_retry`](../tests/test_tool_calls.py#L235) | Backoff grows after a `5xx` and a timeout. Attempts reuse one ID and produce one effect. The final lookup can recover a commit, exhausted budgets and ambiguous timeouts are stored, and a tool `4xx` ends retries. |
| **5. Crash safety** | [`test_gateway_restart_recovers_committed_result_without_resending`](../tests/test_tool_calls.py#L243), [`test_gateway_restart_does_not_resend_to_a_tool_without_replay_guarantees`](../tests/test_tool_calls.py#L305), [`test_startup_lookup_miss_allows_only_the_remaining_attempt`](../tests/test_tool_calls.py#L374) | A crash after the replay-safe stub commits recovers the original result with one execution, one lookup, and one durable effect. An interrupted call without replay guarantees ends in `outcome_unknown` without a resend. A startup lookup miss preserves the remaining attempt budget. |
| **6. Tamper-evident audit** | [`test_concurrent_terminal_and_denial_appends_form_one_chain`](../tests/test_audit.py#L69), [`test_terminal_replay_and_denials_have_separate_sanitized_events`](../tests/test_audit.py#L95), [`test_verify_detects_direct_sql_edit`](../tests/test_audit.py#L151), [`test_verify_detects_middle_row_deletion`](../tests/test_audit.py#L161), [`test_audit_insert_failure_rolls_back_terminal_result`](../tests/test_audit.py#L168), [terminal input snapshot and redaction](../tests/test_audit_inputs.py#L36), [invalid audit allowlists](../tests/test_audit_inputs.py#L137) | Concurrent writes form one chain. Denials and replays stay shape-only. Terminal records retain approved safe values from admission across policy changes. The verifier reports the first tampered or missing interior record. An audit insert failure rolls back the terminal result. |
| **7. Concurrency controls** | [burst and ingress cap](../tests/test_tool_control.py#L68), [crash releases slots](../tests/test_tool_control.py#L120), [one half-open probe](../tests/test_tool_control.py#L160), [retry slot admission](../tests/test_tool_control.py#L201), [healthy call under row contention](../tests/test_tool_control.py#L222), [breaker-query timeout recovery](../tests/test_tool_control.py#L235) | Five of 20 calls reach the stub at a cap of five. Ingress expiry sends no tool request, and returning a pooled lease releases its operation lock. Gateway death releases its slots. Exactly one probe runs after cooldown, and retries acquire a fresh slot. Healthy calls with a zero failure count complete under a held breaker-row lock. Timeouts settle the original operation and release the execution slot. |
| **8. Safety filters** | [URL types and private addresses](../tests/test_tool_filters.py#L53), [DNS answers](../tests/test_tool_filters.py#L75), [nested URLs](../tests/test_tool_filters.py#L85), [output masking](../tests/test_tool_filters.py#L96), [input limits and injection](../tests/test_tool_filters.py#L124), [output validation](../tests/test_tool_filters.py#L140), [invalid policy](../tests/test_tool_filters.py#L160), [default limits before lookup](../tests/test_tool_filters.py#L181), [authorized replay during DNS failure](../tests/test_tool_filters.py#L211) | URL-valued strings in nested objects and arrays are checked, including DNS answers. Default limits block oversized or deeply nested bodies before registry lookup. New calls apply input filters, and authorized matching replays return the stored outcome when DNS or current input filters would block a new call. Masked results survive replay, and unsafe outputs and invalid policy fail closed. Free-text URL coverage remains unconfirmed. |
| **9. Background calls and webhooks** | [`test_running_background_call_recovers_after_gateway_restart`](../tests/test_background.py#L105), [`test_private_webhook_is_denied_before_any_execution`](../tests/test_background.py#L144), [`test_destructive_background_call_keeps_the_approval_gate`](../tests/test_background.py#L150), [`test_webhook_redelivers_after_restart_with_same_signed_body`](../tests/test_background.py#L168) | A restarted worker recovers the original result and only the owner can poll. Private callbacks are blocked before admission. Destructive background jobs wait for approval. Webhook redelivery reuses its ID and body, and the signature rejects a one-byte modification. |
| **10. Human approval** | [`test_requester_cannot_self_approve_even_with_approver_role`](../tests/test_approvals.py#L58), [`test_pending_call_survives_restart_and_expires_without_dispatch`](../tests/test_approvals.py#L78), [`test_seeded_approver_dispatches_once_even_when_two_decisions_race`](../tests/test_approvals.py#L108), [`test_seeded_approver_can_reject_without_dispatch`](../tests/test_approvals.py#L135) | Self-approval is denied even with approver membership. Pending requests survive restart. Rejection and expiry make zero execution attempts. Two concurrent decisions result in one valid approval and one execution. |
| **12. Audit at scale** | [`test_checkpoint_does_not_hide_deletion_of_newest_row`](../tests/test_audit_scale.py#L38), [`test_historical_edit_invalidates_checkpoint_even_during_verification`](../tests/test_audit_scale.py#L60), [`test_truncate_invalidates_checkpoint_in_same_transaction`](../tests/test_audit_scale.py#L102), [`test_snapshot_verification_checks_only_new_rows_during_concurrent_append`](../tests/test_audit_scale.py#L117), [`test_filtered_cursor_keeps_its_window_during_concurrent_appends`](../tests/test_audit_scale.py#L150) | Verification detects suffix deletion and historical edits, and an in-flight check cannot restore an invalidated checkpoint. Truncation invalidates it in the mutation transaction. Concurrent appends preserve the verification snapshot and filtered page window. |

### Build-spec integration checks

| Check | Compose test | Verified behavior |
| --- | --- | --- |
| **3** | [Flaky batch with backoff](../tests/test_build_spec.py#L69) | Three of ten named flaky calls fail their first attempt. Retries back off under the same operation ID, and all ten calls have durable terminal results. |
| **4** | [Slow timeout with a concurrent fast call](../tests/test_build_spec.py#L113) | A fast call completes while the named slow call is still held. The slow attempt times out and has a terminal failed result. |
| **16** | [Background crash and webhook redelivery](../tests/test_build_spec.py#L142) | The gateway dies while the committed background tool request is still running. The restart recovers it with one execution and one lookup. A receiver failure forces redelivery with the same delivery ID and body. |
| **20** | [Delete the newest three audit rows](../tests/test_build_spec.py#L205) | A verified checkpoint is invalidated after the newest three rows are deleted. The verifier reports the first missing sequence. |

The crash tests cover the interval after the tool applies its effect and before the gateway commits its result. Separate crash tests before dispatch and after the gateway commit remain follow-up work. The [README](../README.md#performance-status) records the benchmark results and production follow-ups.
