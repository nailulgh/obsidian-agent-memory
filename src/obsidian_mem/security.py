"""Pre-write secret redaction gate (zero external dependencies)."""

from __future__ import annotations

import re


REDACTED_PLACEHOLDER = "[REDACTED-SECRET]"

# Ordered from most-specific multi-line blocks down to single-token patterns.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9\-_]{20,}\b"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
        REDACTED_PLACEHOLDER,
    ),
    (
        re.compile(r"(\bBearer\s+)[A-Za-z0-9._\-]{24,}\b", re.IGNORECASE),
        r"\1" + REDACTED_PLACEHOLDER,
    ),
)


def redact_secrets(text: str | None) -> tuple[str | None, int]:
    """Redact common credential/API-key patterns before persisting to event log or Markdown."""
    if text is None:
        return None, 0
    current = text
    total = 0
    for pattern, replacement in _SECRET_PATTERNS:
        current, count = pattern.subn(replacement, current)
        total += count
    return current, total


def redact_list(items: list[str]) -> tuple[list[str], int]:
    """Apply secret redaction across a list of strings."""
    cleaned: list[str] = []
    total = 0
    for item in items:
        redacted, count = redact_secrets(item)
        total += count
        cleaned.append(redacted if redacted is not None else "")
    return cleaned, total
