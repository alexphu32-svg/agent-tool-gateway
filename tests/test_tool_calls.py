import json
import socket
import subprocess
import sys
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from os import environ
from signal import SIGKILL
from threading import Barrier, Event
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from gateway import DEMO_SCHEMA, connect_db
from settings import settings


GATEWAY_URL = "http://127.0.0.1:8000"


def stub_counts():
    url = f"{settings.stub_url.rstrip('/')}/_test/request-count"
    with urlopen(url, timeout=5) as response:
        return json.load(response)


def request_count():
    return stub_counts()["requests"]


def demo_call(tool_input, agent_id="agent-demo", gateway_url=GATEWAY_URL, *, key=None, tool="demo"):
    return Request(
        f"{gateway_url}/tools/{tool}/calls",
        data=json.dumps(tool_input).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Agent-ID": agent_id,
            "Idempotency-Key": key if key is not None else uuid4().hex,
        },
        method="POST",
    )


def call_status(request):
    try:
        with urlopen(request, timeout=15) as response:
            return response.status
    except HTTPError as response:
        with response:
            return response.code


def successful_response(request):
    with urlopen(request, timeout=5) as response:
        return response.status, response.read()


def stub_script_request(reference, method="GET", steps=None):
    url = f"{settings.stub_url.rstrip('/')}/_test/scripts/{reference}"
    data = None if steps is None else json.dumps(steps).encode()
    return Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)


def registration_request(registration):
    return Request(
        f"{GATEWAY_URL}/tools",
        data=json.dumps(registration).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def set_stub_hold(reference, method):
    url = f"{settings.stub_url.rstrip('/')}/_test/held-references/{reference}"
    with urlopen(Request(url, method=method), timeout=5):
        pass


def remove_test_agent(agent_id):
    with connect_db() as connection:
        connection.execute("DELETE FROM tool_calls WHERE agent_id = %s", (agent_id,))
        connection.execute("DELETE FROM tool_admissions WHERE agent_id = %s", (agent_id,))
        connection.execute("DELETE FROM tool_permissions WHERE agent_id = %s", (agent_id,))


def remove_test_tool(tool):
    with connect_db() as connection:
        connection.execute("DELETE FROM tools WHERE name = %s", (tool,))


def terminal_audit_events(operation_id):
    with connect_db() as connection:
        return [row["event"] for row in connection.execute(
            """
            SELECT event FROM audit_events
            WHERE event->>'operation_id' = %s AND event->>'type' = 'operation_terminal'
            """,
            (operation_id,),
        )]


@contextmanager
def running_gateway(port, *, stdout=subprocess.DEVNULL, stderr=None, launcher=None, **settings_overrides):
    command = ["-m", "uvicorn", "gateway:app", "--port", str(port), "--log-level", "warning", "--no-access-log"]
    if launcher is not None:
        command = ["-c", launcher, str(port)]
    process = subprocess.Popen(
        [sys.executable, *command],
        env={**environ, **settings_overrides},
        stdout=stdout, stderr=stderr,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = monotonic() + 10
        while monotonic() < deadline and process.poll() is None:
            try:
                with urlopen(f"{base_url}/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except HTTPError as response:
                response.close()
            except (URLError, TimeoutError):
                pass
            sleep(0.05)
        else:
            raise RuntimeError("The test gateway did not become ready.")
        yield base_url, process
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class ToolCallTest(unittest.TestCase):
    def grant_test_permission(self, tool="demo", *, agent_id=None):
        agent_id = agent_id or f"test-{uuid4().hex}"
        with connect_db() as connection:
            connection.execute(
                "INSERT INTO tool_permissions (agent_id, tool_name) VALUES (%s, %s)",
                (agent_id, tool),
            )
        self.addCleanup(remove_test_agent, agent_id)
        return agent_id

    def scripted_call(self, steps, gateway_url=GATEWAY_URL, *, key=None, agent_id=None):
        reference = f"script-{uuid4().hex}"
        with urlopen(stub_script_request(reference, "PUT", steps), timeout=5):
            pass
        self.addCleanup(successful_response, stub_script_request(reference, "DELETE"))
        return reference, demo_call(
            {"reference": reference}, agent_id or self.grant_test_permission(), gateway_url, key=key
        )

    def scripted_result(self, request):
        budget = settings.tool_max_attempts * (settings.tool_timeout_seconds + 5) + 10
        try:
            response = urlopen(request, timeout=budget)
        except HTTPError as error:
            response = error
        with response:
            return response.code if isinstance(response, HTTPError) else response.status, json.load(response)

    def assert_script_attempts(self, reference, operation_id, count):
        _, body = successful_response(stub_script_request(reference))
        attempts = json.loads(body)
        self.assertEqual([attempt["operation_id"] for attempt in attempts], [operation_id] * count)
        return [attempt["received_at"] for attempt in attempts]

    def assert_stub_effects(self, operation_id, count):
        with connect_db() as connection:
            effects = connection.execute(
                "SELECT count(*) AS effects FROM stub_operations WHERE operation_id = %s", (operation_id,)
            ).fetchone()["effects"]
        self.assertEqual(effects, count)

    def test_retry_recovers_after_5xx_and_timeout_with_one_effect(self):
        reference, request = self.scripted_call(["unavailable", "commit_timeout", "success"])
        status, body = self.scripted_result(request)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], {"reference": reference, "status": "applied"})
        operation_id = body["operation_id"]
        first, second, third = self.assert_script_attempts(reference, operation_id, 3)
        base_delay = settings.tool_retry_base_seconds
        self.assertGreaterEqual(second - first, base_delay - 0.01)
        self.assertGreaterEqual(third - second, settings.tool_timeout_seconds + min(2 * base_delay, 5) - 0.02)
        self.assert_stub_effects(operation_id, 1)

        changed_input = Request(
            f"{settings.stub_url.rstrip('/')}/invoke",
            data=b'{"tool":"demo","input":{"reference":"changed"}}',
            headers={"Content-Type": "application/json", "X-Operation-ID": operation_id},
            method="POST",
        )
        status, conflict = self.scripted_result(changed_input)
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "operation_conflict")
        self.assert_stub_effects(operation_id, 1)

    def test_final_lookup_recovers_a_commit_without_an_extra_attempt(self):
        reference, request = self.scripted_call(["commit_unavailable"] * settings.tool_max_attempts)
        status, body = self.scripted_result(request)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"], {"reference": reference, "status": "applied"})
        self.assert_script_attempts(reference, body["operation_id"], settings.tool_max_attempts)
        self.assert_stub_effects(body["operation_id"], 1)

    def test_retry_budget_exhaustion_is_stored_with_no_effect(self):
        reference, request = self.scripted_call(["unavailable"] * settings.tool_max_attempts)
        status, body = self.scripted_result(request)
        self.assertEqual(status, 502)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"]["code"], "retries_exhausted")
        self.assertEqual(self.scripted_result(request), (status, body))
        self.assert_script_attempts(reference, body["operation_id"], settings.tool_max_attempts)
        self.assert_stub_effects(body["operation_id"], 0)

    def test_timed_out_attempts_without_a_visible_commit_remain_ambiguous(self):
        reference, request = self.scripted_call(["timeout"] * settings.tool_max_attempts)
        status, body = self.scripted_result(request)
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "outcome_unknown")
        self.assertEqual(self.scripted_result(request), (status, body))
        received_at = self.assert_script_attempts(reference, body["operation_id"], settings.tool_max_attempts)
        for first, second in zip(received_at, received_at[1:]):
            self.assertGreaterEqual(second - first, settings.tool_timeout_seconds - 0.02)
        self.assert_stub_effects(body["operation_id"], 0)

    def test_tool_4xx_gets_no_retry(self):
        reference, request = self.scripted_call(["reject", "success"])
        status, body = self.scripted_result(request)
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "tool_rejected")
        self.assert_script_attempts(reference, body["operation_id"], 1)
        self.assert_stub_effects(body["operation_id"], 0)

    def test_gateway_restart_recovers_committed_result_without_resending(self):
        agent_id = self.grant_test_permission()
        key = uuid4().hex
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        with ThreadPoolExecutor(max_workers=1) as pool:
            with running_gateway(port, TOOL_TIMEOUT_SECONDS="60") as (gateway_url, process):
                before = stub_counts()
                reference, request = self.scripted_call(
                    ["commit_timeout"], gateway_url, key=key, agent_id=agent_id
                )
                initial = pool.submit(self.scripted_result, request)
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    with connect_db() as connection:
                        committed = connection.execute(
                            """
                            SELECT saved.operation_id, saved.attempt_count, saved.response_status,
                                   effect.execution_body
                            FROM tool_calls AS saved JOIN stub_operations AS effect USING (operation_id)
                            WHERE saved.agent_id = %s AND saved.idempotency_key = %s
                            """,
                            (agent_id, key),
                        ).fetchone()
                    if committed is not None:
                        break
                    sleep(0.02)
                else:
                    self.fail("The stub did not commit the held operation.")

                operation_id = committed["operation_id"]
                self.assertEqual(committed["attempt_count"], 1)
                self.assertIsNone(committed["response_status"])
                self.assertEqual(terminal_audit_events(operation_id), [])
                self.assertFalse(initial.done())
                process.kill()
                self.assertEqual(process.wait(timeout=5), -SIGKILL)
                with self.assertRaises(ConnectionError):
                    initial.result(timeout=5)

        self.assertEqual(stub_counts(), {"requests": before["requests"] + 1, "lookups": before["lookups"]})
        with running_gateway(port):
            after_recovery = {"requests": before["requests"] + 1, "lookups": before["lookups"] + 1}
            self.assertEqual(stub_counts(), after_recovery)
            status, body = successful_response(request)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {
                "operation_id": operation_id,
                "status": "succeeded",
                "result": committed["execution_body"],
            })
            self.assertEqual(stub_counts(), after_recovery)
        events = terminal_audit_events(operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "succeeded")
        self.assertEqual(events[0]["http_status"], 200)
        self.assertEqual(events[0]["attempt_count"], 1)
        self.assert_script_attempts(reference, operation_id, 1)
        self.assert_stub_effects(operation_id, 1)

    def test_gateway_restart_does_not_resend_to_a_tool_without_replay_guarantees(self):
        executions = []
        lookups = []
        applied, release = Event(), Event()

        class NonReplayableTool(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                executions.append(self.headers["X-Operation-ID"])
                applied.set()
                release.wait()

            def do_GET(self):
                lookups.append(self.path)
                self.send_error(404)

        tool = f"test-tool-{uuid4().hex}"
        key = uuid4().hex
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        with ThreadingHTTPServer(("127.0.0.1", 0), NonReplayableTool) as server, ThreadPoolExecutor(2) as pool:
            serving = pool.submit(server.serve_forever)
            try:
                self.addCleanup(remove_test_tool, tool)
                status, _ = successful_response(registration_request({
                    "name": tool,
                    "url": f"http://127.0.0.1:{server.server_port}/invoke",
                    "input_schema": DEMO_SCHEMA,
                }))
                self.assertEqual(status, 201)
                agent_id = self.grant_test_permission(tool)
                with running_gateway(port, TOOL_TIMEOUT_SECONDS="60") as (gateway_url, process):
                    request = demo_call({"reference": key}, agent_id, gateway_url, key=key, tool=tool)
                    initial = pool.submit(self.scripted_result, request)
                    self.assertTrue(applied.wait(timeout=10), "The tool did not apply the held request.")
                    [operation_id] = executions
                    self.assertFalse(initial.done())
                    process.kill()
                    self.assertEqual(process.wait(timeout=5), -SIGKILL)
                    with self.assertRaises(ConnectionError):
                        initial.result(timeout=5)

                with running_gateway(port):
                    with connect_db() as connection:
                        saved = connection.execute(
                            "SELECT response_status, response_body FROM tool_calls WHERE operation_id = %s",
                            (operation_id,),
                        ).fetchone()
                    self.assertEqual(saved["response_status"], 502)
                    body = json.loads(saved["response_body"])
                    self.assertEqual(body["operation_id"], operation_id)
                    self.assertEqual(body["status"], "failed")
                    self.assertEqual(body["error"]["code"], "outcome_unknown")
                    self.assertEqual(self.scripted_result(request), (502, body))
                events = terminal_audit_events(operation_id)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["status"], "failed")
                self.assertEqual(events[0]["http_status"], 502)
                self.assertEqual(events[0]["reason"], "outcome_unknown")
                self.assertEqual(events[0]["attempt_count"], 1)
                self.assertEqual(executions, [operation_id])
                self.assertEqual(lookups, [])
            finally:
                release.set()
                server.shutdown()
                serving.result(timeout=5)

    def test_startup_lookup_miss_allows_only_the_remaining_attempt(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        agent_id = self.grant_test_permission()
        key, operation_id = uuid4().hex, f"op_{uuid4().hex}"
        reference, request = self.scripted_call(
            ["unavailable", "success"], f"http://127.0.0.1:{port}", key=key, agent_id=agent_id
        )
        with connect_db() as connection:
            connection.execute(
                """
                INSERT INTO tool_calls
                    (agent_id, idempotency_key, tool_name, canonical_input, operation_id, dispatch_url, attempt_count)
                SELECT %s, %s, name, %s, %s, url, 1 FROM tools WHERE name = 'demo'
                """,
                (agent_id, key, json.dumps({"reference": reference}, separators=(",", ":")), operation_id),
            )
        before = stub_counts()
        with running_gateway(port, TOOL_MAX_ATTEMPTS="2"):
            status, body = self.scripted_result(request)
            self.assertEqual(status, 502)
            self.assertEqual(body["operation_id"], operation_id)
            self.assertEqual(body["error"]["code"], "outcome_unknown")
        self.assertEqual(stub_counts(), {"requests": before["requests"] + 1, "lookups": before["lookups"] + 2})
        _, attempts = successful_response(stub_script_request(reference))
        [attempt] = json.loads(attempts)
        self.assertEqual(attempt["operation_id"], operation_id)
        self.assertEqual(attempt["lookups"], before["lookups"] + 1)
        self.assert_stub_effects(operation_id, 0)

    def test_seeded_tool_is_listed_and_executes_once(self):
        with urlopen(f"{GATEWAY_URL}/tools", timeout=5) as response:
            self.assertEqual(response.status, 200)
            tools = json.load(response)["tools"]
        demo = next(tool for tool in tools if tool["name"] == "demo")
        self.assertEqual(demo["url"], f"{settings.stub_url.rstrip('/')}/invoke")
        self.assertIn("reference", demo["input_schema"]["required"])
        with connect_db() as connection:
            seeded_permission = connection.execute(
                "SELECT 1 FROM tool_permissions WHERE agent_id = 'agent-demo' AND tool_name = 'demo'"
            ).fetchone()
        self.assertIsNotNone(seeded_permission)

        agent_id = self.grant_test_permission()
        before = request_count()
        with urlopen(demo_call({"reference": "example-123"}, agent_id), timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers["X-Request-ID"])
            body = json.load(response)
        self.assertTrue(body["operation_id"].startswith("op_"))
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["result"], {"reference": "example-123", "status": "applied"})
        self.assertEqual(request_count(), before + 1)

    def test_registered_tool_is_listed_and_callable_with_permission(self):
        tool = f"test-tool-{uuid4().hex}"
        registration = {
            "name": tool,
            "url": f"{settings.stub_url.rstrip('/')}/invoke",
            "input_schema": DEMO_SCHEMA,
        }
        self.addCleanup(remove_test_tool, tool)
        status, body = successful_response(registration_request(registration))
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body), registration)

        status, body = successful_response(f"{GATEWAY_URL}/tools")
        self.assertEqual(status, 200)
        self.assertIn(registration, json.loads(body)["tools"])

        agent_id = f"test-{uuid4().hex}"
        before = request_count()
        tool_input = {"reference": "registered-tool"}
        self.assertEqual(call_status(demo_call(tool_input, agent_id, tool=tool)), 403)
        self.assertEqual(request_count(), before)

        self.grant_test_permission(tool, agent_id=agent_id)
        status, body = successful_response(demo_call(tool_input, agent_id, tool=tool))
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["result"], {"reference": "registered-tool", "status": "applied"})
        self.assertEqual(request_count(), before + 1)

    def test_registration_rejects_invalid_fields(self):
        registration = {
            "name": f"test-tool-{uuid4().hex}",
            "url": f"{settings.stub_url.rstrip('/')}/invoke",
            "input_schema": DEMO_SCHEMA,
        }
        self.addCleanup(remove_test_tool, registration["name"])
        for field, value in (("name", ""), ("url", "/invoke"), ("input_schema", {"type": "invalid"})):
            with self.subTest(field=field):
                request = registration_request({**registration, field: value})
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(request, timeout=5).close()
                with invalid.exception as response:
                    self.assertEqual(response.code, 422)
                    self.assertEqual(json.load(response)["error"]["code"], "invalid_registration")

    def test_duplicate_registration_preserves_existing_tool(self):
        _, body = successful_response(f"{GATEWAY_URL}/tools")
        demo = next(tool for tool in json.loads(body)["tools"] if tool["name"] == "demo")
        request = registration_request({**demo, "input_schema": True})
        with self.assertRaises(HTTPError) as duplicate:
            urlopen(request, timeout=5).close()
        with duplicate.exception as response:
            self.assertEqual(response.code, 409)
            self.assertEqual(json.load(response)["error"]["code"], "tool_already_registered")
        _, body = successful_response(f"{GATEWAY_URL}/tools")
        self.assertIn(demo, json.loads(body)["tools"])

    def test_schema_rejection_sends_zero_stub_requests(self):
        before = request_count()
        with self.assertRaises(HTTPError) as rejected:
            urlopen(demo_call({"reference": 123}), timeout=5).close()
        with rejected.exception as response:
            self.assertEqual(response.code, 422)
            body = json.load(response)
        self.assertEqual(body["error"]["code"], "schema_invalid")
        self.assertEqual(body["error"]["field"], "/reference")
        self.assertNotIn("operation_id", body)
        self.assertEqual(request_count(), before)

    def test_forbidden_call_sends_zero_stub_requests(self):
        before = request_count()
        with self.assertRaises(HTTPError) as denied:
            urlopen(demo_call({"reference": "denied"}, f"unseeded-{uuid4().hex}"), timeout=5).close()
        with denied.exception as response:
            self.assertEqual(response.code, 403)
            self.assertEqual(json.load(response)["error"]["code"], "forbidden")
        self.assertEqual(request_count(), before)

    def test_exactly_ten_of_fifty_simultaneous_calls_reach_stub(self):
        agent_id = self.grant_test_permission()
        workers = 50
        start = Barrier(workers)

        def call(index):
            request = demo_call({"reference": f"burst-{index}"}, agent_id)
            start.wait(timeout=10)
            return call_status(request)

        before = request_count()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = Counter(pool.map(call, range(workers)))
        self.assertEqual(statuses, {200: 10, 429: 40})
        self.assertEqual(request_count(), before + 10)

    def test_quota_survives_gateway_restart_and_reopens_as_a_call_ages_out(self):
        agent_id = self.grant_test_permission()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        before = request_count()
        with running_gateway(port) as (gateway_url, _):
            for index in range(10):
                request = demo_call({"reference": f"restart-{index}"}, agent_id, gateway_url)
                self.assertEqual(call_status(request), 200)
        self.assertEqual(request_count(), before + 10)

        with running_gateway(port) as (gateway_url, _):
            request = demo_call({"reference": "after-restart"}, agent_id, gateway_url)
            with self.assertRaises(HTTPError) as limited:
                urlopen(request, timeout=5).close()
            with limited.exception as response:
                self.assertEqual(response.code, 429)
                self.assertEqual(json.load(response)["error"]["code"], "rate_limited")
                self.assertIn(int(response.headers["Retry-After"]), range(1, 61))
            self.assertEqual(request_count(), before + 10)

            # Move just this test's oldest admission past the window without waiting a minute.
            with connect_db() as connection:
                connection.execute(
                    """
                    UPDATE tool_admissions SET admitted_at = clock_timestamp() - interval '61 seconds'
                    WHERE ctid = (
                        SELECT ctid FROM tool_admissions
                        WHERE agent_id = %s AND tool_name = 'demo' ORDER BY admitted_at LIMIT 1
                    )
                    """,
                    (agent_id,),
                )
            self.assertEqual(call_status(demo_call({"reference": "slot-open"}, agent_id, gateway_url)), 200)
            self.assertEqual(call_status(demo_call({"reference": "full-again"}, agent_id, gateway_url)), 429)
            self.assertEqual(request_count(), before + 11)

    def test_in_flight_and_completed_replays_return_the_same_stored_result(self):
        agent_id = self.grant_test_permission()
        reference = f"held-{uuid4().hex}"
        key = uuid4().hex
        before = request_count()
        duplicate_started = Event()

        def call():
            return successful_response(demo_call({"reference": reference}, agent_id, key=key))

        def duplicate_call():
            duplicate_started.set()
            return call()

        set_stub_hold(reference, "PUT")
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                original = pool.submit(call)
                deadline = monotonic() + 1.5
                while request_count() == before and monotonic() < deadline:
                    sleep(0.02)
                self.assertEqual(request_count(), before + 1)
                self.assertFalse(original.done())

                duplicate = pool.submit(duplicate_call)
                self.assertTrue(duplicate_started.wait(timeout=1))
                with self.assertRaises(TimeoutError):
                    duplicate.result(timeout=0.3)
                self.assertEqual(request_count(), before + 1)
            finally:
                set_stub_hold(reference, "DELETE")
            original_result = original.result(timeout=5)
            self.assertEqual(duplicate.result(timeout=5), original_result)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with running_gateway(port) as (gateway_url, _):
            replay = demo_call({"reference": reference}, agent_id, gateway_url, key=key)
            self.assertEqual(successful_response(replay), original_result)
        self.assertEqual(request_count(), before + 1)

    def test_key_conflicts_across_tools_and_inputs_but_is_scoped_to_agent(self):
        agent_id = self.grant_test_permission()
        other_agent = self.grant_test_permission()
        other_tool = f"test-tool-{uuid4().hex}"
        with connect_db() as connection:
            connection.execute(
                "INSERT INTO tools SELECT %s, url, input_schema FROM tools WHERE name = 'demo'",
                (other_tool,),
            )
            connection.execute(
                "INSERT INTO tool_permissions (agent_id, tool_name) VALUES (%s, %s)",
                (agent_id, other_tool),
            )
        self.addCleanup(remove_test_tool, other_tool)

        key = uuid4().hex
        tool_input = {"reference": "original"}
        before = request_count()
        original = successful_response(demo_call(tool_input, agent_id, key=key))
        conflicts = (
            demo_call({"reference": "changed"}, agent_id, key=key),
            demo_call(tool_input, agent_id, key=key, tool=other_tool),
        )
        for request in conflicts:
            with self.assertRaises(HTTPError) as conflict:
                urlopen(request, timeout=5).close()
            with conflict.exception as response:
                self.assertEqual(response.code, 409)
                self.assertEqual(json.load(response)["error"]["code"], "idempotency_conflict")
        self.assertEqual(request_count(), before + 1)

        independent = successful_response(demo_call(tool_input, other_agent, key=key))
        self.assertNotEqual(json.loads(independent[1])["operation_id"], json.loads(original[1])["operation_id"])
        self.assertEqual(request_count(), before + 2)

    def test_replay_returns_the_original_result_at_full_quota(self):
        agent_id = self.grant_test_permission()
        key = uuid4().hex
        tool_input = {"reference": "replay-at-capacity"}
        before = request_count()
        original = successful_response(demo_call(tool_input, agent_id, key=key))
        for index in range(9):
            self.assertEqual(call_status(demo_call({"reference": f"fill-{index}"}, agent_id)), 200)

        self.assertEqual(call_status(demo_call(tool_input, agent_id)), 429)
        self.assertEqual(successful_response(demo_call(tool_input, agent_id, key=key)), original)
        self.assertEqual(call_status(demo_call(tool_input, agent_id)), 429)
        self.assertEqual(request_count(), before + 10)
