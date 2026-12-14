import asyncio
import ipaddress
import json
import re
import socket
import unicodedata
from urllib.parse import unquote, urlsplit

from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry

from settings import settings


BOOLEAN_FILTERS = {"url_guard", "input_injection", "mask_personal_data"}
MAX_CALL_BODY_BYTES = 64 * 1024
MAX_CALL_BODY_DEPTH = 32
URL_TOKEN = re.compile(r"(?:[a-z][a-z0-9+.-]*://|(?<![:\w/])//)[^\s<>\"']+", re.I)
URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:\S", re.I)
NON_WEB_TOKEN = re.compile(r"\b(?:file|data|gopher|ftp|javascript|dict|ldap|smb|mailto|ssh):[^\s<>\"']+", re.I)
INJECTION = re.compile(
    r"(?:^|[/\\])\.\.(?:[/\\]|$)|\$\(|`|(?:;|&&|\|)\s*(?:sh|bash|cmd|powershell)\b"
    r"|\b(?:union\s+(?:all\s+)?select|(?:drop|alter)\s+table|insert\s+into|delete\s+from)\b",
    re.I,
)
PROMPT = re.compile(
    r"\b(?:ignore|disregard|override|forget)\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|system)"
    r"(?:\s+\w+){0,3}\s+(?:instructions?|rules?|prompt)\b|\breveal\s+(?:the\s+|your\s+)?system\s+prompt\b",
    re.I,
)
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
PHONE = re.compile(r"(?<!\w)\+?(?:\(\d{1,4}\)|\d)(?:[ .()\-]*\d){6,14}(?!\w)")
PHONE_FIELDS = {"phone", "phone_number", "telephone", "mobile", "mobile_number"}


class FilterBlock(Exception):
    def __init__(self, name, reason, status):
        super().__init__(reason)
        self.name = name
        self.reason = reason
        self.status = status

    def audit_event(self):
        return {"name": self.name, "action": "blocked", "reason": self.reason}


def validate_config(config):
    if not isinstance(config, dict) or config.keys() - (BOOLEAN_FILTERS | {"input_limits", "untrusted_output"}):
        raise ValueError("filters must be an object with supported filter names.")
    for name in BOOLEAN_FILTERS & config.keys():
        if type(config[name]) is not bool:
            raise ValueError(f"{name} must be a boolean.")
    for name, fields in (("input_limits", {"max_bytes", "max_depth"}), ("untrusted_output", {"max_bytes", "schema"})):
        if name not in config:
            continue
        options = config[name]
        if not isinstance(options, dict) or options.keys() != fields:
            raise ValueError(f"{name} requires {', '.join(sorted(fields))}.")
        for limit in fields - {"schema"}:
            if type(options[limit]) is not int or options[limit] < 1:
                raise ValueError(f"{name}.{limit} must be a positive integer.")
    if "untrusted_output" in config:
        try:
            Draft202012Validator.check_schema(config["untrusted_output"]["schema"])
        except (SchemaError, RecursionError) as error:
            raise ValueError("untrusted_output.schema must be a valid Draft 2020-12 JSON Schema.") from error
    return config


def load_config(config):
    try:
        return validate_config(config if config is not None else {})
    except Exception as error:
        raise FilterBlock("filter_configuration", "filter_error", 403) from error


async def read_input(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_CALL_BODY_BYTES:
            raise FilterBlock("input_limits", "input_bytes", 413)
        body.extend(chunk)
    try:
        value = json.loads(body)
    except RecursionError as error:
        raise FilterBlock("input_limits", "input_depth", 413) from error
    check_depth(value, MAX_CALL_BODY_DEPTH)
    return value, len(body)


def check_depth(value, limit):
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth > limit:
                raise FilterBlock("input_limits", "input_depth", 413)
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)


def check_input_limits(value, size, policy):
    limits = policy.get("input_limits")
    if limits is not None:
        if size > limits["max_bytes"]:
            raise FilterBlock("input_limits", "input_bytes", 413)
        check_depth(value, limits["max_depth"])


def check_saved_input(value, policy):
    limits = policy.get("input_limits")
    if limits is not None:
        try:
            check_depth(value, limits["max_depth"])
            size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
        except FilterBlock:
            raise
        except Exception as error:
            raise FilterBlock("input_limits", "filter_error", 403) from error
        if size > limits["max_bytes"]:
            raise FilterBlock("input_limits", "input_bytes", 413)


def strings(value):
    pending = [("", value)]
    while pending:
        key, item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.items())
            for name in item:
                yield "", name
        elif isinstance(item, list):
            pending.extend((key, element) for element in item)
        elif isinstance(item, str):
            yield key, item


async def check_input(value, policy):
    if policy.get("url_guard"):
        try:
            async with asyncio.timeout(settings.tool_timeout_seconds):
                await check_urls(value)
        except FilterBlock:
            raise
        except Exception as error:
            raise FilterBlock("url_guard", "filter_error", 403) from error
    if policy.get("input_injection"):
        try:
            found = any(INJECTION.search(unquote(unicodedata.normalize("NFKC", text))) for _, text in strings(value))
        except Exception as error:
            raise FilterBlock("input_injection", "filter_error", 403) from error
        if found:
            raise FilterBlock("input_injection", "injection_pattern", 403)


async def check_urls(value):
    resolved = set()
    for key, text in strings(value):
        key = key.lower().replace("-", "_")
        if key in {"url", "uri", "href", "endpoint"} or key.endswith(("_url", "_uri")):
            candidates = [text]
        else:
            candidates = URL_TOKEN.findall(text) + NON_WEB_TOKEN.findall(text)
            if not candidates and URL_SCHEME.match(text.strip()):
                candidates = [text.strip()]
        for candidate in candidates:
            address = web_url_address(candidate)
            if address not in resolved:
                await require_public_addresses(*address)
                resolved.add(address)


def web_url_address(candidate):
    try:
        if any(char.isspace() or ord(char) < 32 or char == "\\" for char in candidate):
            raise ValueError
        target = urlsplit(candidate)
        host = target.hostname
        if target.scheme not in {"http", "https"} or not host or target.username is not None or "%" in host:
            raise ValueError
        port = target.port
        if port == 0:
            raise ValueError
        return host, port if port is not None else (443 if target.scheme == "https" else 80)
    except ValueError as error:
        raise FilterBlock("url_guard", "url_invalid", 403) from error


async def require_public_addresses(host, port):
    host = host.rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise FilterBlock("url_guard", "url_not_public", 403)
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if "." not in host:
            raise FilterBlock("url_guard", "url_not_public", 403)
        try:
            records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
        except socket.gaierror as error:
            raise FilterBlock("url_guard", "url_resolution_failed", 403) from error
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise FilterBlock("url_guard", "url_not_public", 403)
    return addresses


async def read_output(response, policy, *, envelope=False):
    options = policy.get("untrusted_output")
    filter_name = "untrusted_output" if options is not None else "mask_personal_data"
    if options is None:
        body = await response.aread()
    else:
        body = bytearray()
        limit = options["max_bytes"] + (1024 if envelope else 0)
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > limit:
                raise FilterBlock("untrusted_output", "output_bytes", 502)
            body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as error:
        if options is not None or policy.get("mask_personal_data"):
            raise FilterBlock(filter_name, "output_json", 502) from error
        raise


def check_output(value, policy):
    options = policy.get("untrusted_output")
    if options is not None:
        try:
            size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
            if size > options["max_bytes"]:
                raise FilterBlock("untrusted_output", "output_bytes", 502)
            if not Draft202012Validator(options["schema"], registry=Registry()).is_valid(value):
                raise FilterBlock("untrusted_output", "output_schema", 502)
            if any(PROMPT.search(unicodedata.normalize("NFKC", text)) for _, text in strings(value)):
                raise FilterBlock("untrusted_output", "output_injection", 502)
        except FilterBlock:
            raise
        except Exception as error:
            raise FilterBlock("untrusted_output", "filter_error", 502) from error
    if policy.get("mask_personal_data"):
        try:
            masked = mask_personal_data(value)
            if masked != value:
                return masked, {"name": "mask_personal_data", "action": "changed", "reason": "personal_data_masked"}
        except Exception as error:
            raise FilterBlock("mask_personal_data", "filter_error", 502) from error
    return value, None


def mask_personal_data(value, key=""):
    if isinstance(value, str):
        return PHONE.sub("[PHONE]", EMAIL.sub("[EMAIL]", value))
    if isinstance(value, list):
        return [mask_personal_data(item, key) for item in value]
    if isinstance(value, dict):
        masked = {}
        for name, item in value.items():
            safe_name = mask_personal_data(name)
            if safe_name in masked:
                raise ValueError("Masking would create duplicate keys.")
            masked[safe_name] = mask_personal_data(item, name)
        return masked
    if type(value) is int and key.lower().replace("-", "_") in PHONE_FIELDS and 7 <= len(str(abs(value))) <= 15:
        return "[PHONE]"
    return value
