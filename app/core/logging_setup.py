"""
Structured logging with secret redaction (B14).

- LOG_FORMAT=json: one JSON object per line (request_id included when set).
- LOG_FORMAT=text: human-readable for local development.
A redaction filter masks anything that looks like a password, token or secret
before it reaches any handler.
"""

import contextvars
import json
import logging
import re
import sys
from datetime import UTC, datetime

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_SECRET_KEYS = r"(password|passwd|secret|token|authorization|api[_-]?key|totp|otp|code)"  # noqa: S105 (a regex, not a secret)
_KV_PATTERN = re.compile(
    rf"(?i)((?<![A-Za-z_])['\"]?{_SECRET_KEYS}['\"]?\s*[:=]\s*)(['\"]?)([^'\"\s,}}]+)"
)
_BEARER_PATTERN = re.compile(r"(?i)bearer\s+[A-Za-z0-9\-_.=]+")
_JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    text = _BEARER_PATTERN.sub("Bearer [REDACTED]", text)
    text = _JWT_PATTERN.sub("[REDACTED_JWT]", text)
    return _KV_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(3)}[REDACTED]", text)


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        record.msg = redact(message)
        record.args = ()
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RedactionFilter())
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s: %(message)s")
        )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level, logging.INFO))
    # Quiet chatty libraries
    for noisy in ("httpx", "httpcore", "hpack", "gmqtt"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
