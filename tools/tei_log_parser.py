"""Parse TEI tracing logs into normalized server-side durations."""
from __future__ import annotations

import re

ANSI_ESCAPE = re.compile(r"\\x1b\\[[0-?]*[ -/]*[@-~]")
DURATION = re.compile(
    r"\\b(?P<key>queue_time|inference_time)\\s*=\\s*['\\\"]?"
    r"(?P<value>[0-9]+(?:\\.[0-9]+)?)\\s*(?P<unit>ns|us|µs|ms|s)?",
    re.IGNORECASE,
)
UNIT_SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "": 1.0}


def parse_server_timings(raw: str) -> tuple[list[float], list[float]]:
    """Extract queue and inference durations from JSON or ANSI/plain TEI logs.

    TEI's tracing subscriber emits key-value fields with units (for example,
    queue_time="2.5s" and inference_time="700ms"). ANSI color sequences are
    removed before parsing so formatting cannot split field names and values.
    """
    clean = ANSI_ESCAPE.sub("", raw)
    queue_values: list[float] = []
    inference_values: list[float] = []
    for line in clean.splitlines():
        # Prefer key/value tracing fields; tolerate JSON-style logs as well.
        for match in DURATION.finditer(line):
            value = float(match.group("value")) * UNIT_SECONDS[match.group("unit").lower() if match.group("unit") else ""]
            target = queue_values if match.group("key").lower() == "queue_time" else inference_values
            target.append(value)
    return queue_values, inference_values
