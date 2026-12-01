"""Remote transport compatibility only; not a network listener or authenticator.

Keep the existing stdio result contract unchanged. The optional gateway can
project the authoritative structured tool payload into TextContent for clients
that currently ignore structuredContent (e.g. Gemini Apps).
"""
from __future__ import annotations

import json
from typing import Any


def text_compatible_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    """Return a new envelope, preserving structured data and all original content.

    This adapter is only for FolderBridge CallToolResult envelopes. It never
    truncates, retries, executes a tool, or changes the original result. Apply
    it after an authenticated call has completed. Clients that already consume
    structuredContent should receive the original envelope instead.
    """
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        return result
    canonical = {
        "type": "text",
        "text": json.dumps(
            structured, ensure_ascii=False, allow_nan=False, sort_keys=True,
            separators=(",", ":"),
        ),
    }
    original = result.get("content")
    if not isinstance(original, list):
        return result
    if canonical in original:
        return result
    if len(original) == 1 and isinstance(original[0], dict) and original[0].get("type") == "text":
        # A single text block can be authoritative content, e.g. skill-engine
        # get returns the skill body here and only metadata in structuredContent.
        # Preserve it; do not assume every text block is a disposable preview.
        content = [canonical, *original]
    else:
        # Explicit image/audio/mixed content remains intact; supply the
        # authoritative metadata alongside it, not as base64 text.
        content = [*original, canonical]
    return {**result, "content": content}
