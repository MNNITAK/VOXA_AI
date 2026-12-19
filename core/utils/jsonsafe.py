"""Making a value that every JSON parser and Postgres accept.

``NaN`` is not JSON, and Postgres stores neither it nor ``\\u0000``. One such
value in a call report would make the whole report unstorable, however often it
is sent.
"""

from __future__ import annotations

import math
from typing import Any


def json_safe(value: Any) -> Any:
    """``value`` with non-finite numbers as None and unstorable characters removed."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        # Half a surrogate pair has no UTF-8 encoding.
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {json_safe(str(k)): json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    return value
