DEMO_SCHEMA = {
    "type": "object",
    "properties": {"reference": {"type": "string", "minLength": 1}},
    "required": ["reference"],
    "additionalProperties": False,
}


def reference_schema(**optional):
    return {**DEMO_SCHEMA, "properties": {**DEMO_SCHEMA["properties"], **optional}}


DEMO_TOOLS = {
    "demo": {"input_schema": DEMO_SCHEMA},
    "slow": {
        "input_schema": reference_schema(delay_seconds={"type": "number", "minimum": 0, "maximum": 10}),
        "concurrency_limit": 5,
    },
    "flaky": {
        "input_schema": reference_schema(failure_rate={"type": "number", "minimum": 0, "maximum": 1}),
    },
    "personal-data": {
        "input_schema": DEMO_SCHEMA,
        "filters": {"mask_personal_data": True},
    },
    "hostile": {
        "input_schema": {
            **reference_schema(
                url={"type": "string", "minLength": 1},
                mode={"enum": ["safe", "injection", "oversized", "wrong_shape"]},
            ),
            "required": ["url"],
        },
        "filters": {
            "url_guard": True,
            "untrusted_output": {
                "max_bytes": 1024,
                "schema": {
                    "type": "object",
                    "properties": {"url": {"type": "string"}, "status": {"type": "string"}},
                    "required": ["url", "status"],
                    "additionalProperties": False,
                },
            },
        },
    },
    "destructive": {"input_schema": DEMO_SCHEMA, "risk_level": "destructive"},
}
