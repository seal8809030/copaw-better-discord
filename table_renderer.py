# -*- coding: utf-8 -*-
"""Table renderer: Markdown table → dark-themed PNG via Playwright.

Designed to be imported by BetterDiscordChannel. Manages browser lifecycle
with a module-level pool and idle shutdown.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Table data structures
# ---------------------------------------------------------------------------

@dataclass
class TableMatch:
    """A detected markdown table in text."""
    start: int          # character offset in original text
    end: int            # character offset (exclusive)
    headers: List[str]
    rows: List[List[str]]


# ---------------------------------------------------------------------------
# Markdown table detector (state machine — handles code fences correctly)
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^(`{3,}|~{3,})(\S*)")
_CLOSE_FENCE_RE = re.compile(r"^([`~])\1{2,}\s*$")


def extract_tables(text: str) -> List[TableMatch]:
    """Detect markdown tables in *text*, skipping code fences.

    Uses a line-by-line state machine to correctly handle fenced blocks.
    """
    lines = text.split("\n")
    in_fence = False
    fence_marker: Optional[str] = None

    results: List[TableMatch] = []
    current_headers: Optional[List[str]] = None
    current_rows: List[List[str]] = []
    table_start_line = -1

    def _flush():
        nonlocal current_headers, current_rows, table_start_line
        if current_headers is not None and current_rows:
            # Reconstruct start/end byte offsets
            start = sum(len(lines[i]) + 1 for i in range(table_start_line))
            end = sum(len(lines[i]) + 1 for i in range(table_start_line + len(current_rows) + 2))
            end = min(end, len(text))
            results.append(TableMatch(
                start=start, end=end,
                headers=current_headers, rows=current_rows,
            ))
        current_headers = None
        current_rows = []
        table_start_line = -1

    for i, raw_line in enumerate(lines):
        stripped = raw_line.strip()

        # Fence toggle
        m = _FENCE_RE.match(stripped)
        if m:
            if in_fence:
                # Closing fence: must be only fence chars + whitespace, same type, >= length
                cm = _CLOSE_FENCE_RE.match(stripped)
                if cm and len(cm.group(0).rstrip()) >= len(fence_marker or ""):
                    in_fence = False
                    fence_marker = None
            else:
                in_fence = True
                fence_marker = m.group(1)
            continue

        if in_fence:
            continue

        # Table line must contain |
        if "|" not in stripped:
            _flush()
            continue

        # Parse cells
        cells = [c.strip() for c in stripped.split("|")]
        cells = cells[1:-1] if len(cells) > 2 and stripped.startswith("|") and stripped.endswith("|") else cells

        # Separator row?
        if cells and all(re.match(r"^:?-{2,}:?$", c.strip()) for c in cells if c.strip()):
            if current_headers is None:
                # Standalone separator — skip
                continue
            # Separator after headers — just skip
            continue

        # Header row (first non-separator row)
        if current_headers is None:
            if len(cells) >= 2:
                current_headers = cells
                table_start_line = i
            else:
                _flush()
            continue

        # Data row
        if current_headers is not None:
            # Pad or trim to header count
            while len(cells) < len(current_headers):
                cells.append("")
            cells = cells[:len(current_headers)]
            current_rows.append(cells)
            continue

    _flush()
    return results


# ---------------------------------------------------------------------------
# HTML / CSS template
# ---------------------------------------------------------------------------

_TABLE_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
    background: #1e1e2e;
    padding: 0;
    font-family: 'Segoe UI', 'Noto Sans TC', 'Microsoft JhengHei', sans-serif;
    display: inline-block;
}
table {
    border-collapse: collapse;
    background: #2b2d31;
    border-radius: 8px;
    overflow: hidden;
    box-shadow: 0 2px 8px rgba(0,0,0,0.3);
}
th {
    background: #36393f;
    color: #dcddde;
    font-weight: 600;
    padding: 10px 16px;
    text-align: left;
    border-bottom: 2px solid #4f545c;
    white-space: nowrap;
    font-size: 14px;
}
td {
    color: #dcddde;
    padding: 8px 16px;
    border-bottom: 1px solid #40444b;
    font-size: 13px;
    white-space: nowrap;
}
tr:last-child td { border-bottom: none; }
td.num {
    text-align: right;
    font-variant-numeric: tabular-nums;
}
td code, th code {
    background: #1e1e2e;
    padding: 2px 6px;
    border-radius: 4px;
    font-family: 'Consolas', 'Courier New', monospace;
    font-size: 0.9em;
    color: #e06c75;
}
"""


def _escape_html(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_markdown(s: str) -> str:
    """Lightweight markdown → HTML for table cells.

    Supports: **bold**, *italic*, ~~strikethrough~, `inline code`.
    Inline code is extracted first to prevent double-parsing of its content.
    """
    # 1. Extract inline code blocks and replace with placeholders
    code_placeholders = []
    def _save_code(m):
        code_placeholders.append(f"<code>{_escape_html(m.group(1))}</code>")
        return f"\x00CODE{len(code_placeholders)-1}\x00"
    text = re.sub(r"`([^`]+)`", _save_code, s)

    # 2. HTML escape remaining text (excluding already-extracted code)
    text = _escape_html(text)

    # 3. Markdown → HTML replacements on escaped text
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__(.+?)__", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    text = re.sub(r"_(.+?)_", r"<em>\1</em>", text)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)

    # 4. Restore inline code placeholders
    for i, placeholder in enumerate(code_placeholders):
        text = text.replace(f"\x00CODE{i}\x00", placeholder)

    return text


def _detect_numeric_columns(headers: List[str], rows: List[List[str]]) -> List[bool]:
    """Return a bool list indicating which columns should be right-aligned."""
    ncols = len(headers)
    if not rows:
        return [False] * ncols
    result = []
    for col in range(ncols):
        hits = 0
        total = 0
        for row in rows:
            if col < len(row):
                v = row[col].strip().replace(",", "").replace("%", "").replace("$", "")
                if not v:
                    continue
                total += 1
                try:
                    float(v)
                    hits += 1
                except ValueError:
                    pass
        result.append(total > 0 and hits / total > 0.6)
    return result


def _table_to_html(table: TableMatch, max_rows: int = 50) -> str:
    """Convert a TableMatch to an HTML <table> string."""
    headers = table.headers
    rows = table.rows[:max_rows]
    numeric = _detect_numeric_columns(headers, rows)

    parts = ["<table><thead><tr>"]
    for h in headers:
        parts.append(f"<th>{render_markdown(h)}</th>")
    parts.append("</tr></thead><tbody>")
    for row in rows:
        parts.append("<tr>")
        for ci, cell in enumerate(row):
            cls = ' class="num"' if ci < len(numeric) and numeric[ci] else ""
            parts.append(f"<td{cls}>{render_markdown(cell)}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def tables_to_html_page(tables: List[TableMatch], max_rows: int = 50) -> str:
    """Render multiple tables into a complete HTML page."""
    body = "\n".join(_table_to_html(t, max_rows) for t in tables)
    return f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{_TABLE_CSS}</style></head><body>{body}</body></html>"


# ---------------------------------------------------------------------------
# Async renderer (Playwright browser pool)
# ---------------------------------------------------------------------------

class TableRenderer:
    """Manages a shared Playwright browser for table rendering.

    Usage:
        renderer = TableRenderer()
        png_path = await renderer.render(tables)
        renderer.cleanup()  # or let idle shutdown handle it
    """

    def __init__(self, idle_timeout: float = 300) -> None:
        self._playwright = None
        self._browser = None
        self._context = None
        self._idle_timer: Optional[asyncio.Task] = None
        self._idle_timeout = idle_timeout  # seconds
        self._lock = asyncio.Lock()

    async def _ensure_browser(self):
        """Lazily launch Playwright + browser + persistent context."""
        if self._browser and self._context:
            return
        try:
            from playwright.async_api import async_playwright
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True)
            self._context = await self._browser.new_context(device_scale_factor=2)
            logger.debug("TableRenderer: browser launched")
        except Exception:
            logger.warning("TableRenderer: failed to launch browser", exc_info=True)
            raise

    def _reset_idle_timer(self):
        """Reset the idle shutdown timer."""
        if self._idle_timer and not self._idle_timer.done():
            self._idle_timer.cancel()
        self._idle_timer = asyncio.create_task(self._idle_shutdown())

    async def _idle_shutdown(self):
        """Close browser after idle timeout."""
        try:
            await asyncio.sleep(self._idle_timeout)
            await self.close()
            logger.debug("TableRenderer: idle shutdown complete")
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("TableRenderer: idle shutdown error", exc_info=True)

    async def render(self, tables: List[TableMatch], max_rows: int = 50) -> Optional[str]:
        """Render tables to a PNG file. Returns the file path, or None on failure."""
        if not tables:
            return None

        html = tables_to_html_page(tables, max_rows)
        tmp_dir = Path(tempfile.mkdtemp(prefix="bd_table_"))
        tmp_html = tmp_dir / "table.html"
        tmp_png = tmp_dir / "table.png"

        try:
            tmp_html.write_text(html, encoding="utf-8")

            async with self._lock:
                await self._ensure_browser()
                page = await self._context.new_page()
                try:
                    await page.goto(f"file:///{str(tmp_html).replace(os.sep, '/')}")
                    await page.wait_for_load_state("networkidle")
                    # Screenshot just the body content, no excess whitespace
                    body = await page.query_selector("body")
                    if body:
                        box = await body.bounding_box()
                        if box:
                            await page.screenshot(
                                path=str(tmp_png),
                                type="png",
                                clip={"x": box["x"], "y": box["y"],
                                      "width": box["width"], "height": box["height"]},
                            )
                        else:
                            await page.screenshot(path=str(tmp_png), type="png")
                    else:
                        await page.screenshot(path=str(tmp_png), type="png")
                finally:
                    await page.close()

            self._reset_idle_timer()
            return str(tmp_png)
        except Exception:
            logger.warning("TableRenderer: render failed", exc_info=True)
            # Cleanup on failure
            try:
                tmp_html.unlink(missing_ok=True)
                tmp_png.unlink(missing_ok=True)
                tmp_dir.rmdir()
            except Exception:
                pass
            return None

    async def close(self):
        """Close browser and playwright (safe under concurrent calls)."""
        async with self._lock:
            for attr, method in [('_context', 'close'), ('_browser', 'close'), ('_playwright', 'stop')]:
                obj = getattr(self, attr, None)
                if obj:
                    try:
                        await getattr(obj, method)()
                    except Exception:
                        logger.warning("TableRenderer: error closing %s", attr, exc_info=True)
                    setattr(self, attr, None)

    def cleanup_temp(self, png_path: str):
        """Remove the temp directory containing the rendered PNG."""
        try:
            p = Path(png_path)
            if p.parent.exists() and p.parent.name.startswith("bd_table_"):
                p.unlink(missing_ok=True)
                # Remove any sibling html files too
                for f in p.parent.iterdir():
                    f.unlink(missing_ok=True)
                p.parent.rmdir()
        except Exception:
            logger.warning("TableRenderer: cleanup_temp failed", exc_info=True)


# Module-level singleton
_renderer: Optional[TableRenderer] = None


def get_renderer() -> TableRenderer:
    global _renderer
    if _renderer is None:
        _renderer = TableRenderer()
    return _renderer
