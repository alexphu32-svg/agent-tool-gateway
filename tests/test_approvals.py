import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4
from urllib.request import Request

from approvals import APPROVER_ID
from database import connect_db
from gateway import DEMO_SCHEMA, STUB_INVOKE_URL
from test_audit import request_json
from test_tool_calls import (
    GATEWAY_URL, demo_call, registration_request, remove_test_agent, remove_test_tool, request_count, running_gateway,
)


def approval_request(operation_id, actor, decision="approve", url=GATEWAY_URL):
    return Request(
        f"{url}/approvals/{operation_id}",
        data=json.dumps({"decision": decision}).encode(),
        headers={"X-Agent-ID": actor, "Content-Type": "application/json"},
        method="POST",
    )


def operation_events(operation_id):
    with connect_db() as connection:
        return [row["event"] for row in connection.execute(
            "SELECT event FROM audit_events WHERE event->>'operation_id' = %s ORDER BY sequence", (operation_id,)
        )]


def remove_approver(agent):
    with connect_db() as connection:
        connection.execute("DELETE FROM approval_approvers WHERE agent_id = %s", (agent,))


class ApprovalTest(unittest.TestCase):
    def pending_call(self):
        tool, agent = f"approval-{uuid4().hex}", f"requester-{uuid4().hex}"
        registration = {"name": tool, "url": STUB_INVOKE_URL, "input_schema": DEMO_SCHEMA, "risk_level": "destructive"}
        self.addCleanup(remove_test_tool, tool)
        status, _, body = request_json(registration_request(registration))
        self.assertEqual((status, body), (201, registration))
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_permissions VALUES (%s, %s)", (agent, tool))
        self.addCleanup(remove_test_agent, agent)
        before = request_count()
        request = demo_call({"reference": tool}, agent, tool=tool)
        status, _, pending = request_json(request)
        self.assertEqual((status, pending["status"]), (202, "pending_approval"))
        self.assertTrue(pending["expires_at"])
        self.assertEqual(request_count(), before)
        return pending["operation_id"], agent, request, before

    def test_requester_cannot_self_approve_even_with_approver_role(self):
        operation_id, agent, original, before = self.pending_call()
        with connect_db() as connection:
            connection.execute("INSERT INTO approval_approvers VALUES (%s)", (agent,))
        self.addCleanup(remove_approver, agent)
        status, headers, body = request_json(approval_request(operation_id, agent))
        self.assertEqual((status, body["error"]["code"]), (403, "self_approval"))
        status, _, body = request_json(approval_request(operation_id, "unseeded-approver"))
        self.assertEqual((status, body["error"]["code"]), (403, "approver_required"))
        status, _, body = request_json(original)
        self.assertEqual((status, body["status"], body["operation_id"]), (202, "pending_approval", operation_id))
        self.assertEqual(request_count(), before)
        events = operation_events(operation_id)
        self.assertEqual([event["type"] for event in events], [
            "approval_requested", "approval_denied", "approval_denied", "request_replayed",
        ])
        self.assertEqual(events[1]["agent_id"], agent)
        self.assertEqual(events[1]["reason"], "self_approval")
        self.assertEqual(events[1]["request_id"], headers["X-Request-ID"])

    def test_pending_call_survives_restart_and_expires_without_dispatch(self):
        operation_id, _, original, before = self.pending_call()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with running_gateway(port) as (url, _):
            self.assertEqual(request_count(), before)
            with connect_db() as connection:
                connection.execute(
                    "UPDATE tool_approvals SET expires_at = clock_timestamp() - interval '1 second' WHERE operation_id = %s",
                    (operation_id,),
                )
            deadline = monotonic() + 8
            while monotonic() < deadline:
                if any(event["type"] == "approval_expired" for event in operation_events(operation_id)):
                    break
                sleep(0.05)
            else:
                self.fail("The expiry sweep did not finalize the pending approval.")
            status, _, expired = request_json(approval_request(operation_id, APPROVER_ID, url=url))
            self.assertEqual((status, expired["status"], expired["error"]["code"]), (410, "failed", "approval_expired"))
        status, _, replay = request_json(original)
        self.assertEqual((status, replay), (410, expired))
        self.assertEqual(request_count(), before)
        events = operation_events(operation_id)
        [expiry] = [event for event in events if event["type"] == "approval_expired"]
        self.assertTrue(expiry["expires_at"])
        [terminal] = [event for event in events if event["type"] == "operation_terminal"]
        self.assertEqual((terminal["status"], terminal["reason"], terminal["attempt_count"]), ("failed", "approval_expired", 0))

    def test_seeded_approver_dispatches_once_even_when_two_decisions_race(self):
        operation_id, agent, original, before = self.pending_call()
        self.assertNotEqual(agent, APPROVER_ID)
        start = Barrier(2)

        def approve():
            start.wait(timeout=5)
            return request_json(approval_request(operation_id, APPROVER_ID))

        with ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(approve) for _ in range(2)]
            [(ok, approved_headers, approved), (conflict, _, denied)] = sorted(
                (future.result() for future in requests), key=lambda result: result[0],
            )
        self.assertEqual((ok, approved["operation_id"], approved["status"]), (200, operation_id, "succeeded"))
        self.assertEqual((conflict, denied["error"]["code"]), (409, "approval_decided"))
        self.assertEqual(request_count(), before + 1)
        status, _, replay = request_json(original)
        self.assertEqual((status, replay), (200, approved))
        self.assertEqual(request_count(), before + 1)
        events = operation_events(operation_id)
        [decision] = [event for event in events if event["type"] == "approval_approved"]
        self.assertEqual((decision["agent_id"], decision["requester_id"]), (APPROVER_ID, agent))
        self.assertEqual(decision["request_id"], approved_headers["X-Request-ID"])
        [terminal] = [event for event in events if event["type"] == "operation_terminal"]
        self.assertEqual((terminal["status"], terminal["attempt_count"]), ("succeeded", 1))

    def test_seeded_approver_can_reject_without_dispatch(self):
        operation_id, _, original, before = self.pending_call()
        status, _, rejected = request_json(approval_request(operation_id, APPROVER_ID, "reject"))
        self.assertEqual((status, rejected["status"], rejected["error"]["code"]), (403, "failed", "approval_rejected"))
        status, _, replay = request_json(original)
        self.assertEqual((status, replay), (403, rejected))
        self.assertEqual(request_count(), before)
        self.assertEqual([event["type"] for event in operation_events(operation_id)], [
            "approval_requested", "approval_rejected", "operation_terminal", "request_replayed",
        ])
