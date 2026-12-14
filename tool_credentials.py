import json
from base64 import b64decode
from os import urandom
from re import fullmatch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from settings import settings


class CredentialUnavailable(Exception):
    pass


def initialize(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tool_credential_admins (
            agent_id text PRIMARY KEY
        )
    """)
    connection.execute("""
        INSERT INTO tool_credential_admins (agent_id) VALUES ('credential-admin-demo')
        ON CONFLICT DO NOTHING
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS tool_credential_versions (
            tool_name text NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
            version bigint NOT NULL,
            ciphertext bytea NOT NULL,
            PRIMARY KEY (tool_name, version)
        )
    """)
    connection.execute("ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS credential_version bigint")


def is_admin(connection, agent_id):
    return connection.execute(
        "SELECT 1 FROM tool_credential_admins WHERE agent_id = %s", (agent_id,)
    ).fetchone() is not None


def valid_token(value):
    return isinstance(value, str) and len(value) <= 4096 and fullmatch(r"[A-Za-z0-9._~+/\-]+=*", value) is not None


def cipher():
    try:
        key = b64decode(settings.tool_credential_encryption_key, altchars=b"-_", validate=True)
        if len(key) == 32:
            return AESGCM(key)
    except ValueError:
        pass
    raise CredentialUnavailable


def associated_data(tool_name, version):
    return json.dumps([tool_name, version], separators=(",", ":")).encode()


def rotate(connection, tool_name, token):
    # Lock the registered tool so concurrent rotations allocate distinct versions.
    tool = connection.execute("SELECT name FROM tools WHERE name = %s FOR UPDATE", (tool_name,)).fetchone()
    if tool is None:
        return None
    version = connection.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 AS version FROM tool_credential_versions WHERE tool_name = %s",
        (tool_name,),
    ).fetchone()["version"]
    nonce = urandom(12)
    ciphertext = nonce + cipher().encrypt(nonce, token.encode("ascii"), associated_data(tool_name, version))
    connection.execute(
        "INSERT INTO tool_credential_versions (tool_name, version, ciphertext) VALUES (%s, %s, %s)",
        (tool_name, version, ciphertext),
    )
    return version


def for_attempt(connection, operation_id, tool_name, *, first_attempt=False):
    if first_attempt:
        row = connection.execute(
            """
            SELECT version, ciphertext FROM tool_credential_versions
            WHERE tool_name = %s ORDER BY version DESC LIMIT 1
            """,
            (tool_name,),
        ).fetchone()
        if row is None:
            return None, None
    else:
        saved = connection.execute(
            "SELECT credential_version FROM tool_calls WHERE operation_id = %s", (operation_id,)
        ).fetchone()
        if saved["credential_version"] is None:
            return None, None
        row = connection.execute(
            "SELECT version, ciphertext FROM tool_credential_versions WHERE tool_name = %s AND version = %s",
            (tool_name, saved["credential_version"]),
        ).fetchone()
        if row is None:
            raise CredentialUnavailable
    version, ciphertext = row["version"], row["ciphertext"]
    return version, decrypt_token(tool_name, version, ciphertext)


def decrypt_token(tool_name, version, ciphertext):
    try:
        token = cipher().decrypt(ciphertext[:12], ciphertext[12:], associated_data(tool_name, version)).decode("ascii")
    except (ValueError, InvalidTag):
        raise CredentialUnavailable from None
    if not valid_token(token):
        raise CredentialUnavailable
    return token


def retained_tokens(connection, tool_name):
    rows = connection.execute(
        "SELECT version, ciphertext FROM tool_credential_versions WHERE tool_name = %s", (tool_name,)
    )
    return [decrypt_token(tool_name, row["version"], row["ciphertext"]) for row in rows]
