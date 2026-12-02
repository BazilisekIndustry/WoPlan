"""Storage helpers for formatted task descriptions."""
from __future__ import annotations

import json


FORMAT_MARKER = "woplan-task-description-v1:"
STYLE_OPTIONS = {
    "Normální text": "plain",
    "Odrážky (•)": "bullet",
    "Číslovaný seznam (1.)": "numbered",
}
SIZE_OPTIONS = {"Malé": 8, "Normální": 10, "Velké": 12}


def parse_task_description(value: str | None) -> dict:
    """Return editable fields; legacy plain text remains plain text."""
    raw = value or ""
    if raw.startswith(FORMAT_MARKER):
        try:
            data = json.loads(raw[len(FORMAT_MARKER):])
            if isinstance(data, dict) and data.get("version") == 1:
                return {
                    "text": str(data.get("text") or ""),
                    "style": data.get("style") if data.get("style") in {"plain", "bullet", "numbered"} else "plain",
                    "size": int(data.get("size", 10)) if int(data.get("size", 10)) in {8, 10, 12} else 10,
                }
        except (ValueError, TypeError):
            pass
    return {"text": raw, "style": "plain", "size": 10}


def serialize_task_description(text: str, style: str, size: int) -> str:
    content = text.strip()
    if not content:
        return ""
    payload = {"version": 1, "text": content, "style": style if style in {"plain", "bullet", "numbered"} else "plain", "size": size if size in {8, 10, 12} else 10}
    return FORMAT_MARKER + json.dumps(payload, ensure_ascii=False)
