"""Shared sanitization utilities for CSS/HTML template interpolation."""

from __future__ import annotations

import re


def sanitize_css_string(text: str) -> str:
    """Strips quotes, backslashes, angle brackets, and control/newline chars for CSS content literals."""
    cleaned = re.sub(r"[\r\n\x00-\x1f]+", " ", str(text or ""))
    return (
        cleaned.replace('"', "'")
        .replace("\\", "")
        .replace("<", "")
        .replace(">", "")
        .strip()
    )
