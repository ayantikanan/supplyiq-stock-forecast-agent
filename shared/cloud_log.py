"""Logs for Cloud Logging.

On Cloud Run (K_SERVICE is set) every log line is written to stdout as one JSON
object with a `severity` field, which Cloud Logging reads as the log level. Extra
fields such as run_id and agent become searchable labels, e.g. in Logs Explorer:

    resource.type="cloud_run_revision" jsonPayload.run_id="cb20bdef2729"

Off Cloud Run (a laptop) the normal readable text format is kept.

    from shared.cloud_log import get_logger
    log = get_logger(__name__)
    log.info("agent finished", extra={"run_id": rid, "agent": "forecaster"})
"""
from __future__ import annotations

import json
import logging
import os
import sys

_FIELDS = ("run_id", "agent", "table", "event")      # extra= keys copied into the JSON
_done = False


class _CloudJson(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "service": os.environ.get("K_SERVICE", ""),
            "logging.googleapis.com/sourceLocation": {
                "file": record.pathname, "line": record.lineno, "function": record.funcName},
        }
        for f in _FIELDS:
            v = getattr(record, f, None)
            if v is not None:
                entry[f] = v
        if record.exc_info:
            entry["message"] += "\n" + self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup(level: int = logging.INFO) -> None:
    """Configure the root logger once: JSON on Cloud Run, text elsewhere."""
    global _done
    if _done:
        return
    handler = logging.StreamHandler(sys.stdout)
    if os.environ.get("K_SERVICE"):
        handler.setFormatter(_CloudJson())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    _done = True


def get_logger(name: str) -> logging.Logger:
    setup()
    return logging.getLogger(name)
