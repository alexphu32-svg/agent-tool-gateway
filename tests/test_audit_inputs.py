import json
import unittest
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from os import urandom
from time import monotonic, sleep
from urllib.request import Request
from uuid import uuid4

from psycopg.types.json import Jsonb

from database import connect_db
from gateway import STUB_INVOKE_URL
from test_audit import events_for_agent, request_json
from test_background import free_port
from test_tool_calls import (
    demo_call,
    registration_request,
    remove_test_agent,
    remove_test_tool,
    request_count,
    running_gateway,
    set_stub_hold,
)


class AuditInputTest(unittest.TestCase):
    def registration(self, tool, allowlist):
        return registration_request({
            "name": tool,
            "url": STUB_INVOKE_URL,
            "input_schema": {"type": "object", "required": ["reference"]},
            "audit_input_allowlist": allowlist,
        })

    def test_terminal_audit_uses_admission_snapshot_and_omits_sensitive_values(self):
        tool = f"audit-input-{uuid4().hex}"
        agent = f"audit-agent-{uuid4().hex}"
        reference = f"held-{uuid4().hex}"
        fake_credential = "fixture-mode-amber-coral"
        fake_replacement = "fixture-mode-ocean-violet"
        unapproved_secret = f"fake-secret-{uuid4().hex}"
        email = "audit-fixture@example.test"
        phone = "+1 (415) 555-2671"
        access_key = uuid4().hex
        payload = {
            "reference": reference,
            "action": "preview",
            "options": {
                "level": 2, "email": email, "phone": phone, "api_key": unapproved_secret, "alias": fake_credential,
                "note": phone, "category": "general", "nil": None, "typed": True,
            },
            "items": [{"enabled": True, email: unapproved_secret}],
        }
        allowlist = {
            "/action": ["preview"],
            "/options/level": [2],
            "/options/alias": [fake_credential],
            "/options/note": ["ordinary"],
            "/options/nil": [None],
            "/options/missing": [None],
            "/options/typed": [1],
            "/items/0/enabled": [True],
        }
        shape = {"type": "object", "field_count": len(payload)}
        expected = {**shape, "values": {
            "/action": "preview", "/options/level": 2, "/options/nil": None, "/items/0/enabled": True,
        }}
        status, _, registered = request_json(self.registration(tool, allowlist))
        self.assertEqual(status, 201)
        self.assertNotIn("audit_input_allowlist", registered)
        self.addCleanup(remove_test_tool, tool)
        self.addCleanup(remove_test_agent, agent)
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_permissions VALUES (%s, %s)", (agent, tool))

        key = urlsafe_b64encode(urandom(32)).decode()
        with running_gateway(free_port(), TOOL_CREDENTIAL_ENCRYPTION_KEY=key, TOOL_TIMEOUT_SECONDS="30") as (url, _):
            for version, credential in enumerate((fake_credential, fake_replacement), 1):
                rotation = Request(
                    f"{url}/tools/{tool}/credential",
                    data=json.dumps({"credential": credential}).encode(),
                    method="PUT",
                    headers={"X-Agent-ID": "credential-admin-demo", "Content-Type": "application/json"},
                )
                status, _, body = request_json(rotation)
                self.assertEqual((status, body["version"]), (200, version))
            request = demo_call(payload, agent, url, key=access_key, tool=tool)
            before = request_count()
            set_stub_hold(reference, "PUT")
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(request_json, request)
                try:
                    deadline = monotonic() + 8
                    while request_count() == before and monotonic() < deadline:
                        sleep(0.02)
                    self.assertEqual(request_count(), before + 1)
                    self.assertFalse(pending.done())
                    with connect_db() as connection:
                        saved = connection.execute(
                            """
                            SELECT audit_input, response_status FROM tool_calls
                            WHERE agent_id = %s AND idempotency_key = %s
                            """, (agent, access_key),
                        ).fetchone()
                        self.assertEqual(saved, {"audit_input": expected, "response_status": None})
                        connection.execute(
                            "UPDATE tools SET audit_input_allowlist = %s WHERE name = %s",
                            (Jsonb({"/options/category": ["general"]}), tool),
                        )
                finally:
                    set_stub_hold(reference, "DELETE")
                status, _, outcome = pending.result(timeout=8)
            self.assertEqual(status, 200)
            self.assertEqual(request_json(request)[2], outcome)
            conflicting = demo_call({**payload, "action": "changed"}, agent, url, key=access_key, tool=tool)
            self.assertEqual(request_json(conflicting)[0], 409)
            self.assertEqual(request_count(), before + 1)

            new_call = demo_call({**payload, "reference": "new-admission"}, agent, url, tool=tool)
            self.assertEqual(request_json(new_call)[0], 200)

        events = [row["event"] for row in events_for_agent(agent)]
        self.assertEqual([event["type"] for event in events],
                         ["operation_terminal", "request_replayed", "request_denied", "operation_terminal"])
        self.assertEqual([event["input"] for event in events], [
            expected, shape, shape, {**shape, "values": {"/options/category": "general"}},
        ])
        with connect_db() as connection:
            serialized = connection.execute(
                "SELECT jsonb_agg(event)::text AS logged FROM audit_events WHERE event->>'tool_name' = %s",
                (tool,),
            ).fetchone()["logged"]
        for private in (email, phone, unapproved_secret, fake_credential, fake_replacement, access_key):
            self.assertFalse(private in serialized, "A sensitive fixture value appeared in the audit log")

    def test_audit_allowlist_rejects_unsafe_paths_and_literal_values(self):
        for allowlist in (
            ["/action"],
            {"/items/0/api_token": ["preview"]},
            {"/action": ["audit-fixture@example.test"]},
            {"/action": ["+1 (415) 555-2671"]},
            {"/action": ["fake-secret-fixture"]},
            {"/action": [{"nested": "preview"}]},
        ):
            with self.subTest(allowlist=allowlist):
                status, _, error = request_json(self.registration(f"audit-invalid-{uuid4().hex}", allowlist))
                self.assertEqual((status, error["error"]["code"]), (422, "invalid_registration"))
