import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from signal import SIGKILL
from tempfile import TemporaryFile
from time import monotonic, sleep
from uuid import uuid4

from database import connect_db
from settings import settings
from test_audit import request_json, restore_event
from test_audit_scale import append, checkpoint
from test_background import (
    PUBLIC_CALLBACK,
    SIGNING_KEY,
    WEBHOOK_LAUNCHER,
    delivery_state,
    free_port,
    poll,
    scratch_database,
    submit,
)
from test_tool_calls import (
    GATEWAY_URL,
    demo_call,
    remove_test_agent,
    request_count,
    running_gateway,
    stub_counts,
    stub_script_request,
    successful_response,
    terminal_audit_events,
)


class BuildSpecTest(unittest.TestCase):
    def grant_agent(self, *tool_names):
        agent = f"check-agent-{uuid4().hex}"
        with connect_db() as connection:
            for tool in tool_names:
                connection.execute("INSERT INTO tool_permissions VALUES (%s, %s)", (agent, tool))
        self.addCleanup(remove_test_agent, agent)
        return agent

    def install_script(self, reference, steps):
        successful_response(stub_script_request(reference, "PUT", steps))
        self.addCleanup(successful_response, stub_script_request(reference, "DELETE"))

    def attempts(self, reference):
        _, body = successful_response(stub_script_request(reference))
        return json.loads(body)

    def wait_for(self, predicate):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(0.02)
        self.fail("The expected Compose test state did not become visible.")

    def tool_result(self, operation_id):
        with connect_db() as connection:
            return connection.execute(
                "SELECT execution_body FROM stub_operations WHERE operation_id = %s", (operation_id,),
            ).fetchone()

    def test_check_03_flaky_batch_backs_off_and_every_call_settles(self):
        # Script a deterministic 30% first-attempt failure rate for the named flaky tool.
        scripts = [
            ["unavailable", "unavailable", "success"],
            ["unavailable", "success"],
            ["unavailable"] * 3,
        ] + [["success"]] * 7
        agent = self.grant_agent("flaky")
        with running_gateway(free_port(), TOOL_MAX_ATTEMPTS="3") as (url, _):
            before = request_count()
            operations = set()
            for index, steps in enumerate(scripts):
                with self.subTest(call=index):
                    reference = f"check-03-{uuid4().hex}"
                    self.install_script(reference, steps)
                    status, _, result = request_json(demo_call(
                        {"reference": reference, "failure_rate": 0.3}, agent, url, tool="flaky",
                    ))
                    operation_id = result["operation_id"]
                    self.assertNotIn(operation_id, operations)
                    operations.add(operation_id)
                    attempts = self.attempts(reference)
                    self.assertEqual([row["operation_id"] for row in attempts], [operation_id] * len(steps))
                    for retry, (earlier, later) in enumerate(zip(attempts, attempts[1:])):
                        self.assertGreaterEqual(
                            later["received_at"] - earlier["received_at"],
                            min(settings.tool_retry_base_seconds * 2**retry, 5) - 0.01,
                        )
                    expected = (502, "failed") if index == 2 else (200, "succeeded")
                    self.assertEqual((status, result["status"]), expected)
                    if index == 2:
                        self.assertEqual(result["error"]["code"], "retries_exhausted")
                        self.assertIsNone(self.tool_result(operation_id))
                    else:
                        self.assertEqual(self.tool_result(operation_id)["execution_body"], result["result"])
                    [event] = terminal_audit_events(operation_id)
                    self.assertEqual((event["status"], event["attempt_count"]), (expected[1], len(steps)))
            self.assertEqual(request_count() - before, sum(map(len, scripts)))
            with connect_db() as connection:
                saved = connection.execute(
                    "SELECT response_status FROM tool_calls WHERE operation_id = ANY(%s)", (list(operations),),
                ).fetchall()
            self.assertCountEqual([row["response_status"] for row in saved], [200] * 9 + [502])

    def test_check_04_slow_tool_times_out_while_gateway_serves_a_fast_call(self):
        reference = f"check-04-{uuid4().hex}"
        self.install_script(reference, ["timeout"])
        agent = self.grant_agent("slow", "demo")
        with TemporaryFile(mode="w+", encoding="utf-8") as logs:
            with running_gateway(free_port(), stdout=logs, TOOL_TIMEOUT_SECONDS="3", TOOL_MAX_ATTEMPTS="1") as (url, _):
                slow_call = demo_call({"reference": reference, "delay_seconds": 10}, agent, url, tool="slow")
                before = request_count()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(request_json, slow_call)
                    self.wait_for(lambda: self.attempts(reference))
                    fast_status, _, fast_result = request_json(demo_call({"reference": reference + "-fast"}, agent, url))
                    self.assertEqual((fast_status, fast_result["status"]), (200, "succeeded"))
                    self.assertFalse(pending.done(), "The fast call must finish while the slow tool is held.")
                    status, _, result = pending.result(timeout=8)
                self.assertEqual((status, result["status"], result["error"]["code"]), (502, "failed", "outcome_unknown"))
                self.assertEqual(request_count(), before + 2)
                self.assertIsNone(self.tool_result(result["operation_id"]))
                [terminal] = terminal_audit_events(result["operation_id"])
                self.assertEqual((terminal["status"], terminal["attempt_count"]), ("failed", 1))
            logs.seek(0)
            records = [json.loads(line) for line in logs if line.startswith('{"event":')]
        [attempt] = [
            event for event in records
            if event["event"] == "tool_attempt" and event["operation_id"] == result["operation_id"]
        ]
        self.assertEqual((attempt["tool"], attempt["attempt"], attempt["timed_out"]), ("slow", 1, True))
        self.assertGreaterEqual(attempt["latency_ms"], 2900)

    def test_check_16_crash_during_background_execution_preserves_one_effect_and_webhook_id(self):
        reference = f"check-16-{uuid4().hex}"
        self.install_script(reference, ["commit_timeout"])
        deliveries = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                deliveries.append((self.headers["X-Webhook-Delivery-ID"], body))
                self.send_response(503 if len(deliveries) == 1 else 204)
                self.end_headers()

            def log_message(self, *_):
                pass

        before = stub_counts()
        with scratch_database() as db, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
            port = free_port()
            env = {
                "POSTGRES_DB": db,
                "WEBHOOK_SIGNING_SECRET": SIGNING_KEY,
                "WEBHOOK_RETRY_BASE_SECONDS": "0.2",
                "TEST_WEBHOOK_RECEIVER_PORT": str(receiver.server_port),
            }
            with ThreadPoolExecutor(max_workers=1) as pool:
                server = pool.submit(receiver.serve_forever)
                try:
                    with running_gateway(port, launcher=WEBHOOK_LAUNCHER, TOOL_TIMEOUT_SECONDS="30", **env) as (url, process):
                        status, queued = submit(url, reference, webhook=PUBLIC_CALLBACK)
                        self.assertEqual((status, queued["status"]), (202, "queued"))
                        operation_id = queued["operation_id"]
                        committed = self.wait_for(lambda: self.tool_result(operation_id))
                        self.assertEqual(poll(url, operation_id), (202, {"operation_id": operation_id, "status": "running"}))
                        self.assertEqual(deliveries, [])
                        process.kill()
                        self.assertEqual(process.wait(timeout=5), -SIGKILL)
                    with running_gateway(port, launcher=WEBHOOK_LAUNCHER, **env) as (url, _):
                        def acknowledged():
                            saved = delivery_state(db, operation_id)
                            return saved if saved and saved["delivered_at"] is not None else None

                        self.assertEqual(self.wait_for(acknowledged)["attempt_count"], 2)
                        self.assertEqual(poll(url, operation_id), (200, {
                            "operation_id": operation_id,
                            "status": "succeeded",
                            "http_status": 200,
                            "result": committed["execution_body"],
                        }))
                finally:
                    receiver.shutdown()
                    server.result(timeout=5)

        self.assertEqual(len(deliveries), 2)
        self.assertEqual(deliveries[0], deliveries[1])
        delivery_id, payload = deliveries[0]
        self.assertTrue(delivery_id)
        body = json.loads(payload)
        self.assertEqual((body["delivery_id"], body["operation_id"]), (delivery_id, operation_id))
        self.assertEqual(body["outcome"]["result"], committed["execution_body"])
        self.assertEqual([attempt["operation_id"] for attempt in self.attempts(reference)], [operation_id])
        after = stub_counts()
        self.assertEqual((after["requests"] - before["requests"], after["lookups"] - before["lookups"]), (1, 1))

    def test_check_20_verify_reports_the_first_missing_of_three_newest_records(self):
        for _ in range(4):
            append(uuid4().hex)
        self.assertEqual(request_json(f"{GATEWAY_URL}/audit/verify")[2], {"status": "ok"})
        before = checkpoint()
        with connect_db() as connection:
            newest = connection.execute("SELECT * FROM audit_events ORDER BY sequence DESC LIMIT 4").fetchall()
            suffix = newest[:3]
            removed = [row["sequence"] for row in suffix]
            self.assertEqual(removed, [before["sequence"] - offset for offset in range(3)])
            for row in suffix:
                self.addCleanup(restore_event, row)
            deleted = connection.execute(
                "DELETE FROM audit_events WHERE sequence = ANY(%s) RETURNING sequence", (removed,),
            ).fetchall()
            self.assertCountEqual([row["sequence"] for row in deleted], removed)
        after = checkpoint()
        self.assertEqual((after["sequence"], after["revision"]), (0, before["revision"] + 1))
        status, _, result = request_json(f"{GATEWAY_URL}/audit/verify")
        self.assertEqual((status, result), (200, {
            "status": "broken", "sequence": newest[3]["sequence"] + 1, "reason": "missing_record",
        }))
