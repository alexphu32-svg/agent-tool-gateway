import json
import socket
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from psycopg import sql
from psycopg.types.json import Jsonb

from database import connect_db
from test_tool_calls import GATEWAY_URL, demo_call, remove_test_agent, request_count, running_gateway


def request_json(request):
    try:
        response = urlopen(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, json.load(response)


def events_for_agent(agent_id):
    with connect_db() as connection:
        return connection.execute(
            "SELECT * FROM audit_events WHERE event->>'agent_id' = %s ORDER BY sequence", (agent_id,)
        ).fetchall()


def restore_event(row):
    with connect_db() as connection:
        connection.execute(
            """
            INSERT INTO audit_events (sequence, previous_hash, event_hash, event) VALUES (%s, %s, %s, %s)
            ON CONFLICT (sequence) DO UPDATE SET previous_hash = EXCLUDED.previous_hash,
                event_hash = EXCLUDED.event_hash, event = EXCLUDED.event
            """,
            (row["sequence"], row["previous_hash"], row["event_hash"], Jsonb(row["event"])),
        )


class AuditTest(unittest.TestCase):
    def authorize_agent(self):
        agent_id = f"audit-test-{uuid4().hex}"
        with connect_db() as connection:
            connection.execute("INSERT INTO tool_permissions VALUES (%s, 'demo')", (agent_id,))
        self.addCleanup(remove_test_agent, agent_id)
        return agent_id

    def verify(self):
        status, _, body = request_json(f"{GATEWAY_URL}/audit/verify")
        self.assertEqual(status, 200)
        return body

    def seed_three_events(self):
        agent = self.authorize_agent()
        for index in range(3):
            status, _, _ = request_json(demo_call({"reference": f"audit-{index}"}, agent))
            self.assertEqual(status, 200)
        first, middle, last = events_for_agent(agent)
        self.assertEqual(self.verify(), {"status": "ok"})
        return first, middle, last

    def test_concurrent_terminal_and_denial_appends_form_one_chain(self):
        allowed = self.authorize_agent()
        denied = f"audit-denied-{uuid4().hex}"
        workers = 12
        start = Barrier(workers + 1)

        def call(index):
            agent = allowed if index % 2 == 0 else denied
            start.wait(timeout=10)
            status, _, _ = request_json(demo_call({"reference": f"audit-burst-{index}"}, agent))
            return status

        with ThreadPoolExecutor(workers) as pool:
            outcomes = [pool.submit(call, index) for index in range(workers)]
            start.wait(timeout=10)
            self.assertEqual(self.verify(), {"status": "ok"})
            self.assertEqual(Counter(future.result() for future in outcomes), {200: 6, 403: 6})

        terminals = [row["event"] for row in events_for_agent(allowed)]
        denials = [row["event"] for row in events_for_agent(denied)]
        self.assertEqual([event["type"] for event in terminals], ["operation_terminal"] * 6)
        self.assertEqual(len({event["operation_id"] for event in terminals}), 6)
        self.assertEqual([event["type"] for event in denials], ["request_denied"] * 6)
        self.assertEqual(len({event["request_id"] for event in denials}), 6)
        self.assertEqual(self.verify(), {"status": "ok"})

    def test_terminal_replay_and_denials_have_separate_sanitized_events(self):
        agent = self.authorize_agent()
        reference = "Jane Example, jane@example.test, +1-555-123-4567"
        key = uuid4().hex
        request = demo_call({"reference": reference}, agent, key=key)
        status, _, result = request_json(request)
        self.assertEqual(status, 200)
        status, replay_headers, replay_result = request_json(request)
        self.assertEqual((status, replay_result), (200, result))
        status, conflict_headers, _ = request_json(demo_call({"reference": "changed"}, agent, key=key))
        self.assertEqual(status, 409)

        private_key = "hidden@example.test"
        status, schema_headers, _ = request_json(demo_call({private_key: reference}, agent))
        self.assertEqual(status, 422)
        malformed = Request(
            f"{GATEWAY_URL}/tools/demo/calls", data=b"{broken", method="POST",
            headers={"X-Agent-ID": agent, "Idempotency-Key": uuid4().hex, "Content-Type": "application/json"},
        )
        status, malformed_headers, _ = request_json(malformed)
        self.assertEqual(status, 400)

        terminal, replay, conflict, invalid, malformed = [row["event"] for row in events_for_agent(agent)]
        self.assertEqual(terminal["type"], "operation_terminal")
        self.assertEqual(terminal["operation_id"], result["operation_id"])
        self.assertEqual(terminal["agent_id"], agent)
        self.assertEqual(terminal["tool_name"], "demo")
        self.assertEqual(terminal["attempt_count"], 1)
        self.assertEqual(terminal["status"], "succeeded")
        self.assertEqual(terminal["http_status"], 200)
        self.assertIsNone(terminal["reason"])
        admitted_at = datetime.fromisoformat(terminal["admitted_at"])
        occurred_at = datetime.fromisoformat(terminal["occurred_at"])
        self.assertIsNotNone(admitted_at.utcoffset())
        self.assertIsNotNone(occurred_at.utcoffset())
        self.assertLessEqual(admitted_at, occurred_at)
        self.assertEqual(replay["type"], "request_replayed")
        self.assertEqual(replay["operation_id"], result["operation_id"])
        self.assertEqual(replay["request_id"], replay_headers["X-Request-ID"])
        self.assertEqual(conflict["operation_id"], result["operation_id"])
        self.assertIsNone(invalid["operation_id"])
        for event, reason, headers in (
            (conflict, "idempotency_conflict", conflict_headers),
            (invalid, "schema_invalid", schema_headers),
            (malformed, "invalid_request", malformed_headers),
        ):
            self.assertEqual(event["type"], "request_denied")
            self.assertEqual(event["reason"], reason)
            self.assertEqual(event["request_id"], headers["X-Request-ID"])
        for event in (terminal, replay, conflict, invalid):
            self.assertEqual(event["input"], {"type": "object", "field_count": 1})
        self.assertIsNone(malformed["input"])
        serialized = json.dumps(events_for_agent(agent))
        for private in ("Jane Example", "jane@example.test", "+1-555-123-4567", private_key, key):
            self.assertNotIn(private, serialized)

    def test_verify_detects_direct_sql_edit(self):
        _, middle, _ = self.seed_three_events()
        self.addCleanup(restore_event, middle)
        with connect_db() as connection:
            connection.execute(
                "UPDATE audit_events SET event = jsonb_set(event, '{attempt_count}', '999') WHERE sequence = %s",
                (middle["sequence"],),
            )
        self.assertEqual(self.verify(), {"status": "broken", "sequence": middle["sequence"], "reason": "hash_mismatch"})

    def test_verify_detects_middle_row_deletion(self):
        _, middle, _ = self.seed_three_events()
        self.addCleanup(restore_event, middle)
        with connect_db() as connection:
            connection.execute("DELETE FROM audit_events WHERE sequence = %s", (middle["sequence"],))
        self.assertEqual(self.verify(), {"status": "broken", "sequence": middle["sequence"], "reason": "missing_record"})

    def test_audit_insert_failure_rolls_back_terminal_result(self):
        agent = self.authorize_agent()
        key = uuid4().hex
        tool_input = {"reference": f"audit-atomic-{key}"}
        constraint = sql.Identifier(f"test_reject_terminal_{uuid4().hex}")
        with connect_db() as connection:
            connection.execute(sql.SQL("""
                ALTER TABLE audit_events ADD CONSTRAINT {} CHECK (
                    event->>'agent_id' IS DISTINCT FROM {} OR event->>'type' <> 'operation_terminal'
                )
            """).format(constraint, sql.Literal(agent)))
        before = request_count()
        try:
            status, _, body = request_json(demo_call(tool_input, agent, key=key))
            self.assertEqual((status, body["error"]["code"]), (503, "service_unavailable"))
            with connect_db() as connection:
                pending = connection.execute(
                    "SELECT operation_id, response_status, response_body FROM tool_calls WHERE agent_id = %s",
                    (agent,),
                ).fetchone()
            self.assertIsNone(pending["response_status"])
            self.assertIsNone(pending["response_body"])
            self.assertEqual(events_for_agent(agent), [])
        finally:
            with connect_db() as connection:
                connection.execute(sql.SQL("ALTER TABLE audit_events DROP CONSTRAINT {}").format(constraint))

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with running_gateway(port) as (gateway_url, _):
            [terminal] = events_for_agent(agent)
            self.assertEqual(terminal["event"]["type"], "operation_terminal")
            self.assertEqual(terminal["event"]["operation_id"], pending["operation_id"])
            self.assertEqual(terminal["event"]["attempt_count"], 1)
            status, _, body = request_json(demo_call(tool_input, agent, gateway_url, key=key))
            self.assertEqual((status, body["operation_id"]), (200, pending["operation_id"]))
        self.assertEqual(request_count(), before + 1)
        self.assertEqual(self.verify(), {"status": "ok"})
