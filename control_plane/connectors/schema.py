"""Check arguments against the JSON Schema subset tools use.

The model's arguments are untrusted, so the executor checks them again. Errors
name the field, never its value: they end up in the model's context and the
audit log.
"""

from __future__ import annotations

import math
import re
from typing import Any

_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


class InvalidArguments(ValueError):
    """Arguments do not match the schema. The message holds no values."""


def validate(schema: dict[str, Any], value: Any, path: str = "") -> None:
    """Raise :class:`InvalidArguments` unless ``value`` fits. Unknown object keys are refused."""
    name = path or "arguments"
    kind = schema.get("type")
    if kind:
        if not isinstance(value, _TYPES[kind]) or (kind in ("integer", "number") and isinstance(value, bool)):
            raise InvalidArguments(f"'{name}' must be of type {kind}")
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidArguments(f"'{name}' must be a finite number")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidArguments(f"'{name}' must be one of: {', '.join(map(str, schema['enum']))}")

    if isinstance(value, str):
        if "\x00" in value:
            raise InvalidArguments(f"'{name}' contains an invalid character")
        if len(value.strip()) < schema.get("minLength", 0):
            raise InvalidArguments(f"'{name}' is empty or too short")
        if len(value) > schema.get("maxLength", 2_000):
            raise InvalidArguments(f"'{name}' is too long")
        if (pattern := schema.get("pattern")) and not re.fullmatch(pattern, value):
            raise InvalidArguments(f"'{name}' has the wrong format")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidArguments(f"'{name}' must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidArguments(f"'{name}' must be at most {schema['maximum']}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise InvalidArguments(f"'{name}' has too few items")
        if len(value) > schema.get("maxItems", 100):
            raise InvalidArguments(f"'{name}' has too many items")
        for index, item in enumerate(value):
            validate(schema.get("items", {}), item, f"{name}[{index}]")
    elif isinstance(value, dict):
        properties = schema.get("properties", {})
        prefix = f"{path}." if path else ""
        if value.keys() - properties.keys():
            raise InvalidArguments(f"'{name}' has an unknown field; allowed: {', '.join(properties) or 'none'}")
        for required in schema.get("required", ()):
            if required not in value:
                raise InvalidArguments(f"'{prefix}{required}' is required")
        for key, item in value.items():
            validate(properties[key], item, f"{prefix}{key}")
