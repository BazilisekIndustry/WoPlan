"""Storage helpers for Quill rich-text task descriptions."""
from __future__ import annotations

from html import escape
from html.parser import HTMLParser
import json


FORMAT_MARKER = "woplan-task-description-v1:"


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip(): self.parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"p", "div", "li", "br"}: self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "div", "li"}: self.parts.append("\n")


def _plain_html(text: str) -> str:
    return "".join(f"<p>{escape(line) or '<br>'}</p>" for line in text.splitlines()) or ""


def parse_task_description(value: str | None) -> dict:
    """Return HTML for the editor and readable text for summaries; accept legacy rows."""
    raw = value or ""
    if raw.startswith(FORMAT_MARKER):
        try:
            data = json.loads(raw[len(FORMAT_MARKER):])
            if isinstance(data, dict) and data.get("version") == 2:
                html = str(data.get("html") or "")
                extractor = _TextExtractor(); extractor.feed(html)
                return {"html": html, "text": " ".join(" ".join(extractor.parts).split())}
            if isinstance(data, dict) and data.get("version") == 1:
                text, style, size = str(data.get("text") or ""), data.get("style", "plain"), data.get("size", 10)
                escaped = _plain_html(text)
                lines = [line for line in text.splitlines() if line.strip()]
                size_class = "small" if size == 8 else "large" if size == 12 else None
                if style in {"bullet", "numbered"}:
                    tag = "ul" if style == "bullet" else "ol"
                    list_style = "bullet" if style == "bullet" else "ordered"
                    list_items = []
                    for line in lines:
                        line_html = escape(line)
                        if size_class: line_html = f"<span class='ql-size-{size_class}'>{line_html}</span>"
                        list_items.append(f"<li data-list='{list_style}'>{line_html}</li>")
                    escaped = f"<{tag}>" + "".join(list_items) + f"</{tag}>"
                elif size_class:
                    escaped = "".join(f"<p><span class='ql-size-{size_class}'>{escape(line) or '<br>'}</span></p>" for line in text.splitlines())
                extractor = _TextExtractor(); extractor.feed(escaped)
                return {"html": escaped, "text": " ".join(" ".join(extractor.parts).split())}
        except (ValueError, TypeError):
            pass
    html = _plain_html(raw)
    return {"html": html, "text": raw}


def serialize_task_description(html: str | None) -> str:
    content = (html or "").strip()
    if not content: return ""
    extractor = _TextExtractor(); extractor.feed(content)
    if not "".join(extractor.parts).strip(): return ""
    return FORMAT_MARKER + json.dumps({"version": 2, "html": content}, ensure_ascii=False)
