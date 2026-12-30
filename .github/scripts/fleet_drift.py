#!/usr/bin/env python3
"""Weekly fleet drift report across a list of repos (infra-public#167).

Shared CI settings drift between repos one bump at a time, and nothing says
so until a repo fails on the old value. This reads the workflow and
composite-action files of every listed repo, finds each shared setting,
takes the majority value across the repos that carry it, and writes one
issue per repo that differs, with file:line and the exact change.

Settings read, each keyed so the same thing in two repos compares:

- `action:<owner/repo[/path]>` - the version of every pinned `uses:`
  (the `# vX.Y.Z` label beside a SHA pin, else the ref itself).
- `runner:<ubuntu|macos|windows>` - a GitHub-hosted `runs-on:` image label.
- `<name>-version` - any `with:` input such as `python-version`.
- `with:<action>:version` - a `version:` input to an action (setup-uv...).
- `tool:<name>` - a tool pinned in a command (`ruff@0.15.10`,
  `ruff==0.15.10`, an actionlint release download).
- `pin:<owner/repo>` - the `ref:` of an `actions/checkout` step that checks
  out another repository (infra-public#204: the canonical hygiene linter is
  pinned this way). `fetch` also reads how far each SHA pin is behind that
  repository's default branch into `_pins.json`; a pin behind it is a
  defect whatever the majority says, with the head SHA as the change. When
  the workflow names files under the checkout's `path:`, only a change to
  one of those files puts the pin behind (infra-public#230).

Rules, in the order they decide an entry:

1. The majority is the value the most repos carry, and only exists when at
   least two repos carry it and no other value ties it.
2. A value older than the majority is a defect: the issue names the
   file:line and the replacement text.
3. A value newer than the majority is never asked to downgrade. The report
   lists it as ahead; the repo's issue does not mention it.
4. Anything else that differs is a judgment call, not a defect: no
   majority (a two-repo difference is always this), or two values that do
   not order (`ubuntu-latest` vs `ubuntu-24.04`, two bare SHAs). A judgment
   call never suggests a value older than the one the repo has.
5. A setting line that carries `# fleet-drift: keep <reason>` records a
   judgment call a person already decided: that occurrence leaves the
   judgment calls. It is still reported when it falls behind the majority,
   so the marker cannot hide a stale pin, and its value still counts toward
   the majority. A repo whose only differences are kept judgment calls gets
   no issue, so its open issue counts as back in line on the next run.

Read-only across the listed repos. Issues go to one tracker (`--issue-repo`),
titled `Fleet drift: <repo>`, so a run updates its own issue instead of
filing a new one. An update keeps every box the issue holds, with its tick and
its proof, and adds a box only for a new difference. Once the repo is back in
line the run closes the issue, but only when every box is ticked with an
indented `Evidence:` line under it. Otherwise the issue stays open and one
comment, edited by later runs, names the boxes that wait. This program holds
that rule itself, because a close made with a workflow's own token starts no
other workflow, so the close completeness guard never sees it.

Python stdlib only.

Run:
  python3 .github/scripts/fleet_drift.py fetch --repos a/b,c/d --out DIR
  python3 .github/scripts/fleet_drift.py report --root DIR --plan plan.json \
      --summary summary.md
  python3 .github/scripts/fleet_drift.py file --plan plan.json \
      --issue-repo owner/name [--dry-run]
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import contextlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterator

API = "https://api.github.com"
HTTP_TIMEOUT = 30
# Four concurrent requests on one token stays clear of GitHub's secondary
# (concurrency) rate limit; a limit that still trips is retried in call().
FETCH_WORKERS = 4
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_MAX_WAIT = 60
TITLE_PREFIX = "Fleet drift: "
LABEL = "fleet-drift"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")

USES_RE = re.compile(
    r"""^(\s*)(?:-\s+)?uses:\s*['"]?([^@\s'"]+)@([^\s'"#]+)['"]?\s*(?:#\s*(\S+))?"""
)
RUNS_ON_RE = re.compile(
    r"""^\s*runs-on:\s*['"]?(ubuntu|macos|windows)-(latest|\d+(?:\.\d+)*)['"]?\s*(?:#.*)?$"""
)
WITH_VERSION_RE = re.compile(
    r"""^(\s*)([a-z][a-z0-9]*-version):\s*['"]?([^'"\s#\[{$]+)['"]?\s*(?:#.*)?$"""
)
INPUT_VERSION_RE = re.compile(
    r"""^(\s*)version:\s*['"]?([^'"\s#\[{$]+)['"]?\s*(?:#.*)?$"""
)
TOOL_RE = re.compile(
    r"\b(ruff|uv|actionlint|mypy|pyright|black|pre-commit|shellcheck|yamllint|zizmor)"
    r"(?:@|==)v?(\d+(?:\.\d+)+)\b"
)
TOOL_DOWNLOAD_RE = re.compile(
    r"\b(?:[\w.-]+)/(actionlint|shellcheck)/releases/download/v?(\d+(?:\.\d+)+)\b"
)
KEEP_RE = re.compile(r"#\s*fleet-drift:\s*keep\b\s*(.*)$")
STEP_KEY_RE = re.compile(
    r"""^\s*(repository|ref|path):\s*['"]?([^'"\s#]+)['"]?\s*(?:#.*)?$"""
)
BOX_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+\[([ xX])\]\s*(.*)$")
PROOF_RE = re.compile(r"^\s+Evidence:\s*\S")
OWN_BOX_RE = re.compile(r"^`(.+):\d+` `([^`]+)`: ")
LATEST = "  Latest run: "
DEFECTS_HEADING = "## Behind the majority"
JUDGMENTS_HEADING = "## Judgment calls"
COMMENT_MARKER = "<!-- fleet-drift:state -->"
PINS_FILE = "_pins.json"
# The compare API lists at most this many changed files and does not say so.
COMPARE_FILES_CAP = 300


@dataclass(frozen=True)
class Occurrence:
    repo: str
    key: str
    value: str
    path: str
    line: int
    text: str
    ref: str = ""  # the `@ref` of an action pin, so a change can name the SHA
    keep: str = ""  # the reason from a `# fleet-drift: keep` marker on the line
    used: tuple[str, ...] = ()  # a `pin:`: the pinned repo's files it names


@dataclass(frozen=True)
class Entry:
    """One difference worth writing down for one occurrence."""

    kind: str  # "defect" or "judgment"
    occ: Occurrence
    target: str  # the value to move to ("" when there is none to suggest)
    change: str  # the replacement text, or why there is no single answer


# ---------------------------------------------------------------- versions


def version_key(value: str) -> tuple[int, ...] | None:
    """The numeric tuple of a version-like value, or None if it does not order."""
    m = VERSION_RE.match(value)
    if not m:
        return None
    return tuple(int(p) for p in m.group(1).split("."))


def compare(a: str, b: str) -> int | None:
    """-1, 0 or 1 when a and b order; None when they do not.

    Two different strings that compare equal once padded (`v5` and
    `v5.0.0`) do not order: one is a floating tag, the other a release.
    """
    if a == b:
        return 0
    ka, kb = version_key(a), version_key(b)
    if ka is None or kb is None:
        return None
    width = max(len(ka), len(kb))
    pa = ka + (0,) * (width - len(ka))
    pb = kb + (0,) * (width - len(kb))
    if pa == pb:
        return None
    return -1 if pa < pb else 1


def runner_compare(a: str, b: str) -> int | None:
    """Order two runner labels of one family (`ubuntu-22.04` < `ubuntu-24.04`)."""
    va, vb = a.split("-", 1)[1], b.split("-", 1)[1]
    if a == b:
        return 0
    if "latest" in (va, vb):
        return None
    return compare(va, vb)


def cmp_for(key: str) -> Callable[[str, str], int | None]:
    return runner_compare if key.startswith("runner:") else compare


# ---------------------------------------------------------------- extraction


def _action_occurrence(
    repo: str, path: str, n: int, m: re.Match, stripped: str
) -> Occurrence | None:
    """The setting a `uses:` line pins, or None for a local or docker action."""
    action, ref, label = m.group(2), m.group(3), m.group(4) or ""
    if action.startswith(("./", "docker:")):
        return None
    value = label if label and version_key(label) else ref
    return Occurrence(repo, f"action:{action}", value, path, n, stripped, ref)


def _tool_settings(
    repo: str, path: str, n: int, line: str, stripped: str
) -> list[Occurrence]:
    """Tools pinned in a command: `ruff@X`, `ruff==X`, a release download."""
    found = [
        m for pattern in (TOOL_RE, TOOL_DOWNLOAD_RE) for m in pattern.finditer(line)
    ]
    return [
        Occurrence(repo, f"tool:{m.group(1)}", m.group(2), path, n, stripped)
        for m in found
    ]


def _plain_settings(
    repo: str, path: str, n: int, line: str, stripped: str, action: str
) -> list[Occurrence]:
    """Every setting on a non-`uses:` line; `action` is the step's action, if any."""
    m = RUNS_ON_RE.match(line)
    if m:
        label = f"{m.group(1)}-{m.group(2)}"
        return [Occurrence(repo, f"runner:{m.group(1)}", label, path, n, stripped)]
    m = WITH_VERSION_RE.match(line)
    if m:
        return [Occurrence(repo, m.group(2), m.group(3), path, n, stripped)]
    m = INPUT_VERSION_RE.match(line)
    if m:
        return (
            [Occurrence(repo, f"with:{action}:version", m.group(2), path, n, stripped)]
            if action
            else []
        )
    return _tool_settings(repo, path, n, line, stripped)


def _files_used(text: str, checkout_path: str) -> tuple[str, ...]:
    """The files a workflow names under the folder of a checkout, by their path
    in the pinned repository; empty when it names none."""
    folder = checkout_path.removeprefix("./").strip("/")
    if not folder or "$" in folder:
        return ()
    named = re.findall(
        rf"(?<![\w.-]){re.escape(folder)}/([\w./-]*[\w-]\.\w+)(?![\w/])", text
    )
    return tuple(sorted(set(named)))


def _checkout_pin(repo: str, path: str, step: dict, text: str) -> list[Occurrence]:
    """The `ref:` of a checkout step that names another repository, if any."""
    if "repository" not in step or "ref" not in step:
        return []
    target = step["repository"][0]
    value, n, stripped, reason = step["ref"]
    if "$" in target or "$" in value or "{" in value:
        return []
    used = _files_used(text, step["path"][0]) if "path" in step else ()
    return [
        Occurrence(repo, f"pin:{target}", value, path, n, stripped, value, reason, used)
    ]


def extract(repo: str, path: str, text: str) -> list[Occurrence]:
    """Every shared setting in one workflow or action file."""
    out: list[Occurrence] = []
    current_action = ""
    action_indent = -1
    step: dict[str, tuple] = {}  # the current checkout's keys
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_action and len(line) - len(stripped) <= action_indent:
            current_action = ""
            out.extend(_checkout_pin(repo, path, step, text))
            step = {}
        keep = KEEP_RE.search(line)
        reason = (keep.group(1).strip() or "kept") if keep else ""
        m = USES_RE.match(line)
        if not m:
            k = (
                STEP_KEY_RE.match(line)
                if current_action == "actions/checkout"
                else None
            )
            if k:
                step[k.group(1)] = (k.group(2), n, stripped, reason)
                continue
            found = _plain_settings(repo, path, n, line, stripped, current_action)
            out.extend(replace(o, keep=reason) for o in found)
            continue
        out.extend(_checkout_pin(repo, path, step, text))
        step = {}
        occ = _action_occurrence(repo, path, n, m, stripped)
        if occ is None:
            current_action = ""
            continue
        out.append(replace(occ, keep=reason))
        current_action = occ.key.split(":", 1)[1]
        # A step's keys sit right of its dash (`- uses:`), or level with a
        # bare `uses:`; a line at or left of this column ends the step.
        action_indent = len(m.group(1)) - (0 if stripped.startswith("-") else 1)
    out.extend(_checkout_pin(repo, path, step, text))
    return out


def repo_files(repo_dir: Path) -> list[Path]:
    """The files one repo's settings are read from, in a stable order."""
    gh = repo_dir / ".github"
    files = sorted((gh / "workflows").glob("*.yml")) + sorted(
        (gh / "workflows").glob("*.yaml")
    )
    files += sorted((gh / "actions").glob("**/action.yml")) + sorted(
        (gh / "actions").glob("**/action.yaml")
    )
    return [f for f in files if f.is_file()]


def dir_to_repo(name: str) -> str:
    """Fetched repos are stored as `<owner>__<name>`."""
    return name.replace("__", "/", 1)


def repo_to_dir(repo: str) -> str:
    return repo.replace("/", "__", 1)


def scan(root: Path) -> tuple[list[str], list[Occurrence]]:
    repos: list[str] = []
    occs: list[Occurrence] = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        repo = dir_to_repo(d.name)
        repos.append(repo)
        for f in repo_files(d):
            occs.extend(
                extract(
                    repo,
                    f.relative_to(d).as_posix(),
                    f.read_text(encoding="utf-8", errors="replace"),
                )
            )
    return repos, occs


# ---------------------------------------------------------------- analysis


def newest(values: list[str], key: str) -> str | None:
    """The one value every other value orders below, or None."""
    cmp = cmp_for(key)
    for v in values:
        if all(cmp(v, o) in (0, 1) for o in values):
            return v
    return None


def repo_value(values: list[str], key: str) -> str:
    """The value a repo carries for a key: its most common, ties to the newest."""
    counts = Counter(values)
    top = max(counts.values())
    tied = sorted(v for v, c in counts.items() if c == top)
    return newest(tied, key) or tied[0]


@dataclass
class Setting:
    key: str
    per_repo: dict[str, str]
    majority: str | None
    occurrences: list[Occurrence]
    # The most common `@ref` behind each action value, so a change can name a SHA.
    refs: dict[str, str] = field(default_factory=dict)


def settings(occs: list[Occurrence]) -> list[Setting]:
    by_key: dict[str, list[Occurrence]] = {}
    for o in occs:
        by_key.setdefault(o.key, []).append(o)
    out: list[Setting] = []
    for key in sorted(by_key):
        group = by_key[key]
        values_by_repo: dict[str, list[str]] = {}
        for o in group:
            values_by_repo.setdefault(o.repo, []).append(o.value)
        # One repo carries it: nothing to compare against, except a `pin:`,
        # which is also compared against its pinned repo's head.
        if len(values_by_repo) < 2 and not key.startswith("pin:"):
            continue
        per_repo = {r: repo_value(v, key) for r, v in sorted(values_by_repo.items())}
        counts = Counter(per_repo.values()).most_common()
        majority = None
        if counts[0][1] >= 2 and (len(counts) == 1 or counts[1][1] < counts[0][1]):
            majority = counts[0][0]
        refs: dict[str, str] = {}
        if key.startswith("action:"):
            for v in {o.value for o in group}:
                c = Counter(o.ref for o in group if o.value == v)
                refs[v] = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        out.append(Setting(key, per_repo, majority, group, refs))
    return out


def change_text(s: Setting, o: Occurrence, target: str) -> str:
    """`old line` -> `new line`, the exact edit that moves o to target."""
    if s.key.startswith("action:"):
        ref = s.refs.get(target, target)
        new = o.text.replace(f"@{o.ref}", f"@{ref}", 1)
        if o.value != o.ref and re.search(r"#\s*" + re.escape(o.value), new):
            new = re.sub(
                r"(#\s*)" + re.escape(o.value),
                lambda m: m.group(1) + target,
                new,
                count=1,
            )
        elif SHA_RE.match(ref):
            new = re.sub(r"\s*#.*$", "", new) + f"  # {target}"
        return f"`{o.text}` -> `{new}`"
    return f"`{o.text}` -> `{o.text.replace(o.value, target)}`"


AHEAD = "ahead"


def _against_majority(s: Setting, o: Occurrence) -> Entry | str | None:
    """Entry, AHEAD, or None (on the majority) for one occurrence."""
    if o.value == s.majority:
        return None
    c = cmp_for(s.key)(o.value, s.majority)
    if c == -1:
        return Entry("defect", o, s.majority, change_text(s, o, s.majority))
    if c == 1:
        return AHEAD
    return Entry(
        "judgment",
        o,
        "",
        f"`{o.value}` does not order against the majority `{s.majority}`",
    )


def _without_majority(
    s: Setting, o: Occurrence, best: str | None, values: list[str]
) -> Entry | None:
    """A judgment call, and never toward an older value."""
    if best is None:
        others = ", ".join(f"`{v}`" for v in values if v != o.value)
        return Entry("judgment", o, "", f"{no_majority(s)}; other repos carry {others}")
    if o.value == best or cmp_for(s.key)(o.value, best) in (0, 1):
        return None
    return Entry(
        "judgment",
        o,
        best,
        f"{no_majority(s)}; the newest in the fleet is {change_text(s, o, best)}",
    )


def _against_head(o: Occurrence, pins: dict) -> Entry | str | None:
    """For a `pin:` occurrence: a defect when `_pins.json` says it is behind
    the pinned repo's head, None when it is at head or when no file the
    workflow names has changed since, AHEAD (meaning "not decided here") when
    there is no reading for it."""
    target = o.key.split(":", 1)[1]
    info = pins.get(target) or {}
    behind = (info.get("behind_by") or {}).get(o.value)
    if not isinstance(behind, int):
        return AHEAD
    changed = (info.get("changed") or {}).get(o.value)
    if behind == 0 or (
        o.used and isinstance(changed, list) and not set(o.used) & set(changed)
    ):
        return None
    head = info["head"]
    return Entry(
        "defect",
        o,
        head,
        f"{behind} commit(s) behind {target} `{head}`: "
        f"`{o.text}` -> `{o.text.replace(o.value, head, 1)}`",
    )


def analyse(
    sets: list[Setting], pins: dict | None = None
) -> tuple[dict[str, list[Entry]], list[tuple[Setting, Occurrence]]]:
    """Per-repo entries, plus every occurrence that is ahead of the majority.

    `pins` is `_pins.json` from `fetch`: a `pin:` setting it has a reading
    for is judged against the pinned repo's head, not the majority.
    """
    entries: dict[str, list[Entry]] = {}
    ahead: list[tuple[Setting, Occurrence]] = []
    for s in sets:
        values = sorted(set(s.per_repo.values()))
        best = newest(values, s.key)
        for o in s.occurrences:
            if s.key.startswith("pin:") and pins:
                got = _against_head(o, pins)
                if got != AHEAD:
                    if isinstance(got, Entry):
                        entries.setdefault(o.repo, []).append(got)
                    continue
            if s.majority is not None:
                got = _against_majority(s, o)
            else:
                got = _without_majority(s, o, best, values)
            if got == AHEAD:
                ahead.append((s, o))
            elif isinstance(got, Entry) and not (got.kind == "judgment" and o.keep):
                entries.setdefault(o.repo, []).append(got)
    for items in entries.values():
        items.sort(key=lambda e: (e.occ.path, e.occ.line, e.occ.key))
    return entries, ahead


def no_majority(s: Setting) -> str:
    n = len(s.per_repo)
    return (
        "no majority (only two repos carry it)"
        if n == 2
        else f"no majority across the {n} repos that carry it"
    )


# ---------------------------------------------------------------- rendering


def fmt_repo_values(s: Setting) -> str:
    """Each repo's value with the file:line it was read from."""
    parts = []
    for r, v in s.per_repo.items():
        o = next(o for o in s.occurrences if o.repo == r and o.value == v)
        parts.append(f"{r}: `{v}` ({o.path}:{o.line})")
    return "; ".join(parts)


def render_summary(
    repos: list[str],
    sets: list[Setting],
    entries: dict[str, list[Entry]],
    ahead: list[tuple[Setting, Occurrence]],
) -> str:
    lines = ["# Fleet drift report", "", f"Repos read: {', '.join(repos)}.", ""]
    lines += ["| Setting | Majority | Per repo |", "| --- | --- | --- |"]
    for s in sets:
        maj = f"`{s.majority}`" if s.majority else "none"
        lines.append(f"| `{s.key}` | {maj} | {fmt_repo_values(s)} |")
    lines.append("")
    lines.append("## Differences")
    lines.append("")
    if not entries and not ahead:
        lines.append("Every shared setting matches across the fleet.")
    for repo in sorted(entries):
        for e in entries[repo]:
            lines.append(f"- {repo} `{e.occ.path}:{e.occ.line}` {e.kind}: {e.change}")
    for s, o in ahead:
        lines.append(
            f"- {o.repo} `{o.path}:{o.line}` ahead of the majority `{s.majority}` "
            f"with `{o.value}`; not asked to downgrade"
        )
    lines.append("")
    return "\n".join(lines)


def render_issue(repo: str, items: list[Entry]) -> str:
    defects = [e for e in items if e.kind == "defect"]
    judgments = [e for e in items if e.kind == "judgment"]
    out = [
        f"The weekly fleet drift report found {len(defects)} setting(s) in {repo} "
        f"behind the fleet majority and {len(judgments)} judgment call(s).",
        "",
        "A newer pin than the majority is never listed here: the fleet catches up "
        "to it, not the other way round.",
        "",
    ]
    if defects:
        out += [DEFECTS_HEADING, ""]
        out += [
            f"- [ ] `{e.occ.path}:{e.occ.line}` `{e.occ.key}`: {e.change}"
            for e in defects
        ]
        out.append("")
    if judgments:
        out += [
            JUDGMENTS_HEADING,
            "",
            "No clear majority or no order between the values, so these are "
            "for a person to decide, not defects. To keep a value, end its line "
            "with `# fleet-drift: keep <reason>`.",
            "",
        ]
        out += [
            f"- `{e.occ.path}:{e.occ.line}` `{e.occ.key}`: {e.change}"
            for e in judgments
        ]
        out.append("")
    out.append(
        "Every run rewrites this issue and keeps its boxes. A run that finds no "
        "difference closes it when every box is ticked with an indented evidence "
        "line under it, and otherwise says in one comment which boxes wait."
    )
    return "\n".join(out) + "\n"


@dataclass
class Box:
    """One checkbox of an issue: its line, and the indented lines under it."""

    lines: list[str]
    ticked: bool
    text: str

    @property
    def proven(self) -> bool:
        return self.ticked and any(PROOF_RE.match(x) for x in self.lines[1:])

    @property
    def setting(self) -> tuple[str, str] | None:
        """(file, setting) of a box this program wrote. The line number is left
        out: it moves with every edit of the file."""
        m = OWN_BOX_RE.match(self.text)
        return (m.group(1), m.group(2)) if m else None


def split_boxes(body: str) -> tuple[list[Box], list[str]]:
    """The boxes of an issue body, and every line that belongs to none."""
    boxes: list[Box] = []
    rest: list[str] = []
    indent = -1  # of the box the current line may belong to; -1: none
    for line in body.splitlines():
        m = BOX_RE.match(line)
        if m:
            indent = len(m.group(1))
            boxes.append(Box([line], m.group(2) != " ", m.group(3)))
        elif line.strip() and 0 <= indent < len(line) - len(line.lstrip()):
            boxes[-1].lines.append(line)
        else:
            indent = -1
            rest.append(line)
    return boxes, rest


def keep_boxes(old_body: str, new_body: str) -> str:
    """`new_body` with every box of `old_body` kept, ticks and proofs included.

    An open box whose setting still differs keeps its words and gets the new
    reading in a `Latest run:` line under it. Only a difference that no open
    box covers adds a box.
    """
    old, _ = split_boxes(old_body)
    if not old:
        return new_body
    new, rest = split_boxes(new_body)
    waiting = [b for b in old if not b.ticked and b.setting is not None]
    # One file can hold a setting twice: the box with the same words goes first.
    waiting.sort(key=lambda b: all(b.text != n.text for n in new))
    for box in waiting:
        same = [n for n in new if n.setting == box.setting]
        now = next((n for n in same if n.text == box.text), same[0] if same else None)
        box.lines = [x for x in box.lines if not x.startswith(LATEST)]
        if now is None:
            box.lines.append(
                f"{LATEST}this setting no longer differs, so this box waits for "
                "its proof and its tick."
            )
            continue
        new.remove(now)
        if now.text != box.text:
            box.lines.append(LATEST + now.text)
    kept = [line for box in old + new for line in box.lines]
    if DEFECTS_HEADING in rest:
        at = rest.index(DEFECTS_HEADING) + 2
        return "\n".join(rest[:at] + kept + rest[at:]) + "\n"
    # No setting is behind now: the old boxes go before what follows the intro.
    at = rest.index(JUDGMENTS_HEADING) if JUDGMENTS_HEADING in rest else len(rest) - 1
    return "\n".join(rest[:at] + [DEFECTS_HEADING, "", *kept, ""] + rest[at:]) + "\n"


def build_plan(root: Path) -> tuple[dict, str]:
    repos, occs = scan(root)
    sets = settings(occs)
    entries, ahead = analyse(sets, read_pins(root))
    issues = [
        {"repo": r, "title": TITLE_PREFIX + r, "body": render_issue(r, entries[r])}
        for r in sorted(entries)
    ]
    clean = [r for r in repos if r not in entries]
    plan = {"repos": repos, "issues": issues, "clean": clean}
    return plan, render_summary(repos, sets, entries, ahead)


# ---------------------------------------------------------------- GitHub I/O


def _headers(e: urllib.error.HTTPError) -> dict[str, str]:
    """Response headers of an HTTP error, keys lower-cased."""
    return {k.lower(): v for k, v in (e.headers or {}).items()}


def is_rate_limited(e: BaseException) -> bool:
    """A 429, or a 403 that GitHub marks as a primary or secondary rate limit.

    A 403 with no rate-limit header and no rate-limit message is a
    permission refusal, which is not retried.
    """
    if not isinstance(e, urllib.error.HTTPError):
        return False
    if e.code == 429:
        return True
    if e.code != 403:
        return False
    headers = _headers(e)
    if "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
        return True
    return "rate limit" in str(e.reason).lower()


def rate_limit_wait(e: urllib.error.HTTPError, attempt: int, now: float) -> float:
    """Seconds to wait before retrying a rate-limited call, at most RATE_LIMIT_MAX_WAIT.

    `Retry-After` wins, then `x-ratelimit-reset` (epoch seconds), then an
    exponential fallback.
    """
    headers = _headers(e)
    wait = float(2 ** (attempt + 1))
    with contextlib.suppress(ValueError):
        if "retry-after" in headers:
            wait = float(headers["retry-after"])
        elif "x-ratelimit-reset" in headers:
            wait = float(headers["x-ratelimit-reset"]) - now + 1
    return min(max(wait, 1.0), RATE_LIMIT_MAX_WAIT)


class GitHub:
    """A minimal REST client. `opener` and `sleep` are swappable so tests never
    touch the network or wait on the clock."""

    def __init__(
        self,
        token: str,
        opener: Callable | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.token = token
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep

    def call(self, method: str, path: str, body: dict | None = None):
        """One API request; a rate-limit response is retried RATE_LIMIT_RETRIES times."""
        attempt = 0
        while True:
            try:
                return self._call_once(method, path, body)
            except urllib.error.HTTPError as e:
                if attempt >= RATE_LIMIT_RETRIES or not is_rate_limited(e):
                    raise
                wait = rate_limit_wait(e, attempt, time.time())
                print(
                    f"fleet-drift: rate limited on {method} {path}, retry in {wait:.0f}s",
                    file=sys.stderr,
                )
                self.sleep(wait)
                attempt += 1

    def _call_once(self, method: str, path: str, body: dict | None):
        if not path.startswith("/"):
            raise ValueError(f"not an API path: {path!r}")
        # API + an absolute path: the scheme is always https, never file: or
        # a caller-chosen one, which is what S310 guards against.
        url = API + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with self.opener(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None


WANTED_RE = re.compile(r"^\.github/(workflows/[^/]+\.ya?ml|actions/.+/action\.ya?ml)$")


@contextlib.contextmanager
def _pool() -> Iterator[concurrent.futures.ThreadPoolExecutor]:
    """A FETCH_WORKERS thread pool that cancels its queued work on the first failure."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS)
    try:
        yield pool
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)


def _fetch_blob(gh: GitHub, repo: str, sha: str) -> bytes:
    blob = gh.call("GET", f"/repos/{repo}/git/blobs/{sha}")
    return base64.b64decode(blob["content"])


def fetch(gh: GitHub, repos: list[str], out: Path) -> None:
    """Copy each repo's workflow and action files from its default branch. Read-only."""
    q = urllib.parse.quote
    jobs: list[tuple[str, Path, str]] = []
    for repo in repos:
        meta = gh.call("GET", f"/repos/{repo}")
        branch = meta["default_branch"]
        tree = gh.call(
            "GET", f"/repos/{repo}/git/trees/{q(branch, safe='')}?recursive=1"
        )
        dest = out / repo_to_dir(repo)
        dest.mkdir(parents=True, exist_ok=True)
        items = [
            item
            for item in tree.get("tree", [])
            if item.get("type") == "blob" and WANTED_RE.match(item.get("path", ""))
        ]
        for item in sorted(items, key=lambda i: i["path"]):
            jobs.append((repo, dest / item["path"], item["sha"]))
    if jobs:
        with _pool() as pool:
            futures = [
                (target, pool.submit(_fetch_blob, gh, repo, sha))
                for repo, target, sha in jobs
            ]
            for target, fut in futures:
                content = fut.result()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
    fetch_pins(gh, out)


def read_pins(root: Path) -> dict:
    """`_pins.json` under a fetched root, or {} when fetch wrote none."""
    path = root / PINS_FILE
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _target_head(gh: GitHub, target: str) -> str:
    q = urllib.parse.quote
    branch = gh.call("GET", f"/repos/{target}")["default_branch"]
    return gh.call("GET", f"/repos/{target}/commits/{q(branch, safe='')}")["sha"]


def _compare_pin(
    gh: GitHub, target: str, sha: str, head: str
) -> tuple[int, list[str] | None] | None:
    """How many commits `sha` is behind and the files they changed, or None for
    a SHA that is no ancestor of head. The files are None when the reply lacks
    the list or may have cut it: then every commit counts."""
    cmp = gh.call("GET", f"/repos/{target}/compare/{sha}...{head}")
    if cmp.get("status") not in ("ahead", "identical"):
        return None
    count = int(cmp.get("ahead_by", 0))
    files = cmp.get("files")
    if files is None or len(files) >= COMPARE_FILES_CAP:
        return count, None
    names = {f["filename"] for f in files}
    names |= {f["previous_filename"] for f in files if "previous_filename" in f}
    return count, sorted(names)


def _skip_unreadable(target: str, e: Exception) -> None:
    """Name an unreadable pinned repo on stderr, or re-raise a rate limit.

    A rate-limited read says nothing about the repo, and skipping it would
    drop its pins from `_pins.json` so drift reads clean; the run fails
    instead.
    """
    if is_rate_limited(e):
        raise e
    print(f"fleet-drift: cannot read pins of {target}: {e}", file=sys.stderr)


def fetch_pins(gh: GitHub, out: Path) -> None:
    """How far each SHA `pin:` in the fetched files is behind its repo's head.

    One reading per pinned repository: its default-branch head, and for each
    pinned SHA the number of commits head has that the SHA lacks and the files
    those commits changed. Only a SHA
    that is an ancestor of head (compare status `ahead` or `identical`) gets
    a number; any other stays unread and is left to the majority rules. A
    repository the token cannot read is named on stderr and skipped, so one
    private pin never fails the report; a rate limit that outlasts the
    retries in `GitHub.call` fails it.
    """
    _, occs = scan(out)
    wanted: dict[str, set[str]] = {}
    for o in occs:
        if o.key.startswith("pin:") and SHA_RE.match(o.value):
            wanted.setdefault(o.key.split(":", 1)[1], set()).add(o.value)
    if not wanted:
        return
    pins: dict[str, dict] = {}
    targets = sorted(wanted)
    with _pool() as pool:
        head_futs = {
            target: pool.submit(_target_head, gh, target) for target in targets
        }
        heads: dict[str, str] = {}
        for target in targets:
            try:
                heads[target] = head_futs[target].result()
            except (urllib.error.URLError, KeyError, TypeError, ValueError) as e:
                _skip_unreadable(target, e)
        cmp_futs = {
            target: [
                (sha, pool.submit(_compare_pin, gh, target, sha, heads[target]))
                for sha in sorted(wanted[target])
            ]
            for target in sorted(heads)
        }
        for target in sorted(heads):
            behind: dict[str, int] = {}
            changed: dict[str, list[str]] = {}
            try:
                for sha, fut in cmp_futs[target]:
                    reading = fut.result()
                    if reading is None:
                        continue
                    behind[sha], files = reading
                    if files is not None:
                        changed[sha] = files
            except (urllib.error.URLError, KeyError, TypeError, ValueError) as e:
                _skip_unreadable(target, e)
                continue
            pins[target] = {"head": heads[target], "behind_by": behind}
            if changed:
                pins[target]["changed"] = changed
    if pins:
        (out / PINS_FILE).write_text(
            json.dumps(pins, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def _open_drift_issues(gh: GitHub, issue_repo: str) -> dict[str, tuple[int, str]]:
    """Title -> (number, body) of every open `Fleet drift:` issue (not PR) in the tracker."""
    existing: dict[str, tuple[int, str]] = {}
    page = 1
    while True:
        batch = (
            gh.call(
                "GET",
                f"/repos/{issue_repo}/issues?state=open&labels={LABEL}&per_page=100&page={page}",
            )
            or []
        )
        for it in batch:
            if "pull_request" not in it and it["title"].startswith(TITLE_PREFIX):
                existing[it["title"]] = (it["number"], it.get("body") or "")
        if len(batch) < 100:
            return existing
        page += 1


def _ensure_label(gh: GitHub, issue_repo: str) -> None:
    try:
        gh.call(
            "POST",
            f"/repos/{issue_repo}/labels",
            {
                "name": LABEL,
                "color": "c5def5",
                "description": "Weekly fleet drift report",
            },
        )
    except urllib.error.HTTPError as e:
        e.close()
        if e.code != 422:  # 422: the label already exists
            raise


def _own_comment(gh: GitHub, issue: str) -> dict | None:
    """The one comment of this program on an issue, or None."""
    page = 1
    while True:
        batch = gh.call("GET", f"{issue}/comments?per_page=100&page={page}") or []
        for c in batch:
            if (c.get("body") or "").startswith(COMMENT_MARKER):
                return c
        if len(batch) < 100:
            return None
        page += 1


def _clean_writes(
    gh: GitHub, base: str, num: int, title: str, body: str
) -> tuple[str, list[tuple]]:
    """The writes for the open issue of a repo that is back in line."""
    waiting = [b for b in split_boxes(body)[0] if not b.proven]
    found = "The fleet drift report finds no difference for this repo any more."
    closes = False
    if waiting:
        what = (
            f"leave #{num} open, {len(waiting)} box(es) without a proven tick: {title}"
        )
        said = (
            f"{found} This issue stays open, because these boxes are not yet ticked "
            "with an indented evidence line under them. Prove and tick each one; the "
            "next run then closes the issue.\n\n"
            + "\n".join(f"- {b.text}" for b in waiting)
        )
    elif not body.strip():
        what = f"leave #{num} open, its text is empty: {title}"
        said = f"{found} This issue stays open, because its text is empty."
    else:
        closes = True
        what = f"close #{num} {title}"
        said = f"{found} No box waits for its proof. Closing."
    said = f"{COMMENT_MARKER}\n{said}"
    calls: list[tuple] = []
    own = _own_comment(gh, f"{base}/{num}")
    if own is None:
        calls.append(("POST", f"{base}/{num}/comments", {"body": said}))
    elif own["body"] != said:
        calls.append(("PATCH", f"{base}/comments/{own['id']}", {"body": said}))
    if closes:
        close = {"state": "closed", "state_reason": "completed"}
        calls.append(("PATCH", f"{base}/{num}", close))
    return what, calls


def _planned_writes(
    gh: GitHub, plan: dict, issue_repo: str, existing: dict[str, tuple[int, str]]
) -> list[tuple[str, list[tuple]]]:
    """(description, [(method, path, body), ...]) for every issue change, in order."""
    base = f"/repos/{issue_repo}/issues"
    out: list[tuple[str, list[tuple]]] = []
    for issue in plan["issues"]:
        if issue["title"] in existing:
            num, old = existing[issue["title"]]
            body = {"body": keep_boxes(old, issue["body"])}
            out.append(
                (f"update #{num} {issue['title']}", [("PATCH", f"{base}/{num}", body)])
            )
        else:
            body = {"title": issue["title"], "body": issue["body"], "labels": [LABEL]}
            out.append((f"create {issue['title']}", [("POST", base, body)]))
    for repo in plan["clean"]:
        title = TITLE_PREFIX + repo
        if title in existing:
            num, old = existing[title]
            out.append(_clean_writes(gh, base, num, title, old))
    return out


def file_issues(
    gh: GitHub, plan: dict, issue_repo: str, dry_run: bool, log=print
) -> list[str]:
    """Create or rewrite one `Fleet drift: <repo>` issue per listed repo, and
    close it when the repo is back in line and every box is proven."""
    existing = _open_drift_issues(gh, issue_repo)
    writes = _planned_writes(gh, plan, issue_repo, existing)
    if plan["issues"] and not dry_run:
        _ensure_label(gh, issue_repo)
    for what, calls in writes:
        log(("dry run: would " if dry_run else "") + what)
        if not dry_run:
            for method, path, body in calls:
                gh.call(method, path, body)
    return [what for what, _ in writes]


def parse_repos(text: str) -> list[str]:
    repos = [r.strip() for r in re.split(r"[\s,]+", text) if r.strip()]
    for r in repos:
        if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", r):
            raise SystemExit(f"not an owner/name repo: {r!r}")
    return repos


def main(argv: list[str] | None = None, opener: Callable | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument(
        "--repos", required=True, help="owner/name list, comma or whitespace separated"
    )
    f.add_argument("--out", required=True, type=Path)
    r = sub.add_parser("report")
    r.add_argument("--root", required=True, type=Path)
    r.add_argument("--plan", required=True, type=Path)
    r.add_argument("--summary", type=Path)
    i = sub.add_parser("file")
    i.add_argument("--plan", required=True, type=Path)
    i.add_argument("--issue-repo", required=True)
    i.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "")
    if args.cmd == "fetch":
        fetch(GitHub(token, opener), parse_repos(args.repos), args.out)
        return 0
    if args.cmd == "report":
        plan, summary = build_plan(args.root)
        args.plan.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        if args.summary:
            args.summary.write_text(summary, encoding="utf-8")
        print(summary)
        return 0
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    file_issues(GitHub(token, opener), plan, args.issue_repo, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
