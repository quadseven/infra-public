#!/usr/bin/env python3
"""Shared stdlib-only YAML scanning helpers for workflow guard scripts.

Guard scripts under `.github/scripts/` run in bare Python environments with
no third-party YAML package installed. This module centralizes scalar
unquoting, block-scalar scanning, and top-level `on:` / `pull_request`
trigger detection so scripts share one set of rules.
"""

from __future__ import annotations

import re

BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:\s+#.*)?$")
ON_HEADER_RE = re.compile(r"^on:\s*(.*)$")
PR_TRIGGER_RE = re.compile(r"^ {2}pull_request:\s*")


def unquote_scalar(raw: str) -> str:
    """Return a one-line YAML scalar with matching quotes and comments removed."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1]
        if text[0] == '"':
            return inner.replace('\\"', '"')
        return inner.replace("''", "'")
    return re.sub(r"\s+#.*$", "", text)


def is_block_scalar(raw: str) -> bool:
    """True when `raw` is a YAML block scalar opener (`|`, `|-`, `>`, `>-`, ...)."""
    return bool(BLOCK_SCALAR_RE.match(raw.strip()))


def read_block_scalar(
    lines: list[str],
    start: int,
    min_indent: int,
    *,
    join_with: str = "\n",
    strip_lines: bool = False,
) -> tuple[str, int]:
    """Collect indented lines of a block scalar opened at `start`.

    Returns `(text, next_index)` where `next_index` is the index of the first
    line after the block scalar. Blank lines stay inside the block; any
    non-blank line with fewer than `min_indent` leading spaces ends it.
    """
    body: list[str] = []
    index = start + 1
    while index < len(lines):
        line = lines[index]
        if line.strip() and (len(line) - len(line.lstrip(" "))) < min_indent:
            break
        if strip_lines:
            stripped = line.strip()
            if stripped:
                body.append(stripped)
        else:
            body.append(line)
        index += 1
    return join_with.join(body), index


def extract_on_block(lines: list[str]) -> tuple[str, list[str]] | None:
    """Return `(inline_value, block_lines)` for the top-level `on:` trigger.

    Returns None when no top-level `on:` key is present.
    """
    for index, line in enumerate(lines):
        match = ON_HEADER_RE.match(line)
        if not match:
            continue
        end = _on_block_end(lines, index + 1)
        return match.group(1), lines[index + 1 : end]
    return None


def _on_block_end(lines: list[str], start: int) -> int:
    for index in range(start, len(lines)):
        line = lines[index]
        if line.strip() and not line[:1].isspace() and not line.startswith("#"):
            return index
    return len(lines)


def _inline_triggers(value: str) -> set[str]:
    without_comment = re.sub(r"#.*$", "", value)
    cleaned = without_comment.strip().strip("[]{}").replace('"', "").replace("'", "")
    return {part.strip() for part in cleaned.split(",") if part.strip()}


def has_pull_request_trigger(lines: list[str]) -> bool:
    """True when the workflow's top-level `on:` block declares `pull_request`.

    `pull_request_target` is a different trigger and does not match.
    """
    on_block = extract_on_block(lines)
    if on_block is None:
        return False
    inline, block = on_block
    if "pull_request" in _inline_triggers(inline):
        return True
    return any(PR_TRIGGER_RE.match(line) for line in block)
