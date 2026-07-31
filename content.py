# -*- coding: utf-8 -*-
"""Pure helpers: content extraction, text formatting, and constants.

All functions here are stateless and have no dependency on the channel
instance, keeping the mixins in :mod:`better_discord` thin and focused.
"""
from __future__ import annotations

import json
import re
from typing import Any

# Circled digits used as table -> image position markers (①, ②, …).
CIRCLED_DIGITS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


# ── content extraction ──────────────────────────────────────────────────────

def extract_text(value: Any) -> str:
    """Best-effort conversion of a message content value into plain text."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                 for i in value]
        return "\n".join(p for p in parts if p)
    t = getattr(value, "text", None)
    if isinstance(value, dict):
        t = t or value.get("text")
    return str(t) if t else str(value)


def strip_think_tags(text: str) -> str:
    """Remove <think>…</think> blocks, keeping only visible text."""
    if not text:
        return text
    return _THINK_RE.sub("", text).strip()


def unwrap(data: Any) -> dict | None:
    """Extract the inner dict payload from a tool/plugin event envelope."""
    if isinstance(data, dict):
        inner = data.get("data", data)
        return inner if isinstance(inner, dict) else None
    if isinstance(data, (list, tuple)):
        for item in data:
            d = getattr(item, "data", None)
            if isinstance(d, dict):
                return d
            if isinstance(item, dict) and isinstance(item.get("data"), dict):
                return item["data"]
        if len(data) == 1:
            item = data[0]
            t = getattr(item, "text", None)
            if isinstance(item, dict):
                t = t or item.get("text")
            if t:
                try:
                    parsed = json.loads(str(t))
                    if isinstance(parsed, dict):
                        return parsed
                except (json.JSONDecodeError, TypeError):
                    pass
        return None
    try:
        parsed = json.loads(str(data))
        if isinstance(parsed, dict):
            return parsed.get("data", parsed)
        if isinstance(parsed, list) and len(parsed) == 1:
            item = parsed[0]
            if isinstance(item, dict) and "text" in item:
                try:
                    return json.loads(item["text"])
                except (json.JSONDecodeError, TypeError):
                    pass
    except (json.JSONDecodeError, TypeError):
        pass
    return None


def tool_info(content: Any, *, is_output: bool) -> tuple[str | None, Any, str | None]:
    """Return (tool_name, payload, call_id) from a tool/plugin event content."""
    data = unwrap(content)
    if not data:
        return None, None, None
    name, call_id = data.get("name"), data.get("call_id")
    payload = data.get("output") if (is_output and data.get("output") is not None) else data.get("arguments")
    if name or call_id:
        return name, payload, call_id
    if is_output:
        return None, data, None
    return None, None, None


# ── formatting helpers ──────────────────────────────────────────────────────

def trunc(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def parse_json(text: str) -> Any:
    """Parse text, tolerating ```json fences. Returns None on failure."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        body = lines[1:-1] if lines[-1].strip() == "```" else lines[1:]
        text = "\n".join(body).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def to_fields(payload: Any, max_val: int = 900) -> dict[str, str] | None:
    """Convert a payload into embed field name/value pairs."""
    if payload is None:
        return None
    if isinstance(payload, str):
        obj = parse_json(payload)
        return {"result": payload} if obj is None else to_fields(obj, max_val)
    if isinstance(payload, (list, tuple)):
        texts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                 for i in payload]
        texts = [t for t in texts if t]
        if not texts:
            return None
        if len(texts) == 1:
            obj = parse_json(texts[0])
            return {"result": texts[0]} if obj is None else to_fields(obj, max_val)
        return {"result": "\n".join(texts)}
    if isinstance(payload, dict):
        if not payload:
            return None
        if len(payload) > 30:
            return {"result": json.dumps(payload, ensure_ascii=False, indent=2)}
        return {
            k: trunc(
                json.dumps(v, ensure_ascii=False, indent=2) if isinstance(v, (dict, list)) else str(v),
                max_val,
            )
            for k, v in payload.items()
        }
    return {"result": str(payload)}


def chunk_text(text: str, limit: int = 1900) -> list[str]:
    """Split text into chunks not exceeding *limit* characters."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 <= limit:
            current = (current + "\n" + line) if current else line
        else:
            if current:
                chunks.append(current)
            if len(line) <= limit:
                current = line
            else:
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                current = line
    if current:
        chunks.append(current)
    return chunks


def strip_md_images(text: str) -> str:
    return re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)


def strip_xml(text: str) -> str:
    """Strip XML-ish tags (thinking/search/results/question/answer) from text."""
    if "<" not in text:
        return text
    text = strip_md_images(text)
    text = re.sub(r"<(?:thinking|search)[^>]*>.*?</(?:thinking|search)>", "", text, flags=re.DOTALL)
    text = re.sub(r"<(?:results|result|source|evidence|snippet)[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:results|result|source|evidence|snippet)>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<question>(.*?)</question>", r"Q: \1", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<answer>(.*?)</answer>", r"A: \1", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"</?[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def safe(text: str, max_len: int = 1800) -> str:
    """Sanitize text for Discord: strip tags/control chars, cap length."""
    text = strip_xml(text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:max_len] + "\n… (truncated)" if len(text) > max_len else text
