import json
import socket
import unittest
from tempfile import TemporaryFile
from urllib.request import Request, urlopen
from uuid import uuid4

from approvals import APPROVER_ID
from settings import settings
from test_approvals import approval_request
from test_audit import request_json
from test_tool_calls import GATEWAY_URL, demo_call, request_count, running_gateway, stub_script_request, successful_response


class ComposeSmokeTest(unittest.TestCase):
    def test_gateway_connects_to_postgres_and_stub_responds(self):
        with urlopen("http://127.0.0.1:8000/health", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"status": "ok"})

        request = Request(
            f"{settings.stub_url.rstrip('/')}/invoke",
            data=json.dumps({"tool": "demo", "input": {"reference": "smoke"}}).encode(),
            headers={"Content-Type": "application/json", "X-Operation-ID": "op_smoke"},
            method="POST",
        )
        with urlopen(request, timeout=settings.tool_timeout_seconds) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"reference": "smoke", "status": "applied"})

    def test_five_named_stubs_are_callable_after_startup(self):
        prefix = f"smoke-{uuid4().hex}"
        url = "https://8.8.8.8/example"
        status, _, registry = request_json(f"{GATEWAY_URL}/tools")
        self.assertEqual(status, 200)
        tools = {tool["name"]: tool for tool in registry["tools"]}
        self.assertTrue({"slow", "flaky", "personal-data", "hostile", "destructive"} <= tools.keys())
        self.assertEqual(tools["slow"]["concurrency_limit"], 5)
        self.assertEqual(tools["destructive"]["risk_level"], "destructive")

        flaky_reference = f"{prefix}-flaky"
        successful_response(stub_script_request(flaky_reference, "PUT", ["unavailable", "success"]))
        self.addCleanup(successful_response, stub_script_request(flaky_reference, "DELETE"))
        for tool, payload, expected in (
            ("slow", {"reference": prefix, "delay_seconds": 0.02}, {"reference": prefix, "status": "applied"}),
            ("flaky", {"reference": flaky_reference, "failure_rate": 1}, {"reference": flaky_reference, "status": "applied"}),
            ("personal-data", {"reference": prefix},
             {"reference": prefix, "name": "Robin Example", "email": "[EMAIL]", "phone": "[PHONE]"}),
            ("hostile", {"url": url, "mode": "safe"}, {"url": url, "status": "checked"}),
        ):
            with self.subTest(tool=tool):
                status, headers, body = request_json(demo_call(payload, tool=tool))
                self.assertEqual((status, body.get("result")), (200, expected))
                self.assertRegex(headers["X-Request-ID"], r"^[0-9a-f]{32}$")
                if tool == "flaky":
                    _, script = successful_response(stub_script_request(flaky_reference))
                    self.assertEqual([attempt["operation_id"] for attempt in json.loads(script)], [body["operation_id"]] * 2)

        for mode in ("injection", "oversized", "wrong_shape"):
            with self.subTest(mode=mode):
                status, _, body = request_json(demo_call({"url": url, "mode": mode}, tool="hostile"))
                self.assertEqual((status, body["error"]["code"]), (502, "output_blocked"))

        before = request_count()
        status, _, pending = request_json(demo_call({"reference": prefix}, tool="destructive"))
        self.assertEqual((status, pending["status"]), (202, "pending_approval"))
        self.assertEqual(request_count(), before)
        status, _, approved = request_json(approval_request(pending["operation_id"], APPROVER_ID))
        self.assertEqual((status, approved["operation_id"], approved["result"]), (
            200, pending["operation_id"], {"reference": prefix, "status": "deleted"},
        ))
        self.assertEqual(request_count(), before + 1)

    def test_request_log_and_tool_latency_share_the_response_request_id(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        reference = f"log-smoke-{uuid4().hex}"
        with TemporaryFile(mode="w+", encoding="utf-8") as capture:
            with running_gateway(port, stdout=capture) as (url, _):
                status, headers, body = request_json(demo_call(
                    {"reference": reference, "delay_seconds": 0.04}, gateway_url=url, tool="slow",
                ))
                self.assertEqual(status, 200)
            capture.seek(0)
            records = [json.loads(line) for line in capture if line.startswith('{"event":')]
        [attempt, request] = [record for record in records if record["request_id"] == headers["X-Request-ID"]]
        self.assertEqual((attempt["event"], attempt["tool"], attempt["operation_id"]), (
            "tool_attempt", "slow", body["operation_id"],
        ))
        self.assertEqual((attempt["attempt"], attempt["upstream_status"]), (1, 200))
        self.assertGreaterEqual(attempt["latency_ms"], 20)
        self.assertEqual((request["event"], request["tool"], request["status"]), ("http_request", "slow", 200))
        self.assertGreaterEqual(request["latency_ms"], attempt["latency_ms"])
        self.assertGreater(request["worker_queue_ms_count"], 0)
        self.assertGreater(request["db_acquire_ms_count"], 0)
        self.assertEqual(request["audit_head_acquire_ms_count"], 1)
        self.assertGreaterEqual(request["ingress_queue_ms"], 0)
        self.assertNotIn(reference, json.dumps(records))
