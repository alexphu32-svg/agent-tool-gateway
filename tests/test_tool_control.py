import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import islice
from signal import SIGKILL
from tempfile import TemporaryFile
from time import monotonic, sleep
from uuid import uuid4

from database import connect_db
from gateway import DEMO_SCHEMA, STUB_INVOKE_URL
from test_audit import request_json
from test_tool_calls import (
    demo_call,
    registration_request,
    remove_test_agent,
    remove_test_tool,
    request_count,
    running_gateway,
    set_stub_hold,
    stub_script_request,
    successful_response,
    terminal_audit_events,
)


def gateway_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def circuit_state(tool):
    with connect_db() as connection:
        return connection.execute(
            "SELECT failures, opened_until FROM tool_circuits WHERE tool_name = %s", (tool,)
        ).fetchone()


class ToolControlTest(unittest.TestCase):
    def register_tool(self, cap):
        tool, agent = f"control-{uuid4().hex}", f"control-agent-{uuid4().hex}"
        registration = {
            "name": tool, "url": STUB_INVOKE_URL, "input_schema": DEMO_SCHEMA, "concurrency_limit": cap,
        }
        self.addCleanup(remove_test_tool, tool)
        status, _, body = request_json(registration_request(registration))
        self.assertEqual((status, body), (201, registration))
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_permissions VALUES (%s, %s)", (agent, tool))
        self.addCleanup(remove_test_agent, agent)
        return tool, agent

    def wait_until(self, check):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            result = check()
            if result:
                return result
            sleep(0.02)
        self.fail("The expected tool state did not become visible.")

    def assert_denied(self, outcome, code):
        status, _, body = outcome
        self.assertEqual((status, body.get("error", {}).get("code")), (503, code))

    def test_twenty_call_burst_admits_five_without_queueing(self):
        tool, agent = self.register_tool(5)
        reference = f"cap-{uuid4().hex}"
        with running_gateway(gateway_port(), TOOL_TIMEOUT_SECONDS="30", RATE_LIMIT_PER_MINUTE="25") as (url, _):
            before = request_count()
            set_stub_hold(reference, "PUT")
            with ThreadPoolExecutor(20) as pool:
                futures = [pool.submit(request_json, demo_call({"reference": reference}, agent, url, tool=tool))
                           for _ in range(20)]
                try:
                    denied = list(islice(as_completed(futures, timeout=10), 15))
                    for future in denied:
                        self.assert_denied(future.result(), "tool_busy")
                    self.wait_until(lambda: request_count() >= before + 5)
                    self.assertEqual(request_count(), before + 5)
                    self.assertEqual(sum(future.done() for future in futures), 15)
                finally:
                    set_stub_hold(reference, "DELETE")
                self.assertEqual([future.result()[0] for future in futures if future not in denied], [200] * 5)
            self.assertEqual(request_count(), before + 5)

        with running_gateway(
            gateway_port(), TOOL_TIMEOUT_SECONDS="30", GATEWAY_MAX_IN_FLIGHT="1",
            GATEWAY_MAX_QUEUED="1", GATEWAY_QUEUE_TIMEOUT_SECONDS="0.2", DB_POOL_MAX_CONNECTIONS="1",
            RATE_LIMIT_PER_MINUTE="25",
        ) as (url, _):
            before = request_count()
            set_stub_hold(reference, "PUT")
            with ThreadPoolExecutor(1) as pool:
                held = pool.submit(request_json, demo_call({"reference": reference}, agent, url, tool=tool))
                try:
                    self.wait_until(lambda: request_count() == before + 1)
                    blocked = demo_call({"reference": "ingress-timeout"}, agent, url, tool=tool)
                    self.assert_denied(request_json(blocked), "gateway_busy")
                    self.assertEqual(request_count(), before + 1)
                finally:
                    set_stub_hold(reference, "DELETE")
                status, _, result = held.result()
                self.assertEqual(status, 200)

            # With a one-session pool, reusing the session must not retain its operation lock.
            operation = result["operation_id"]
            self.assertEqual(request_json(demo_call({"reference": "reused"}, agent, url, tool=tool))[0], 200)

            def lock_released():
                with connect_db() as connection:
                    return connection.execute(
                        "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS released", (operation,),
                    ).fetchone()["released"]

            self.wait_until(lock_released)

    def test_gateway_crash_releases_a_slot_shared_with_other_gateways(self):
        tool, agent = self.register_tool(1)
        reference, key = f"cap-crash-{uuid4().hex}", uuid4().hex
        script = stub_script_request(reference, "PUT", ["commit_timeout"])
        successful_response(script)
        self.addCleanup(successful_response, stub_script_request(reference, "DELETE"))
        port = gateway_port()

        def committed():
            with connect_db() as connection:
                return connection.execute(
                    """
                    SELECT saved.operation_id FROM tool_calls AS saved JOIN stub_operations USING (operation_id)
                    WHERE saved.agent_id = %s AND saved.idempotency_key = %s
                    """,
                    (agent, key),
                ).fetchone()

        with ThreadPoolExecutor(1) as pool:
            with running_gateway(port, TOOL_TIMEOUT_SECONDS="30") as (url, process):
                original = demo_call({"reference": reference}, agent, url, key=key, tool=tool)
                before = request_count()
                pending = pool.submit(request_json, original)
                operation = self.wait_until(committed)
                another = demo_call({"reference": f"busy-{reference}"}, agent, tool=tool)
                self.assert_denied(request_json(another), "tool_busy")
                self.assertEqual(request_count(), before + 1)
                self.assertFalse(pending.done())
                process.kill()
                self.assertEqual(process.wait(timeout=5), -SIGKILL)
                with self.assertRaises(ConnectionError):
                    pending.result(timeout=5)

        with running_gateway(port) as (url, _):
            status, _, result = request_json(original)
            self.assertEqual((status, result["operation_id"]), (200, operation["operation_id"]))
            fresh = demo_call({"reference": f"after-{reference}"}, agent, url, tool=tool)
            self.assertEqual(request_json(fresh)[0], 200)
        self.assertEqual(request_count(), before + 2)

    def test_open_circuit_blocks_retries_and_allows_one_probe_after_cooldown(self):
        tool, agent = self.register_tool(5)
        bad = f"breaker-fail-{uuid4().hex}"
        successful_response(stub_script_request(bad, "PUT", ["unavailable", "unavailable", "success"]))
        self.addCleanup(successful_response, stub_script_request(bad, "DELETE"))
        with running_gateway(
            gateway_port(), TOOL_TIMEOUT_SECONDS="30", TOOL_BREAKER_FAILURE_THRESHOLD="2",
            TOOL_BREAKER_COOLDOWN_SECONDS="60", RATE_LIMIT_PER_MINUTE="25",
        ) as (url, _):
            before = request_count()
            self.assert_denied(request_json(demo_call({"reference": bad}, agent, url, tool=tool)), "circuit_open")
            self.assertEqual(request_count(), before + 2)
            self.assertIsNotNone(circuit_state(tool)["opened_until"])
            early = demo_call({"reference": "before-cooldown"}, agent, url, tool=tool)
            self.assert_denied(request_json(early), "circuit_open")
            self.assertEqual(request_count(), before + 2)

            with connect_db() as connection:
                connection.execute(
                    "UPDATE tool_circuits SET opened_until = clock_timestamp() - interval '1 second' WHERE tool_name = %s",
                    (tool,),
                )
            probe = f"breaker-probe-{uuid4().hex}"
            set_stub_hold(probe, "PUT")
            with ThreadPoolExecutor(6) as pool:
                contenders = [pool.submit(request_json, demo_call({"reference": probe}, agent, url, tool=tool))
                              for _ in range(6)]
                try:
                    denied = list(islice(as_completed(contenders, timeout=10), 5))
                    for future in denied:
                        self.assert_denied(future.result(), "circuit_open")
                    self.wait_until(lambda: request_count() >= before + 3)
                    self.assertEqual(request_count(), before + 3)
                finally:
                    set_stub_hold(probe, "DELETE")
                self.assertEqual([future.result()[0] for future in contenders if future not in denied], [200])

            self.assertEqual(circuit_state(tool), {"failures": 0, "opened_until": None})
            self.assertEqual(request_json(demo_call({"reference": "closed"}, agent, url, tool=tool))[0], 200)
            self.assertEqual(request_count(), before + 4)

    def test_retry_must_acquire_a_new_slot(self):
        tool, agent = self.register_tool(1)
        failed = f"cap-retry-{uuid4().hex}"
        successful_response(stub_script_request(failed, "PUT", ["unavailable", "success"]))
        self.addCleanup(successful_response, stub_script_request(failed, "DELETE"))
        held = f"cap-held-{uuid4().hex}"
        with running_gateway(gateway_port(), TOOL_TIMEOUT_SECONDS="30", TOOL_RETRY_BASE_SECONDS="4") as (url, _):
            before = request_count()
            set_stub_hold(held, "PUT")
            with ThreadPoolExecutor(2) as pool:
                retrying = pool.submit(request_json, demo_call({"reference": failed}, agent, url, tool=tool))
                try:
                    self.wait_until(lambda: (circuit_state(tool) or {}).get("failures") == 1)
                    holder = pool.submit(request_json, demo_call({"reference": held}, agent, url, tool=tool))
                    self.wait_until(lambda: request_count() >= before + 2)
                    self.assert_denied(retrying.result(timeout=10), "tool_busy")
                    self.assertEqual(request_count(), before + 2)
                finally:
                    set_stub_hold(held, "DELETE")
                self.assertEqual(holder.result()[0], 200)

    def test_healthy_closed_call_finishes_while_breaker_row_is_locked(self):
        tool, agent = self.register_tool(1)
        before = request_count()
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_circuits (tool_name) VALUES (%s)", (tool,))
        with connect_db() as locker:
            locker.execute("SELECT 1 FROM tool_circuits WHERE tool_name = %s FOR UPDATE", (tool,))
            status, _, result = request_json(demo_call({"reference": "healthy"}, agent, tool=tool))
            self.assertEqual(status, 200)
            self.assertEqual(terminal_audit_events(result["operation_id"])[0]["attempt_count"], 1)
        self.assertEqual(request_count(), before + 1)
        self.assertEqual(circuit_state(tool), {"failures": 0, "opened_until": None})

    def test_breaker_query_timeouts_settle_calls_and_release_the_slot(self):
        tool, agent = self.register_tool(1)
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_circuits (tool_name, failures) VALUES (%s, 1)", (tool,))
        with TemporaryFile(mode="w+", encoding="utf-8") as logs:
            with running_gateway(gateway_port(), stdout=logs, DB_POOL_MAX_CONNECTIONS="1") as (url, _):
                before = request_count()
                denied_request = demo_call({"reference": "before-dispatch"}, agent, url, tool=tool)
                with connect_db() as locker:
                    locker.execute("LOCK TABLE tool_circuits IN ACCESS EXCLUSIVE MODE")
                    denied = request_json(denied_request)
                    self.assert_denied(denied, "service_unavailable")
                self.assertEqual(request_count(), before)
                self.assertEqual(request_json(denied_request)[2], denied[2])
                self.assertEqual(terminal_audit_events(denied[2]["operation_id"])[0]["attempt_count"], 0)

                completed_request = demo_call({"reference": "after-dispatch"}, agent, url, tool=tool)
                with connect_db() as locker:
                    locker.execute("SELECT 1 FROM tool_circuits WHERE tool_name = %s FOR UPDATE", (tool,))
                    status, _, completed = request_json(completed_request)
                    self.assertEqual(status, 200)
                    self.assertEqual(completed["result"]["status"], "applied")
                self.assertEqual(request_count(), before + 1)
                self.assertEqual(request_json(completed_request)[2], completed)
                self.assertEqual(terminal_audit_events(completed["operation_id"])[0]["attempt_count"], 1)
                self.assertEqual(circuit_state(tool)["failures"], 1)

                self.assertEqual(request_json(demo_call({"reference": "recovered"}, agent, url, tool=tool))[0], 200)
                self.assertEqual(request_count(), before + 2)
                self.assertEqual(circuit_state(tool), {"failures": 0, "opened_until": None})
            logs.seek(0)
            events = [json.loads(line) for line in logs if line.startswith('{"event":"tool_control_timeout"')]
        self.assertEqual([(event["stage"], event["operation_id"]) for event in events], [
            ("reserve", denied[2]["operation_id"]), ("finish", completed["operation_id"]),
        ])
