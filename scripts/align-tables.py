#!/usr/bin/env python3
"""Align markdown table columns in-place.

Usage: python3 scripts/align-tables.py .ai/*.md

Rewrites every GFM-style table (a header row, a separator row of
`-`/`:`/`|`, then body rows) so each column is padded to its widest cell and
the separator row matches exactly. Leaves everything else in the file
untouched. Safe to re-run — already-aligned tables are rewritten identically.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _split_row(line: str) -> list[str]:
    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|"):
        trimmed = trimmed[:-1]
    return [cell.strip() for cell in trimmed.split("|")]


def _align(cell: str, width: int) -> str:
    return cell.ljust(width)


def _find_tables(lines: list[str]) -> list[tuple[int, int]]:
    """Return (start, end_exclusive) line-index ranges for each table block."""
    tables = []
    i = 0
    while i < len(lines) - 1:
        if "|" in lines[i] and _SEPARATOR_RE.match(lines[i + 1] or ""):
            start = i
            end = i + 2
            while end < len(lines) and "|" in lines[end] and lines[end].strip():
                end += 1
            tables.append((start, end))
            i = end
        else:
            i += 1
    return tables


def _rebuild_table(block: list[str]) -> list[str]:
    header = _split_row(block[0])
    sep_cells = _split_row(block[1])
    body = [_split_row(line) for line in block[2:]]
    n_cols = len(header)

    aligns = []
    for cell in sep_cells:
        left = cell.startswith(":")
        right = cell.endswith(":")
        aligns.append(("center" if left and right else "right" if right else "left"))
    while len(aligns) < n_cols:
        aligns.append("left")

    widths = [len(h) for h in header]
    for row in body:
        for idx in range(n_cols):
            val = row[idx] if idx < len(row) else ""
            widths[idx] = max(widths[idx], len(val))
    widths = [max(w, 3) for w in widths]

    def render_row(cells: list[str]) -> str:
        padded = []
        for idx in range(n_cols):
            val = cells[idx] if idx < len(cells) else ""
            padded.append(_align(val, widths[idx]))
        return "| " + " | ".join(padded) + " |"

    def render_sep() -> str:
        parts = []
        for idx in range(n_cols):
            w = widths[idx]
            align = aligns[idx]
            if align == "center":
                parts.append(":" + "-" * (w - 2) + ":" if w >= 4 else ":-:")
            elif align == "right":
                parts.append("-" * (w - 1) + ":")
            else:
                parts.append("-" * w)
        return "| " + " | ".join(parts) + " |"

    out = [render_row(header), render_sep()]
    out.extend(render_row(row) for row in body)
    return out


def align_file(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    tables = _find_tables(lines)
    if not tables:
        return False

    new_lines: list[str] = []
    cursor = 0
    changed = False
    for start, end in tables:
        new_lines.extend(lines[cursor:start])
        rebuilt = _rebuild_table(lines[start:end])
        if rebuilt != lines[start:end]:
            changed = True
        new_lines.extend(rebuilt)
        cursor = end
    new_lines.extend(lines[cursor:])

    if changed:
        path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return changed


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: align-tables.py FILE [FILE ...]", file=sys.stderr)
        return 1
    any_changed = False
    for arg in argv:
        path = Path(arg)
        if not path.is_file():
            continue
        if align_file(path):
            print(f"aligned: {path}")
            any_changed = True
    if not any_changed:
        print("no changes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
