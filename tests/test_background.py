import hashlib
import hmac
import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from signal import SIGKILL
from threading import Event
from time import monotonic, sleep
from urllib.request import Request
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from approvals import APPROVER_ID
from database import connect_db
from settings import settings
from test_approvals import approval_request
from test_audit import request_json
from test_tool_calls import GATEWAY_URL, request_count, running_gateway, stub_script_request, successful_response


AGENT = "agent-demo"
SIGNING_KEY = "synthetic-webhook-test-key"
PUBLIC_CALLBACK = "http://8.8.8.8:45678/receive"
WEBHOOK_LAUNCHER = """
import os
import sys
import httpx
import uvicorn

original_send = httpx.AsyncClient.send

async def route_test_webhook(self, request, *args, **kwargs):
    if "X-Webhook-Delivery-ID" in request.headers:
        assert str(request.url) == "http://8.8.8.8:45678/receive"
        assert request.headers["Host"] == "8.8.8.8:45678"
        request.url = request.url.copy_with(host="127.0.0.1", port=int(os.environ["TEST_WEBHOOK_RECEIVER_PORT"]))
    return await original_send(self, request, *args, **kwargs)

httpx.AsyncClient.send = route_test_webhook
uvicorn.run("gateway:app", port=int(sys.argv[1]), log_level="warning", access_log=False)
"""


@contextmanager
def scratch_database():
    # Keep the test workers' jobs invisible to the normal Compose gateway.
    name = f"test_background_{uuid4().hex}"
    with connect_db() as connection:
        connection.autocommit = True
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield name
        finally:
            connection.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def delivery_state(db, operation_id):
    with connect_db() as connection:
        params = connection.info.get_parameters()
    with psycopg.connect(**{**params, "dbname": db, "password": settings.postgres_password}, row_factory=dict_row) as connection:
        return connection.execute(
            "SELECT attempt_count, delivered_at FROM webhook_deliveries WHERE operation_id = %s", (operation_id,)
        ).fetchone()


def submit(url, reference, key=None, webhook=None, *, tool="demo"):
    headers = {"Content-Type": "application/json", "X-Agent-ID": AGENT, "Idempotency-Key": key or uuid4().hex}
    if webhook is not None:
        headers["X-Webhook-URL"] = webhook
    request = Request(
        f"{url}/tools/{tool}/calls?background=true", data=json.dumps({"reference": reference}).encode(),
        method="POST", headers=headers,
    )
    status, _, body = request_json(request)
    return status, body


def poll(url, operation_id, agent=AGENT):
    status, _, body = request_json(Request(f"{url}/calls/{operation_id}", headers={"X-Agent-ID": agent}))
    return status, body


class BackgroundTest(unittest.TestCase):
    def wait_for(self, predicate, message):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            result = predicate()
            if result:
                return result
            sleep(0.05)
        self.fail(message)

    def test_running_background_call_recovers_after_gateway_restart(self):
        reference, key = f"background-{uuid4().hex}", uuid4().hex
        successful_response(stub_script_request(reference, "PUT", ["commit_timeout"]))
        self.addCleanup(successful_response, stub_script_request(reference, "DELETE"))
        port = free_port()
        before = request_count()
        with scratch_database() as db:
            with running_gateway(port, POSTGRES_DB=db, TOOL_TIMEOUT_SECONDS="30") as (url, process):
                status, queued = submit(url, reference, key)
                self.assertEqual((status, queued["status"]), (202, "queued"))
                operation_id = queued["operation_id"]

                def committed():
                    with connect_db() as connection:
                        return connection.execute(
                            "SELECT execution_body FROM stub_operations WHERE operation_id = %s", (operation_id,)
                        ).fetchone()

                outcome = self.wait_for(committed, "The stub did not commit the held background call.")
                self.assertEqual(poll(url, operation_id), (202, {"operation_id": operation_id, "status": "running"}))
                self.assertEqual(poll(url, operation_id, "other-agent")[0], 404)
                self.assertEqual(submit(url, reference, key)[1]["operation_id"], operation_id)
                process.kill()
                self.assertEqual(process.wait(timeout=5), -SIGKILL)

            with running_gateway(port, POSTGRES_DB=db) as (url, _):
                def completed():
                    status, body = poll(url, operation_id)
                    self.assertIn(status, (200, 202))
                    return body if status == 200 else None

                result = self.wait_for(completed, "The restarted gateway did not finish the background call.")
                self.assertEqual(result, {
                    "operation_id": operation_id, "status": "succeeded", "http_status": 200,
                    "result": outcome["execution_body"],
                })
                self.assertEqual(poll(url, operation_id, "other-agent")[0], 404)
        self.assertEqual(request_count(), before + 1)

    def test_private_webhook_is_denied_before_any_execution(self):
        before = request_count()
        status, body = submit(GATEWAY_URL, "private-callback", webhook="http://127.0.0.1/receive")
        self.assertEqual((status, body["error"]["code"]), (403, "input_blocked"))
        self.assertEqual(request_count(), before)

    def test_destructive_background_call_keeps_the_approval_gate(self):
        with scratch_database() as db, running_gateway(free_port(), POSTGRES_DB=db) as (url, _):
            status, pending = submit(url, "background-delete", tool="destructive")
            self.assertEqual((status, pending["status"]), (202, "pending_approval"))
            operation_id = pending["operation_id"]
            self.assertEqual(poll(url, operation_id), (202, pending))
            before = request_count()
            status, _, queued = request_json(approval_request(operation_id, APPROVER_ID, url=url))
            self.assertEqual((status, queued["status"]), (202, "queued"))

            def completed():
                status, body = poll(url, operation_id)
                return body if status == 200 else None

            result = self.wait_for(completed, "The approved call did not complete.")
            self.assertEqual(result["result"]["status"], "deleted")
            self.assertEqual(request_count(), before + 1)

    def test_webhook_redelivers_after_restart_with_same_signed_body(self):
        deliveries = []
        received = Event()

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                deliveries.append((self.headers["X-Webhook-Delivery-ID"], self.headers["X-Webhook-Signature"], payload))
                self.send_response(503 if len(deliveries) == 1 else 204)
                self.end_headers()
                received.set()

            def log_message(self, fmt, *args):
                pass

        before = request_count()
        with scratch_database() as db, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
            port = free_port()
            env = {"POSTGRES_DB": db, "WEBHOOK_SIGNING_SECRET": SIGNING_KEY, "WEBHOOK_RETRY_BASE_SECONDS": "4",
                   "TEST_WEBHOOK_RECEIVER_PORT": str(receiver.server_port)}
            with ThreadPoolExecutor(1) as pool:
                server = pool.submit(receiver.serve_forever)
                try:
                    with running_gateway(port, launcher=WEBHOOK_LAUNCHER, **env) as (url, process):
                        status, queued = submit(url, "webhook-restart", webhook=PUBLIC_CALLBACK)
                        self.assertEqual((status, queued["status"]), (202, "queued"))
                        self.assertTrue(received.wait(timeout=10), "The webhook receiver got no first delivery.")
                        process.kill()
                        self.assertEqual(process.wait(timeout=5), -SIGKILL)
                    with running_gateway(port, launcher=WEBHOOK_LAUNCHER, **env) as (url, _):
                        self.wait_for(lambda: len(deliveries) >= 2, "No webhook redelivery after restart.")
                        self.assertEqual(poll(url, queued["operation_id"])[0], 200)

                        def acknowledged():
                            delivery = delivery_state(db, queued["operation_id"])
                            return delivery if delivery and delivery["delivered_at"] is not None else None

                        saved = self.wait_for(acknowledged, "The gateway did not persist delivery acknowledgment.")
                        self.assertEqual(saved["attempt_count"], 2)
                finally:
                    receiver.shutdown()
                    server.result(timeout=5)

        self.assertEqual(len(deliveries), 2)
        self.assertEqual(deliveries[0], deliveries[1])
        delivery_id, provided_signature, payload = deliveries[0]
        body = json.loads(payload)
        self.assertEqual((body["delivery_id"], body["operation_id"], body["http_status"]),
                         (delivery_id, queued["operation_id"], 200))
        self.assertEqual(body["outcome"]["result"]["reference"], "webhook-restart")

        def receiver_accepts(raw, candidate_id):
            signed = candidate_id.encode() + b"." + raw
            expected = "sha256=" + hmac.new(SIGNING_KEY.encode(), signed, hashlib.sha256).hexdigest()
            return hmac.compare_digest(provided_signature, expected)

        self.assertTrue(receiver_accepts(payload, delivery_id))
        self.assertFalse(receiver_accepts(payload.replace(b"webhook-restart", b"webhook-Restart", 1), delivery_id))
        self.assertFalse(receiver_accepts(payload, delivery_id + "-altered"))
        self.assertEqual(request_count(), before + 1)
