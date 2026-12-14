import json
import subprocess
import unittest
from base64 import urlsafe_b64decode, urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from os import urandom
from tempfile import TemporaryFile
from threading import Event, Thread
from urllib.request import Request, urlopen
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from database import connect_db
from gateway import DEMO_SCHEMA
from test_audit import request_json
from test_background import free_port
from test_tool_calls import demo_call, registration_request, remove_test_agent, remove_test_tool, running_gateway


def remove_stub_operations(tool):
    with connect_db() as connection:
        connection.execute("DELETE FROM stub_operations WHERE tool_name = %s", (tool,))


class CredentialTest(unittest.TestCase):
    def test_rotation_pins_held_call_and_keeps_credentials_out_of_responses_logs_and_audit(self):
        tool = f"credential-test-{uuid4().hex}"
        agent = f"test-{uuid4().hex}"
        old = f"fake-old-{uuid4().hex}"
        replacement = f"fake-new-{uuid4().hex}"
        entered = Event()
        release = Event()
        received = []
        stub_port = free_port()
        stub_url = f"http://127.0.0.1:{stub_port}"

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                reference = json.loads(body)["input"]["reference"]
                authorization = self.headers.get("Authorization")
                operation_id = self.headers["X-Operation-ID"]
                received.append((reference, authorization, operation_id))
                if reference == "held" and not entered.is_set():
                    entered.set()
                    release.wait(timeout=12)
                # Forward the actual credential-bearing request through the real stub logger.
                status, stub_headers, result = request_json(Request(
                    f"{stub_url}/invoke", data=body, method="POST",
                    headers=dict(self.headers.items()),
                ))
                if reference.startswith("echo-"):
                    result["nested"] = [{authorization: "reflected by tool"}]
                payload = json.dumps(result).encode()
                self.send_response(status)
                if "X-Operation-Not-Applied" in stub_headers:
                    self.send_header("X-Operation-Not-Applied", stub_headers["X-Operation-Not-Applied"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        self.addCleanup(remove_test_tool, tool)
        self.addCleanup(remove_test_agent, agent)
        self.addCleanup(remove_stub_operations, tool)
        upstream = f"http://127.0.0.1:{server.server_port}"
        registration = request_json(registration_request({
            "name": tool, "url": f"{upstream}/invoke", "input_schema": DEMO_SCHEMA,
        }))
        self.assertEqual(registration[0], 201)
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_permissions VALUES (%s, %s)", (agent, tool))

        def rotation(base_url, token, actor):
            return request_json(Request(
                f"{base_url}/tools/{tool}/credential", method="PUT",
                data=json.dumps({"credential": token}).encode(),
                headers={"X-Agent-ID": actor, "Content-Type": "application/json"},
            ))

        def call(base_url, reference):
            return request_json(demo_call({"reference": reference}, agent, base_url, tool=tool))

        admin = "credential-admin-demo"
        key = urlsafe_b64encode(urandom(32)).decode()
        responses = [registration]
        stub_launcher = (
            "import sys, uvicorn; "
            "uvicorn.run('stub:app', port=int(sys.argv[1]), log_level='warning', access_log=False)"
        )
        with (
            TemporaryFile(mode="w+", encoding="utf-8") as logs,
            TemporaryFile(mode="w+", encoding="utf-8") as stub_logs,
            running_gateway(stub_port, stdout=stub_logs, stderr=subprocess.STDOUT, launcher=stub_launcher),
        ):
            with urlopen(Request(
                f"{stub_url}/_test/scripts/held", data=b'["unavailable"]', method="PUT",
                headers={"Content-Type": "application/json"},
            ), timeout=5) as installed:
                self.assertEqual(installed.status, 204)
            with running_gateway(
                free_port(), stdout=logs, stderr=subprocess.STDOUT, STUB_URL=upstream,
                TOOL_CREDENTIAL_ENCRYPTION_KEY=key, TOOL_TIMEOUT_SECONDS="15",
            ) as (base_url, _):
                denied = rotation(base_url, replacement, agent)
                self.assertEqual((denied[0], denied[2]["error"]["code"]), (403, "forbidden"))
                initial = rotation(base_url, old, admin)
                self.assertEqual((initial[0], initial[2]), (200, {"tool_name": tool, "version": 1}))
                echo_old = call(base_url, "echo-old")
                self.assertEqual((echo_old[0], echo_old[2]["error"]["code"]), (502, "output_blocked"))
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(call, base_url, "held")
                    try:
                        self.assertTrue(entered.wait(timeout=6), "First attempt never reached the receiver")
                        rotated = rotation(base_url, replacement, admin)
                        self.assertEqual((rotated[0], rotated[2]), (200, {"tool_name": tool, "version": 2}))
                        fresh = call(base_url, "fresh")
                        self.assertEqual(fresh[0], 200)
                    finally:
                        release.set()
                    original = pending.result(timeout=8)
                    self.assertEqual(original[0], 200)
                echo_new = call(base_url, "echo-new")
                self.assertEqual((echo_new[0], echo_new[2]["error"]["code"]), (502, "output_blocked"))
                listed = request_json(Request(f"{base_url}/tools"))
                self.assertEqual(listed[0], 200)
                responses.extend((denied, initial, echo_old, rotated, fresh, original, echo_new, listed))

            with running_gateway(
                free_port(), stdout=logs, stderr=subprocess.STDOUT, STUB_URL=upstream,
                TOOL_CREDENTIAL_ENCRYPTION_KEY="",
            ) as (base_url, _):
                unavailable = call(base_url, "unavailable")
                self.assertEqual((unavailable[0], unavailable[2]["error"]["code"]), (503, "credential_unavailable"))
                failed_rotation = rotation(base_url, replacement, admin)
                self.assertEqual((failed_rotation[0], failed_rotation[2]["error"]["code"]),
                                 (503, "credential_unavailable"))
                responses.extend((unavailable, failed_rotation))
            logs.seek(0)
            log_text = logs.read()
            stub_logs.seek(0)
            stub_log_text = stub_logs.read()

        original_id = original[2]["operation_id"]
        fresh_id = fresh[2]["operation_id"]
        expected_attempts = [
            ("echo-old", f"Bearer {old}", echo_old[2]["operation_id"]),
            ("held", f"Bearer {old}", original_id),
            ("fresh", f"Bearer {replacement}", fresh_id),
            ("held", f"Bearer {old}", original_id),
            ("echo-new", f"Bearer {replacement}", echo_new[2]["operation_id"]),
        ]
        self.assertTrue(received == expected_attempts, "Stub attempts did not use the expected credential and operation ID")
        with connect_db() as connection:
            versions = connection.execute(
                "SELECT version, ciphertext FROM tool_credential_versions WHERE tool_name = %s ORDER BY version",
                (tool,),
            ).fetchall()
            pins = connection.execute(
                "SELECT operation_id, attempt_count, credential_version FROM tool_calls WHERE tool_name = %s",
                (tool,),
            ).fetchall()
            audit_rows = connection.execute(
                "SELECT event FROM audit_events WHERE event->>'tool_name' = %s ORDER BY sequence", (tool,),
            ).fetchall()
        self.assertEqual([row["version"] for row in versions], [1, 2])
        cipher = AESGCM(urlsafe_b64decode(key))
        for row, token in zip(versions, (old, replacement), strict=True):
            ciphertext = row["ciphertext"]
            self.assertIsInstance(ciphertext, bytes)
            aad = json.dumps([tool, row["version"]], separators=(",", ":")).encode()
            plaintext = cipher.decrypt(ciphertext[:12], ciphertext[12:], aad)
            self.assertTrue(plaintext == token.encode(), "Stored ciphertext did not decrypt to its version's token")
        by_operation = {row["operation_id"]: (row["attempt_count"], row["credential_version"]) for row in pins}
        self.assertEqual(by_operation[original_id], (2, 1))
        self.assertEqual(by_operation[fresh_id], (1, 2))
        self.assertEqual(by_operation[unavailable[2]["operation_id"]], (0, None))
        events = [row["event"] for row in audit_rows]
        self.assertEqual([event["credential_version"] for event in events if event["type"] == "credential_rotated"],
                         [1, 2])
        self.assertEqual(len([event for event in events if event["type"] == "operation_terminal"]), 5)
        self.assertIn('"event":"tool_attempt"', log_text)
        self.assertIn(original_id, log_text)
        stub_requests = [json.loads(line) for line in stub_log_text.splitlines() if line.startswith("{")]
        invocation_statuses = [
            row["status"] for row in stub_requests
            if row.get("service") == "stub" and row.get("route") == "/invoke" and row.get("tool") == tool
        ]
        self.assertCountEqual(invocation_statuses, [200, 200, 503, 200, 200])
        scanned = {
            "gateway responses": json.dumps([(status, list(headers.items()), body) for status, headers, body in responses]),
            "gateway logs": log_text,
            "stub logs": stub_log_text,
            "audit rows": json.dumps(audit_rows),
        }
        for token in (old, replacement):
            for surface, contents in scanned.items():
                self.assertFalse(token in contents, f"A fake credential appeared in {surface}")
            self.assertFalse(any(token.encode() in row["ciphertext"] for row in versions),
                             "A fake credential appeared in stored ciphertext")
