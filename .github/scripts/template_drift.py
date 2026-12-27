#!/usr/bin/env python3
"""Check shared documentation against a pinned template checkout."""
import argparse
import re
from pathlib import Path

MARKER = b"<!-- repo-specific below -->"
VARIANTS = ("public", "private")
# The private variant is the public template from this heading down, without
# the one bullet about public runners. sync.public-repo-docs.yml cuts the
# same text in bash; sync_docs_steps_test.py holds the two together.
WORK_RULES = b"## How work moves here"
PUBLIC_ONLY = b"- Runners: this repo is public"
OUTLINE = ("Layout", "Commands", "Checks", "Traps", "Deploy", "Ownership")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")


def split_shared(data: bytes) -> tuple[bytes, bytes]:
    lines = data.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip(b"\r\n") == MARKER:
            return b"".join(lines[:index]), b"".join(lines[index + 1:])
    raise ValueError("missing shared block marker")


def render(templates: Path, name: str, variant: str) -> bytes:
    """One shared file as a repo of this variant carries it."""
    public = (templates / name).read_bytes()
    if variant == "public":
        return public
    private = (templates.parent / "private-repo" / name).read_bytes()
    if name != "AGENTS.md":
        return private
    lines = public.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip(b"\r\n") == WORK_RULES:
            return private + b"".join(rule for rule in lines[index:] if not rule.startswith(PUBLIC_ONLY))
    raise ValueError(f"no line reads {WORK_RULES.decode()!r}")


def headings(text: str):
    """Yield top-level Markdown headings, skipping fenced code."""
    fence = ""
    previous = ""
    for line in text.splitlines():
        match = FENCE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
            continue
        if match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            previous = ""
            continue
        atx = ATX.match(line)
        if atx:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", atx[2] or "").strip()
            yield len(atx[1]), title
            previous = ""
            continue
        underline = SETEXT.match(line)
        if underline and previous:
            yield 1 if underline[1][0] == "=" else 2, previous
            previous = ""
            continue
        previous = line.strip() if not line.startswith(("    ", "\t", "<!--")) else ""


def check(templates: Path, target: Path, variant: str = "public") -> list[str]:
    errors = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        try:
            expected, _ = split_shared(render(templates, name, variant))
            shared, local = split_shared((target / name).read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
        if shared != expected:
            errors.append(f"{name}: shared block differs from pinned template")
        if name == "CLAUDE.md" and local.strip():
            errors.append(f"{name}: must contain only the shared pointer")
        if name == "AGENTS.md":
            local_headings = {title.casefold() for _, title in headings(local.decode())}
            for heading in OUTLINE:
                if heading.casefold() not in local_headings:
                    print(f"::warning file=AGENTS.md::missing repo outline heading: {heading}")
    gemini = target / "GEMINI.md"
    if gemini.exists() and gemini.read_text(encoding="utf-8").strip() != "@AGENTS.md":
        errors.append("GEMINI.md: must contain only the @AGENTS.md pointer")
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        path = target / name
        if path.exists() and sum(level == 1 for level, _ in headings(path.read_text(encoding="utf-8"))) > 1:
            errors.append(f"{name}: more than one H1")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--templates", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--variant", choices=VARIANTS, default="public")
    args = parser.parse_args()
    try:
        errors = check(args.templates, args.target, args.variant)
    except (OSError, ValueError) as exc:
        print(f"Documentation check failed: {exc}")
        return 1
    for error in errors:
        print(f"::error::{error}")
    if not errors:
        print("Shared documentation check passed")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
