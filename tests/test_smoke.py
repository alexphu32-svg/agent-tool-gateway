import json
import unittest
from urllib.request import Request, urlopen

from settings import settings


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
