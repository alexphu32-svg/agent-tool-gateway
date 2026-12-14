import hmac
import json
from asyncio import timeout
from dataclasses import dataclass
from uuid import uuid4

import httpx
import psycopg

import audit
import request_logs
import tool_filters
from database import connect_db
from settings import settings


@dataclass(frozen=True)
class Delivery:
    delivery_id: str
    operation_id: str
    url: str
    payload: bytes
    attempt: int
    retry_delay: float
    connection: psycopg.Connection


def initialize(connection):
    connection.execute("""
        ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS background boolean NOT NULL DEFAULT false,
                              ADD COLUMN IF NOT EXISTS webhook_url text
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS tool_calls_background_pending ON tool_calls (admitted_at, operation_id)
        WHERE background AND response_status IS NULL
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS webhook_deliveries (
            delivery_id text PRIMARY KEY,
            operation_id text UNIQUE NOT NULL REFERENCES tool_calls (operation_id) ON DELETE CASCADE,
            url text NOT NULL,
            payload bytea NOT NULL,
            attempt_count bigint NOT NULL DEFAULT 0,
            next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            delivered_at timestamptz
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS webhook_deliveries_due ON webhook_deliveries (next_attempt_at, delivery_id)
        WHERE delivered_at IS NULL
    """)


def enqueue_delivery(connection, operation_id, url, status, outcome):
    delivery_id = f"delivery_{uuid4().hex}"
    payload = json.dumps({
        "delivery_id": delivery_id, "operation_id": operation_id, "http_status": status, "outcome": outcome,
    }, sort_keys=True, separators=(",", ":")).encode()
    connection.execute("""
        INSERT INTO webhook_deliveries (delivery_id, operation_id, url, payload) VALUES (%s, %s, %s, %s)
    """, (delivery_id, operation_id, url, payload))


def claim_delivery():
    connection = connect_db()
    delivery = None
    try:
        with connection.transaction():
            candidates = connection.execute("""
                SELECT delivery_id FROM webhook_deliveries
                WHERE delivered_at IS NULL AND next_attempt_at <= clock_timestamp()
                ORDER BY next_attempt_at, delivery_id LIMIT 32
            """).fetchall()
            for candidate in candidates:
                delivery_id = candidate["delivery_id"]
                if not connection.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked", (delivery_id,)
                ).fetchone()["locked"]:
                    continue
                row = connection.execute("""
                    SELECT operation_id, url, payload, attempt_count FROM webhook_deliveries
                    WHERE delivery_id = %s AND delivered_at IS NULL AND next_attempt_at <= clock_timestamp()
                """, (delivery_id,)).fetchone()
                if row is None:
                    connection.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (delivery_id,))
                    continue
                delay = min(settings.webhook_retry_base_seconds * 2 ** min(row["attempt_count"], 32),
                            settings.webhook_retry_max_seconds)
                connection.execute("""
                    UPDATE webhook_deliveries SET attempt_count = attempt_count + 1,
                        next_attempt_at = clock_timestamp() + %s * interval '1 second' WHERE delivery_id = %s
                """, (delay, delivery_id))
                break
            else:
                return None
        delivery = Delivery(delivery_id, row["operation_id"], row["url"], row["payload"],
                            row["attempt_count"] + 1, delay, connection)
        return delivery
    finally:
        if delivery is None:
            connection.close()


def acknowledge_delivery(delivery):
    with delivery.connection.transaction():
        delivery.connection.execute("""
            UPDATE webhook_deliveries SET delivered_at = clock_timestamp() WHERE delivery_id = %s
        """, (delivery.delivery_id,))


def schedule_retry(delivery):
    with delivery.connection.transaction():
        delivery.connection.execute("""
            UPDATE webhook_deliveries SET next_attempt_at = clock_timestamp() + %s * interval '1 second'
            WHERE delivery_id = %s
        """, (delivery.retry_delay, delivery.delivery_id))


async def checked_destination(url):
    try:
        host, port = tool_filters.web_url_address(url)
        async with timeout(settings.tool_timeout_seconds):
            return (await tool_filters.require_public_addresses(host, port))[0]
    except tool_filters.FilterBlock:
        raise
    except Exception as error:
        raise tool_filters.FilterBlock("url_guard", "filter_error", 403) from error


def signature(secret, delivery_id, payload):
    digest = hmac.digest(secret.encode(), delivery_id.encode() + b"." + payload, "sha256")
    return f"sha256={digest.hex()}"


async def send_delivery(delivery):
    try:
        address = await checked_destination(delivery.url)
    except tool_filters.FilterBlock as block:
        return "blocked", block
    try:
        original = httpx.URL(delivery.url)
        headers = {
            "Host": original.netloc.decode("ascii"),
            "Content-Type": "application/json",
            "X-Webhook-Delivery-ID": delivery.delivery_id,
            "X-Webhook-Signature": signature(settings.webhook_signing_secret, delivery.delivery_id, delivery.payload),
        }
        # Connect to the checked IP and preserve the original authority and TLS identity.
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            async with timeout(settings.tool_timeout_seconds):
                async with client.stream(
                    "POST", original.copy_with(host=str(address)), headers=headers, content=delivery.payload,
                    extensions={"sni_hostname": original.raw_host.decode("ascii")},
                ) as response:
                    return "delivered" if response.is_success else "retry", None
    except (TimeoutError, httpx.RequestError, httpx.InvalidURL, ValueError):
        return "retry", None


def log_block(delivery, block):
    with delivery.connection.transaction():
        audit.append_event(delivery.connection, {
            "type": "webhook_blocked", "operation_id": delivery.operation_id, "delivery_id": delivery.delivery_id,
            "filters": [block.audit_event()],
        })


def log_delivery(delivery, outcome):
    request_logs.emit("webhook_attempt", service="gateway", delivery_id=delivery.delivery_id,
                      operation_id=delivery.operation_id, attempt=delivery.attempt, outcome=outcome)
