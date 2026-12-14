import json
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from settings import settings


GATEWAY_URL = "http://127.0.0.1:8000"


def request_count():
    url = f"{settings.stub_url.rstrip('/')}/_test/request-count"
    with urlopen(url, timeout=5) as response:
        return json.load(response)["requests"]


def demo_call(tool_input):
    return Request(
        f"{GATEWAY_URL}/tools/demo/calls",
        data=json.dumps(tool_input).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Agent-ID": "agent-demo",
            "Idempotency-Key": uuid4().hex,
        },
        method="POST",
    )


class ToolCallTest(unittest.TestCase):
    def test_seeded_tool_is_listed_and_executes_once(self):
        with urlopen(f"{GATEWAY_URL}/tools", timeout=5) as response:
            self.assertEqual(response.status, 200)
            tools = json.load(response)["tools"]
        demo = next(tool for tool in tools if tool["name"] == "demo")
        self.assertEqual(demo["url"], f"{settings.stub_url.rstrip('/')}/invoke")
        self.assertIn("reference", demo["input_schema"]["required"])

        before = request_count()
        with urlopen(demo_call({"reference": "example-123"}), timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers["X-Request-ID"])
            body = json.load(response)
        self.assertTrue(body["operation_id"].startswith("op_"))
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["result"], {"reference": "example-123", "status": "applied"})
        self.assertEqual(request_count(), before + 1)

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
