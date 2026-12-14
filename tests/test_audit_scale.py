import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import audit
from database import connect_db
from test_audit import request_json, restore_event
from test_tool_calls import GATEWAY_URL


def latest_row():
    with connect_db() as connection:
        return connection.execute("SELECT * FROM audit_events ORDER BY sequence DESC LIMIT 1").fetchone()


def checkpoint():
    with connect_db() as connection:
        return audit.chain_positions(connection)[0]


def append(agent, tool="demo"):
    audit.append_request_event({"type": "request_denied", "agent_id": agent, "tool_name": tool, "reason": "test"})


class AuditScaleTest(unittest.TestCase):
    def verify(self):
        status, _, body = request_json(f"{GATEWAY_URL}/audit/verify")
        self.assertEqual(status, 200)
        return body

    def page(self, **params):
        return request_json(f"{GATEWAY_URL}/audit?{urlencode(params)}")

    def test_checkpoint_does_not_hide_deletion_of_newest_row(self):
        append(uuid4().hex)
        append(uuid4().hex)
        [last, previous] = self.newest_rows(2)
        self.assertEqual(self.verify(), {"status": "ok"})
        before = checkpoint()
        self.assertEqual(before["sequence"], last["sequence"])
        self.addCleanup(restore_event, last)
        with connect_db() as connection:
            connection.execute("DELETE FROM audit_events WHERE sequence = %s", (last["sequence"],))
        after = checkpoint()
        self.assertEqual(after["sequence"], 0)
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertEqual(latest_row()["sequence"], previous["sequence"])
        self.assertEqual(self.verify(), {"status": "broken", "sequence": last["sequence"], "reason": "missing_record"})

    def newest_rows(self, count):
        with connect_db() as connection:
            return connection.execute(
                "SELECT * FROM audit_events ORDER BY sequence DESC LIMIT %s", (count,)
            ).fetchall()

    def test_historical_edit_invalidates_checkpoint_even_during_verification(self):
        agent = uuid4().hex
        append(agent)
        old_row = latest_row()
        append(agent)
        self.assertEqual(self.verify(), {"status": "ok"})
        before = checkpoint()
        append(agent)
        suffix = latest_row()["sequence"]
        self.addCleanup(restore_event, old_row)
        _, _, first = self.page(agent_id=agent, limit=1)
        self.assertIsNotNone(first["next_cursor"])

        scanning, resume = Event(), Event()
        original_digest = audit.event_digest

        def pause_at_suffix(sequence, previous_hash, event):
            if sequence == suffix:
                scanning.set()
                self.assertTrue(resume.wait(timeout=10))
            return original_digest(sequence, previous_hash, event)

        with patch("audit.event_digest", side_effect=pause_at_suffix), ThreadPoolExecutor(1) as pool:
            verifying = pool.submit(audit.verify_chain)
            try:
                self.assertTrue(scanning.wait(timeout=5))
                with connect_db() as connection:
                    connection.execute(
                        "UPDATE audit_events SET event = jsonb_set(event, '{reason}', '\"edited\"') WHERE sequence = %s",
                        (old_row["sequence"],),
                    )
            finally:
                resume.set()
            self.assertEqual(verifying.result(timeout=5), {"status": "ok"})

        invalidated = checkpoint()
        self.assertEqual(invalidated["sequence"], 0)
        self.assertEqual(invalidated["revision"], before["revision"] + 1)
        self.assertEqual(self.verify(), {"status": "broken", "sequence": old_row["sequence"], "reason": "hash_mismatch"})
        status, _, body = self.page(cursor=first["next_cursor"])
        self.assertEqual((status, body["error"]["code"]), (409, "audit_snapshot_changed"))

    def test_truncate_invalidates_checkpoint_in_same_transaction(self):
        append(uuid4().hex)
        self.assertEqual(self.verify(), {"status": "ok"})
        before = checkpoint()
        with connect_db() as connection:
            with connection.transaction(force_rollback=True):
                connection.execute("TRUNCATE audit_events")
                invalidated, head = audit.chain_positions(connection)
                self.assertEqual(invalidated, {
                    "sequence": 0, "event_hash": audit.GENESIS_HASH, "revision": before["revision"] + 1,
                })
                self.assertEqual(head["sequence"], before["sequence"])
        self.assertEqual(checkpoint(), before)
        self.assertEqual(self.verify(), {"status": "ok"})

    def test_snapshot_verification_checks_only_new_rows_during_concurrent_append(self):
        agent = uuid4().hex
        append(agent)
        self.assertEqual(self.verify(), {"status": "ok"})
        append(agent)
        snapshot_head = latest_row()["sequence"]
        scanning, resume = Event(), Event()
        original_digest = audit.event_digest

        def pause_at_snapshot_head(sequence, previous_hash, event):
            if sequence == snapshot_head:
                scanning.set()
                self.assertTrue(resume.wait(timeout=10))
            return original_digest(sequence, previous_hash, event)

        with patch("audit.event_digest", side_effect=pause_at_snapshot_head), ThreadPoolExecutor(1) as pool:
            verifying = pool.submit(audit.verify_chain)
            try:
                self.assertTrue(scanning.wait(timeout=5))
                append(agent)
            finally:
                resume.set()
            self.assertEqual(verifying.result(timeout=5), {"status": "ok"})
        self.assertEqual(checkpoint()["sequence"], snapshot_head)

        with patch("audit.event_digest", wraps=original_digest) as hashes:
            self.assertEqual(audit.verify_chain(), {"status": "ok"})
            hashes.assert_called_once()
            self.assertEqual(hashes.call_args.args[0], snapshot_head + 1)
            hashes.reset_mock()
            self.assertEqual(audit.verify_chain(), {"status": "ok"})
            hashes.assert_not_called()

    def test_filtered_cursor_keeps_its_window_during_concurrent_appends(self):
        agent = uuid4().hex
        append(agent)
        lower = latest_row()["event"]["occurred_at"]
        append(agent)
        from_time = latest_row()["event"]["occurred_at"]
        for _ in range(4):
            append(agent)
            append(agent, tool="slow")
            append("other-agent")
        status, _, bounded = self.page(agent_id=agent, tool_name="demo", from_time=lower, to_time=from_time)
        self.assertEqual(status, 200)
        self.assertEqual([row["event"]["occurred_at"] for row in bounded["events"]], [lower])

        filters = {"agent_id": agent, "tool_name": "demo", "from_time": from_time,
                   "to_time": (datetime.now(UTC) + timedelta(days=1)).isoformat()}
        status, _, first = self.page(limit=2, **filters)
        self.assertEqual(status, 200)
        self.assertEqual(len(first["events"]), 2)
        boundary = first["snapshot_sequence"]
        start = Barrier(5)

        def append_new():
            start.wait(timeout=5)
            append(agent)

        with ThreadPoolExecutor(4) as pool:
            pending = [pool.submit(append_new) for _ in range(4)]
            start.wait(timeout=5)
            sequence_ids = [row["sequence"] for row in first["events"]]
            cursor = first["next_cursor"]
            while cursor:
                status, _, page = self.page(limit=2, cursor=cursor, **filters)
                self.assertEqual(status, 200)
                self.assertEqual(page["snapshot_sequence"], boundary)
                sequence_ids.extend(row["sequence"] for row in page["events"])
                cursor = page["next_cursor"]
            for future in pending:
                future.result(timeout=5)
        self.assertEqual(sequence_ids, sorted(set(sequence_ids)))
        self.assertEqual(len(sequence_ids), 5)
        self.assertLessEqual(sequence_ids[-1], boundary)
        _, _, current = self.page(limit=20, **filters)
        self.assertEqual(len(current["events"]), 9)
        self.assertTrue(all(row["event"]["agent_id"] == agent and row["event"]["tool_name"] == "demo"
                            for row in current["events"]))
        status, _, changed = self.page(cursor=first["next_cursor"], tool_name="slow")
        self.assertEqual((status, changed["error"]["code"]), (422, "invalid_audit_query"))
        status, _, invalid = self.page(cursor="invalid!")
        self.assertEqual((status, invalid["error"]["code"]), (422, "invalid_audit_query"))
