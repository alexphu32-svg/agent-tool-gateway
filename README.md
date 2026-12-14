# Agent Tool Gateway: solo online build

You build a backend service **from scratch**, on your own, in one online session of about 3½–4 hours. We stay on the Google Meet call with you the whole time. There's no starter code. You get this brief, three empty templates, and an empty repo.

**In numbers:** 13 features worth 100 points. Points count only for features a test proves. Nobody is expected to reach 100, and in this time frame that's even more true.

Use AI coding tools as much as you like. We're testing how you direct and check them, and whether what you ship is correct and proven.

## What's in this folder

| File | What it is | Time |
|---|---|---|
| `brief/1-overview.md` | What you're building, the schedule, the rules | 10 min |
| `brief/2-build-spec.md` | What the service must do, and how we'll check it | 15 min |
| `brief/3-session.md` | How the online session works: the call, the chat, check-ins | 5 min |
| `docs/DESIGN.md` | Template for your design note, due at T+0:45 | — |
| `docs/API.md` | Template for your API reference. We use it to run our checks. | — |
| `docs/AI-LOG.md` | Template for your AI log. Fill it in as you go. | — |

Copy the `docs/` folder into your repo and fill the templates in there.

Times are given as **T+h:mm** from the moment we start the call.

## Your first 45 minutes

| Time | Do this |
|---|---|
| T+0:00–0:30 | Read the three brief files in order. Post questions in the Meet chat as they come up. |
| T+0:30–0:45 | Write `docs/DESIGN.md`: one page of bullets, not polished prose. Commit it and say "design in" in the chat. |
| T+0:45 | Short check-in: you walk us through the design note on screen share, 5–10 minutes. |
| After the check-in | Set up the project and build. |

Design first, code second. Don't start the project setup before your design note is in.

## What you need on your machine

- A stable connection, Google Meet in a browser, and a working mic and camera
- Screen sharing allowed for your browser (check this before the session)
- Docker Desktop, running
- Git, and access to the repo we share with you
- Your editor, plus Python 3.11 or later if you want to run code outside Docker
- Your AI coding tool, for example Claude Code. Use it freely, but not in the final live session.

## What your first working setup should have

Before you start on features, get to this point and commit it:

- **One command starts everything:** your gateway, Postgres and your stub tools.
- **A health endpoint**, so you can see it's up.
- **One command runs your tests.**
- **Settings come from environment variables:** database address, timeouts, retry count, rate limit.

Keep this to about 20–30 minutes. Time is tight.

## How to run

From this directory with Docker Desktop running, start FastAPI, Postgres, and the shared HTTP stub service:

```sh
docker compose up --build --wait
```

The gateway is available at `http://localhost:8000/health`. It returns `200` when Postgres answers and `503` when the database check fails. Compose accepts environment overrides from the shell or a local `.env` file. `GATEWAY_PORT` defaults to `8000`, and `RATE_LIMIT_PER_MINUTE` defaults to `10`. Tool retries use `TOOL_TIMEOUT_SECONDS` (default `2`), `TOOL_MAX_ATTEMPTS` including the first attempt (default `3`), and `TOOL_RETRY_BASE_SECONDS` (default `0.2`). The backoff doubles up to five seconds.

## How to test

With the stack running, execute the smoke test:

```sh
docker compose exec -T gateway python -m unittest discover -s tests
```

The smoke tests check gateway health, call all five named stubs, and verify request ID and tool latency logging. The tool-call tests use the default quota and retry settings. They cover registration, schema and permission denials, concurrent admission, quota persistence across a gateway restart, idempotent replays and conflicts, and scripted retry and timeout outcomes.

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

## What you hand in at the end

- Your repo, pushed, with its full git history
- Everything starts with one command
- Tests pass with one command
- `docs/DESIGN.md`, `docs/API.md` and `docs/AI-LOG.md`, filled in
- A `README.md` of your own, with these sections:
  - **How to run**
  - **How to test**
  - **Decisions and trade-offs**
  - **What I cut, and why**
  - **Performance numbers:** what you measured and how (or why you skipped it)
  - **What I'd do before production**

Short bullets are fine for every section.

Start with [`brief/1-overview.md`](brief/1-overview.md).
