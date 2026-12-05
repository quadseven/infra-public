#!/usr/bin/env python3
"""Workflow hygiene checks for this public reusable workflow library.

Ported canonical rules:
  Rule 1: pin third-party actions to full commit SHAs.
  Rule 5: bound curl calls with total and connection timeouts.
  Rule 6: enable `set -e` in standalone shell scripts.
  Rule 7: set `timeout-minutes` for runner jobs.
  Rule 8: restore the working tree before using a local action after a
          branch switch.
  Rule 9: pass attacker-controlled expressions through `env`, not `run` text.
  Rule 11: use one version label for each pinned action SHA, repo-wide.
  Rule 12: avoid `gh` calls in jobs on an `arc-*` runner label.

The local Rule 1b also rejects pinned actions labelled with an EOL Node
major. Rules 2, 3, 4, 10 and 13 are declared skips, each with its reason in
SKIPPED_RULES below. Every canonical rule number (1 through
CANONICAL_RULE_COUNT) is in exactly one of IMPLEMENTED_RULES and
SKIPPED_RULES, and workflow_hygiene_test.py fails if one is in neither.

File scope is ledgered the same way. Every tree the canonical linter scans
is in exactly one of SCANNED_TREES and UNSCANNED_TREES (with its reason),
lint_targets() builds the file list from the scanned ones, and
workflow_hygiene_test.py fails if the ledger and lint_targets() disagree.
Composite actions (.github/actions/**/action.yml) get lint_file, not only
Rule 11 (infra-public#156).

Fixtures under .github/scripts/fixtures/ record canonical verdicts for
rules 5, 8, 11, and 12, and for the action.yml scope (scope_parity/). Set CANONICAL_HYGIENE_LINTER to a local copy of
the canonical script to recheck those recorded verdicts.

Run: python3 .github/scripts/workflow_hygiene.py
Exit 0 means clean; exit 1 reports violations as CI annotations.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

GITHUB_DIR = Path(".github")
WF_DIR = GITHUB_DIR / "workflows"
FIXTURES_DIR = GITHUB_DIR / "scripts" / "fixtures"
ACTIONS_DIR = GITHUB_DIR / "actions"

# The canonical linter numbers its rules 1 through this. Raise it when a rule
# is added upstream; the accounting test then fails until the new number is
# put in IMPLEMENTED_RULES or SKIPPED_RULES.
CANONICAL_RULE_COUNT = 13

# Canonical rules this file enforces (lint_file / lint_pin_labels).
IMPLEMENTED_RULES: tuple[int, ...] = (1, 5, 6, 7, 8, 9, 11, 12)

# Rules in scope of the canonical set that this repo skips, with why. The run
# summary names them so a clean run cannot be read as having checked them.
SKIPPED_RULES: dict[int, str] = {
    # Rule 2 - dead-cluster references in live code: this repo names no
    # cluster to retire, and the leak scanner already refuses private
    # infrastructure identifiers on every PR, which is what a dead-cluster
    # name here would be.
    2: "no cluster names; the leak scan refuses private identifiers",
    # Rule 3 - env-scoped secrets: no list of them, no manifest to derive one.
    3: "no environment-scoped secret list",
    # Rule 4 - ARC runner routing: no ARC fleet, plain GitHub-hosted runners.
    4: "no ARC runner fleet",
    # Rule 10 - PR-preview reachability: no iac.pulumi.* stacks.
    10: "no Pulumi stacks",
    # Rule 13 - no image push from a runner on the shared private pool: this
    # repo's own jobs run on GitHub-hosted runners, and a reusable's runner is
    # an input its caller picks, so there is no pool here to keep pushes off.
    13: "no shared private runner pool",
}

# File scope, ledgered like the rule numbers above (infra-public#156). The
# canonical linter scans the trees listed here; each one is in exactly one of
# SCANNED_TREES (what this port does with it) and UNSCANNED_TREES (why not).
# lint_targets() is the code side; workflow_hygiene_test.py fails when a tree
# is in neither dict, in both, or when lint_targets() reaches a tree the
# ledger says it skips (or misses one it says it scans).
SCANNED_TREES: dict[str, str] = {
    ".github/workflows/*.yml": "lint_file (rules 1, 1b, 5, 7, 8, 9, 12) and Rule 11",
    ".github/actions/**/action.yml": "lint_file (rules 1, 1b, 5, 9) and Rule 11",
    ".github/scripts/**/*.sh": "lint_file (rules 1, 5, 6), via the .github/**/*.sh sweep",
    ".github/actions/**/*.sh": "lint_file (rules 1, 5, 6), via the .github/**/*.sh sweep",
}
UNSCANNED_TREES: dict[str, str] = {
    # The canonical repo also bounds curl (Rule 5) in shell scripts under two
    # deploy trees of its own. Those are that repo's layout, not a fleet
    # convention: this repo and the repos that pin this port have neither tree.
    "production/**/*.sh": "canonical-repo deploy tree; no consumer of this port has one",
    "pulumi/**/*.sh": "canonical-repo IaC tree; no consumer of this port has one",
}


def lint_targets(root: Path = Path(".")) -> list[Path]:
    """Every file lint_file runs over, relative to `root` (the repo root).

    Workflows, composite-action metadata, and every `.sh` under `.github/`
    except the parity fixtures, which hold deliberately bad cases.
    """
    wf_dir, actions_dir = root / WF_DIR, root / ACTIONS_DIR
    github_dir, fixtures_dir = root / GITHUB_DIR, root / FIXTURES_DIR
    targets: list[Path] = []
    if wf_dir.is_dir():
        targets.extend(sorted(wf_dir.glob("*.yml")))
    if actions_dir.is_dir():
        targets.extend(sorted(actions_dir.glob("**/action.yml")))
    if github_dir.is_dir():
        targets.extend(
            p for p in sorted(github_dir.rglob("*.sh")) if fixtures_dir not in p.parents
        )
    return targets


# Local composites (./.github/actions/...) and same-repo reusables have no
# pinning concern; only owner/repo@ref refs are checked. `['"]?` before the
# owner tolerates a quoted YAML scalar (`uses: "actions/checkout@v4"`) -
# the ref capture group's own charset already excludes the closing quote,
# so no corresponding change is needed on the right side.
USES_RE = re.compile(
    r"^\s*-?\s*uses:\s*['\"]?([A-Za-z0-9_-]+/[A-Za-z0-9._/-]+)@([A-Za-z0-9._-]+)"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Rule 1b - EOL Node major detection. A SHA-pinned action that carries a
# comment indicating a known-EOL major (e.g. `# v4` on actions/checkout or
# actions/setup-node) passes the SHA check but still runs on EOL Node.
# The comment is written at whatever precision the author felt like: `# v4`,
# `# v4.2` and `# v4.2.2` all name the same Node-20 major. Capture the MAJOR
# alone and let the rest of the version float, so precision cannot decide the
# verdict - an earlier form captured `v\d+(?:\.\d+)?` and compared THAT against
# the bare-major table, so `# v4.2.2` reduced to `v4.2`, missed `{"v4"}` and
# silently evaded the rule (#72; same failure mode as #64, which Rule 1b exists
# to catch).
PIN_COMMENT_RE = re.compile(r"#\s*(v\d+)(?:\.\d+)*")
# Actions known to have EOL majors: each listed major runs on Node-20 (EOL).
# The first Node-24 major differs per action (checkout/setup-node/cache v5,
# github-script v8, setup-uv v7), so the table lists the bad majors rather
# than a floor.
EOL_MAJOR: dict[str, set[str]] = {
    "actions/checkout": {"v4"},
    "actions/setup-node": {"v4"},
    # #141: each of these majors' action.yml says `using: node20`.
    "actions/cache": {"v4"},
    "actions/github-script": {"v7"},
    "astral-sh/setup-uv": {"v5", "v6"},
}

# Rule 5 - curl timeouts. A real `curl` invocation: the token is preceded by
# start-of-string or a shell separator (not part of a longer word like
# `mycurl`) AND immediately followed by an actual argument - a flag (-), a
# URL, a variable, a quote, or a line continuation. This excludes prose
# mentions that live in `name:`/`description:` fields and comments.
CURL_RE = re.compile(r"(?:^|[\s;&|(`$])curl\s+(?:-|\\$|\"|'|\$|https?://)")
CURL_MAXTIME_RE = re.compile(r"(?:--max-time(?:[=\s]|$)|(?:^|\s)-m(?:[=\s]|$))")
CURL_CONNTIMEOUT_RE = re.compile(r"--connect-timeout(?:[=\s]|$)")
CURL_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-curl-no-timeout\b")

# Rule 6 - set -e in standalone shell scripts. `bash -e`/`set -e`/
# `set -euo pipefail` all satisfy it; we only require the -e flag to be on.
SET_E_RE = re.compile(r"^\s*set\s+-[a-z]*e", re.M)
# A shebang carrying -e (`#!/bin/bash -e`, `#!/bin/sh -e`) satisfies the
# rule the same way an explicit `set -e` line does. `\b[a-z]*sh\b`, not
# `\bsh\b` - "bash"/"dash"/"zsh" have no word boundary before "sh" (the
# preceding "a" is itself a word char), only after it.
SHEBANG_E_RE = re.compile(r"^#!.*\b[a-z]*sh\b.*\s-[a-z]*e\b", re.M)
SET_E_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-no-set-e\b")

# Rule 7 - per-job timeout-minutes. Walk the `jobs:` map; a job key sits two
# spaces in (`  build:`) and its keys (`runs-on:`, `uses:`,
# `timeout-minutes:`) sit four spaces in. A job with `runs-on:` needs
# `timeout-minutes:`; a job whose key carries a top-level `uses:` (reusable
# caller) is exempt. Matrix `runs-on: ${{ ... }}` still needs a job timeout.
#
# The 2/4-space indentation is hardcoded, not derived from `jobs:` - a
# deliberate scope limit (CodeRabbit #61 flagged this as a real gap for a
# workflow indented differently). Every one of this repo's 14 workflow
# files already uses standard 2-space indentation, matching this script's
# own regex-based, non-YAML-parsing design; genuinely deriving indentation
# would mean a structural YAML parse for a repo-local convention gate. If
# infra-public ever adopts non-standard indentation, widen this then.
JOBS_HEADER_RE = re.compile(r"^jobs:\s*$")
JOB_KEY_RE = re.compile(r"^\s{2}([A-Za-z0-9_-]+):\s*$")
# re.M: these match with .search() against a multi-line `block` string built
# from several joined lines, not a single line - without MULTILINE, `^` only
# anchors to the start of the whole block, so a key that isn't literally the
# block's first line (e.g. timeout-minutes: sitting after runs-on:) can never
# match even when present.
JOB_RUNS_ON_RE = re.compile(r"^\s{4}runs-on:", re.M)
JOB_USES_RE = re.compile(r"^\s{4}uses:", re.M)
JOB_TIMEOUT_RE = re.compile(r"^\s{4}timeout-minutes:\s*\S", re.M)
TIMEOUT_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-no-timeout-minutes\b")


def code_part(line: str) -> str:
    """Strip a trailing `# comment` for matching purposes, respecting
    quoted strings so a `#` inside a quoted value isn't mistaken for a
    comment marker."""
    in_single = in_double = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:i]
    return line


# A `description:` block scalar (`|` or `>`) is prose: reusable and composite
# inputs often quote an example command (`... | curl -fsS ...`) that never runs.
DESC_BLOCK_RE = re.compile(r"^(\s*)description:\s*[|>]")
# A single-line `description:` or `name:` value is prose in either quoting
# style: `description: "Per-request curl --max-time in seconds."` documents the
# input that SUPPLIES the bound. Deliberately NOT "only lines inside run:
# scripts": callers pass real curl commands through other fields (a
# `smoke-cmd: curl ...` input to a reusable that executes it), and those must
# stay checked.
PROSE_FIELD_RE = re.compile(r"^\s*(?:-\s*)?(?:description|name):\s*(?![|>])\S")
QUOTED_COMMAND_FIELD_RE = re.compile(
    r"^(\s*(?:-\s*)?(?:run|[A-Za-z0-9_-]*-cmd):\s*)(.*)$"
)
SHELL_COMMAND_STRING_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:(?:timeout\s+\S+|xargs|nohup|exec|env(?:\s+-i)?|sudo|command)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*(?:[\w./-]+/)?"
    r"(?:bash|sh|dash|zsh)\b(?:\s+--[\w-]+|\s+-[A-Za-z]+)*"
    r"\s+-[A-Za-z]*c[A-Za-z]*\s+(['\"])"
)
SSH_COMMAND_START_RE = re.compile(r"(?:^|[;&|]\s*)ssh\s+")
EVAL_COMMAND_STRING_RE = re.compile(r"(?:^|[;&|]\s*)eval\s+(['\"])" )


def _unwrap_quoted_command_field(line: str) -> str:
    """Expose a quoted YAML command scalar before applying shell quoting rules."""
    match = QUOTED_COMMAND_FIELD_RE.match(line)
    if not match:
        return line
    value = match.group(2)
    if value.startswith('"'):
        if len(value) >= 2 and value.endswith('"'):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = value[1:-1]
        else:
            value = value[1:]
    elif value.startswith("'"):
        if len(value) >= 2 and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        else:
            value = value[1:]
    else:
        return line
    return match.group(1) + value


def _executable_quote_starts(text: str) -> set[int]:
    """Find quoted shell code passed to an interpreter or remote shell."""
    starts = {
        match.start(1)
        for pattern in (SHELL_COMMAND_STRING_RE, EVAL_COMMAND_STRING_RE)
        for match in pattern.finditer(text)
    }
    starts.update(_ssh_command_quote_starts(text))
    return starts


def _ssh_command_quote_starts(text: str) -> set[int]:
    """Find quoted remote commands after SSH options and the destination."""
    takes_value = {"-b", "-c", "-D", "-E", "-e", "-F", "-i", "-J", "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w"}
    starts: set[int] = set()
    for match in SSH_COMMAND_START_RE.finditer(text):
        pos = match.end()
        while pos < len(text):
            while pos < len(text) and text[pos].isspace():
                pos += 1
            word_start = pos
            quote: str | None = None
            while pos < len(text):
                ch = text[pos]
                if ch == "\\":
                    pos += 2
                    continue
                if quote:
                    if ch == quote:
                        quote = None
                elif ch in "'\"":
                    quote = ch
                elif ch.isspace():
                    break
                pos += 1
            word = text[word_start:pos]
            if not word:
                break
            if word.startswith("-"):
                option = word.split("=", 1)[0]
                if option in takes_value and option == word:
                    while pos < len(text) and text[pos].isspace():
                        pos += 1
                    while pos < len(text) and not text[pos].isspace():
                        pos += 1
                continue
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos < len(text) and text[pos] in "'\"":
                starts.add(pos)
            break
    return starts


def _description_block_lines(lines: list[str]) -> set[int]:
    """0-based indices of the lines inside a `description:` block scalar."""
    inside: set[int] = set()
    i = 0
    n = len(lines)
    while i < n:
        m = DESC_BLOCK_RE.match(lines[i])
        if not m:
            i += 1
            continue
        indent = len(m.group(1))
        i += 1
        while i < n and (
            not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent
        ):
            inside.add(i)
            i += 1
    return inside


def _comment_run_above(lines: list[str], start: int) -> list[str]:
    """The contiguous comment-only lines directly above line `start`. An
    opt-out whose reason wraps onto more comment lines still counts; a blank
    or code line ends the run."""
    run: list[str] = []
    k = start - 1
    while k >= 0 and lines[k].strip().startswith("#"):
        run.append(lines[k])
        k -= 1
    return run


def _command_substitution_end(text: str, start: int) -> int:
    """Return the index just after the closing `)` for a `$(` at `start`."""
    depth = 1
    quote: str | None = None
    backtick_return: str | None = None
    i = start + 2
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == '"':
                quote = None
            elif text.startswith("$(", i):
                depth += 1
                i += 1
            elif ch == "`":
                backtick_return = '"'
                quote = "`"
        elif quote == "`":
            if ch == "`":
                quote = backtick_return
                backtick_return = None
        elif ch in "'\"`":
            quote = ch
        elif text.startswith("$(", i):
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def _mask_double_quoted_content(text: str) -> str:
    """Hide literal text in double quotes but retain executable substitutions."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\":
            out.extend(" " for _ in text[i : i + 2])
            i += 2
        elif text.startswith("$(", i):
            end = _command_substitution_end(text, i)
            out.append("$(")
            out.append(_mask_shell_literals(text[i + 2 : end - 1]))
            out.append(")")
            i = end
        elif text[i] == "`":
            end = i + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                elif text[end] == "`":
                    break
                else:
                    end += 1
            out.append("`")
            out.append(_mask_shell_literals(text[i + 1 : end]))
            if end < len(text):
                out.append("`")
                end += 1
            i = end
        else:
            out.append(" ")
            i += 1
    return "".join(out)


def _mask_shell_literals(text: str) -> str:
    """Mask literal text while preserving executable substitutions and offsets."""
    out: list[str] = []
    executable_quotes = _executable_quote_starts(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append(text[i : i + 2])
            i += 2
        elif ch == "'":
            end = text.find("'", i + 1)
            if end < 0:
                end = len(text)
            content = text[i + 1 : end]
            executable = i in executable_quotes
            masked = _mask_shell_literals(content) if executable else " " * len(content)
            out.extend((";" if executable else "'", masked))
            if end < len(text):
                if executable:
                    out.append(";")
                else:
                    out.append("'")
                end += 1
            i = end
        elif ch == '"':
            end = i + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                elif text.startswith("$(", end):
                    end = _command_substitution_end(text, end)
                elif text[end] == '`':
                    end += 1
                    while end < len(text):
                        if text[end] == "\\":
                            end += 2
                        elif text[end] == '`':
                            end += 1
                            break
                        else:
                            end += 1
                elif text[end] == '"':
                    break
                else:
                    end += 1
            content = text[i + 1 : end]
            if i in executable_quotes:
                out.append(";")
                out.append(_mask_shell_literals(content))
                if end < len(text):
                    out.append(";")
            else:
                out.append('"')
                out.append(_mask_double_quoted_content(content))
                if end < len(text):
                    out.append('"')
            if end < len(text):
                end += 1
            i = end
        elif text.startswith("$(", i):
            end = _command_substitution_end(text, i)
            out.append("$(")
            out.append(_mask_shell_literals(text[i + 2 : end - 1]))
            out.append(")")
            i = end
        elif ch == '`':
            end = i + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                elif text[end] == '`':
                    break
                else:
                    end += 1
            out.append("`")
            out.append(_mask_shell_literals(text[i + 1 : end]))
            if end < len(text):
                out.append("`")
                end += 1
            i = end
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def lint_curl_timeouts(path: Path, text: str) -> list[str]:
    """Rule 5. For each real `curl` invocation, in any field of a workflow or
    anywhere in a `.sh`, join backslash-continued lines into one logical
    command and require both a total-time bound and a connect bound, read
    from code only (a bound in a trailing comment does not count). Skips a
    curl that appears only in a comment, inside a `description:` block
    scalar, or in a single-line `description:`/`name:` value, and one opted
    out by the allow-marker on any line of the command or anywhere in the
    comment lines directly above it."""
    errors: list[str] = []
    lines = text.splitlines()
    desc_lines = _description_block_lines(lines)
    n = len(lines)
    i = 0
    while i < n:
        code = _mask_shell_literals(_unwrap_quoted_command_field(code_part(lines[i])))
        if (
            i in desc_lines
            or PROSE_FIELD_RE.match(lines[i])
            or not CURL_RE.search(code)
        ):
            i += 1
            continue
        start = i
        joined = code
        span = [lines[i]]
        while code_part(lines[i]).rstrip().endswith("\\") and i + 1 < n:
            i += 1
            joined += " " + _mask_shell_literals(
                _unwrap_quoted_command_field(code_part(lines[i]))
            )
            span.append(lines[i])
        opted_out = any(
            CURL_ALLOW_RE.search(ln) for ln in span + _comment_run_above(lines, start)
        )
        if not opted_out and not (
            CURL_MAXTIME_RE.search(joined) and CURL_CONNTIMEOUT_RE.search(joined)
        ):
            errors.append(
                f"{path}:{start + 1}: curl missing --max-time/-m and/or --connect-timeout "
                f"(a stalled request hangs the step up to the job timeout) - add both, "
                f"or mark `# hygiene: allow-curl-no-timeout <reason>`"
            )
        i += 1
    return errors


def lint_shell_script(path: Path, text: str) -> list[str]:
    """Rule 6. A standalone `.sh` must enable -e somewhere (inline `run:`
    blocks are NOT checked here - GitHub runs them under the default
    `bash -e {0}`, so -e is already applied there)."""
    if SET_E_ALLOW_RE.search(text):
        return []
    if SET_E_RE.search(text) or SHEBANG_E_RE.search(text):
        return []
    return [
        f"{path}: standalone shell script has no `set -e` (a failed command can "
        f"go unnoticed) - add it, or mark `# hygiene: allow-no-set-e <reason>`"
    ]


def lint_job_timeouts(path: Path, text: str) -> list[str]:
    """Rule 7. Walk the jobs: map for missing timeout-minutes on any job
    that carries runs-on: (a real runner job, not a reusable-caller job)."""
    errors: list[str] = []
    lines = text.splitlines()
    in_jobs = False
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if JOBS_HEADER_RE.match(line):
            in_jobs = True
            i += 1
            continue
        if in_jobs:
            m = JOB_KEY_RE.match(line)
            if m:
                job_name = m.group(1)
                block_start = i + 1
                j = block_start
                while j < n and (lines[j].startswith("    ") or not lines[j].strip()):
                    j += 1
                block = "\n".join(lines[block_start:j])
                has_runs_on = bool(JOB_RUNS_ON_RE.search(block))
                has_uses = bool(JOB_USES_RE.search(block))
                has_timeout = bool(JOB_TIMEOUT_RE.search(block))
                has_allow = bool(TIMEOUT_ALLOW_RE.search(block))
                if has_runs_on and not has_uses and not has_timeout and not has_allow:
                    errors.append(
                        f"{path}:{i + 1}: job `{job_name}` has runs-on: but no "
                        f"timeout-minutes: (GitHub's 360-min default burns runner time "
                        f"silently on a hang) - add one, or mark "
                        f"`# hygiene: allow-no-timeout-minutes <reason>`"
                    )
                i = j
                continue
        i += 1
    return errors


# Rule 9 - GHA template injection inside `run:` blocks. Ported verbatim from
# the canonical linter. GitHub expands
# `${{ }}` into the script TEXT before the shell parses it, so a value
# containing a quote can close it and run commands.
#
# SCOPED ON PURPOSE to the two attacker-influenceable families. Flagging every
# `${{ }}` would also hit `secrets.*`, `inputs.*`, `matrix.*` and `github.sha`,
# which are common and mostly benign - a rule that noisy gets suppressed rather
# than obeyed, and then catches nothing.
#   - steps.*.outputs.*  : upstream release tags, API bodies, scraped RSS
#   - github.event.*     : PR titles, branch names, issue bodies
# The fix is always the same: pass it via `env:` and use "$VAR" in the script.
TEMPLATE_INJECTION_RE = re.compile(
    r"\$\{\{\s*(steps\.[\w-]+\.outputs\.[\w-]+|github\.event\.[\w.]+)\s*\}\}"
)
# A `run:` block scalar opener: `run: |`, `run: |-`, `- run: >`, etc. A one-line
# `run: echo hi` is still script text, so it is matched too.
RUN_BLOCK_RE = re.compile(r"^\s*(?:-\s*)?run:\s*(\|-?|>-?)?\s*$")
RUN_INLINE_RE = re.compile(r"^\s*(?:-\s*)?run:\s+(?!\|)(?!>)\S")
TEMPLATE_INJECTION_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-interpolation\b")


def _run_script_lines(lines: list[str]):
    """Yield (lineno, line) for every line that is SHELL SCRIPT TEXT.

    Block extent is tracked by indentation: a `run: |` opens the block and the
    first non-blank line at or left of the `run:` key's own indent closes it.
    That boundary keeps a FOLLOWING step's `env:` - which legitimately carries
    these expressions, and is the fix - from being read as script.
    """
    in_run = False
    run_indent = 0
    for n, line in enumerate(lines, 1):
        if RUN_BLOCK_RE.match(line):
            in_run = True
            run_indent = len(line) - len(line.lstrip())
            continue
        if RUN_INLINE_RE.match(line):
            in_run = False
            yield n, line  # single-line `run: echo ...` is script too
            continue
        if not in_run:
            continue
        if line.strip() and (len(line) - len(line.lstrip())) <= run_indent:
            in_run = False
            continue
        yield n, line


def lint_template_injection(path: Path, text: str) -> list[str]:
    """Rule 9 - no attacker-influenceable `${{ }}` inside a `run:` script."""
    return [
        _injection_error(path, n, m.group(1))
        for n, line in _run_script_lines(text.splitlines())
        if not TEMPLATE_INJECTION_ALLOW_RE.search(line)
        for m in TEMPLATE_INJECTION_RE.finditer(line)
    ]


def _injection_error(path: Path, n: int, expr: str) -> str:
    return (
        f"{path}:{n}: `${{{{ {expr} }}}}` interpolated inside a `run:` script - "
        f"GitHub pastes it into the script TEXT, so a crafted value can close "
        f"the quote and execute. Pass it via `env:` and reference "
        f'"$VAR" instead'
    )


# Rule 8 - working-tree branch switch before a local action (#1850). A
# path-scoped `git checkout <ref> -- <path>` only copies files out and is
# FINE; a bare `git checkout <branch>` / `git switch <branch>` replaces the
# whole tree. Returning via an explicit sha, `-`, or `@{-1}` restores it.
BRANCH_SWITCH_RE = re.compile(
    r"\bgit\s+(?:checkout|switch)\s+(?:-b\s+|-B\s+|-c\s+)?"
    r"(?P<ref>[A-Za-z0-9._/${}\"\'-]+)"
)
LOCAL_USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*(\./[^\s]+)")
BRANCH_SWITCH_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-branch-switch\b")


def _switch_line_after(code: str, n: int, switch_line: int | None) -> int | None:
    """The line of the branch switch still in force after `code` (line `n`):
    a real switch sets it, a return to the original ref clears it, a
    path-scoped checkout leaves it alone."""
    m = BRANCH_SWITCH_RE.search(code)
    if not m:
        return switch_line
    if "--" in code[m.end() :]:
        return switch_line
    ref = m.group("ref")
    # `-`, `@{-1}`, or an interpolated sha/var is a RETURN, not a switch
    if ref in ("-", "@{-1}") or "$" in ref:
        return None
    return n


def lint_branch_switch_local_action(path: Path, text: str) -> list[str]:
    """Rule 8. Find each working-tree branch switch, then look for a later
    local `uses: ./...` with no return-to-ref in between. Reports the `uses:`
    line, since that is where CI actually dies."""
    if BRANCH_SWITCH_ALLOW_RE.search(text):
        return []
    errors: list[str] = []
    switch_line: int | None = None
    for n, line in enumerate(text.splitlines(), 1):
        code = code_part(line)
        if BRANCH_SWITCH_RE.search(code):
            switch_line = _switch_line_after(code, n, switch_line)
            continue
        u = LOCAL_USES_RE.match(code)
        if u and switch_line is not None:
            errors.append(
                f"{path}:{n}: Rule 8: local action `{u.group(1)}` is used after the "
                f"working tree was switched to another branch at line "
                f"{switch_line} - that branch does not carry `.github/`, so "
                f"the action is gone and this step fails with \"Can't find "
                f"'action.yml'\". Capture ORIG_SHA=$(git rev-parse HEAD) "
                f'before the switch and `git checkout "$ORIG_SHA"` after '
                f"committing (#1850)"
            )
    return errors


# Rule 12 - no `gh` CLI in a job on the arc pool (#3896). A real call is `gh`
# followed by a subcommand, at the start of a command: `ghcr.io`, `ghost` and
# `gh` inside a comment are not calls.
GH_CALL_RE = re.compile(
    r"(?:^|[\s;&|(`\"'])gh\s+(?:api|issue|pr|run|release|repo|workflow|label|search|"
    r"secret|variable|auth|gist|cache|project|attestation|extension)\b"
)
GH_ALLOW_RE = re.compile(r"#\s*hygiene:\s*allow-gh\b")
# An arc label, not a label that merely contains `arc-` (worker-arc-example).
ARC_IN_RUNS_ON_RE = re.compile(r"(?<![\w-])arc-[a-z0-9-]+")


def _shell_code(line: str) -> str:
    """The line up to its shell comment.

    As in the shell itself, a comment starts at an UNQUOTED `#` that begins a
    word. `${REF#refs/heads/}`, `$#`, a URL fragment and a `#` inside quotes
    (`echo "a # b" && gh ...`) are all code, and cutting at any of them would
    hide a `gh` call later on the same line. A regex cannot track quotes, so
    this walks the line. Also applied to the `runs-on:` line, where YAML's
    comment rule is the same.
    """
    quote = None
    prev = " "
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and quote != "'":
            i += 2  # an escaped character is never a quote or a comment
            prev = "x"
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and prev.isspace():
            return line[:i]
        prev = ch
        i += 1
    return line


def _job_blocks(lines: list[str]):
    """Yield (job_name, key_index, block) for each job in the `jobs:` map,
    where block is the key line plus everything indented deeper than it (>2
    spaces) up to the next job key or a dedent to top level."""
    n = len(lines)
    i = 0
    in_jobs = False
    while i < n:
        line = lines[i]
        if JOBS_HEADER_RE.match(line):
            in_jobs = True
        elif in_jobs and line.strip() and not line[0].isspace():
            # A non-indented, non-blank line ends the jobs: map (a comment
            # at column 0 is not a key and does not).
            in_jobs = line.lstrip().startswith("#")
        m = JOB_KEY_RE.match(line) if in_jobs else None
        if not m:
            i += 1
            continue
        j = i + 1
        while j < n and not (lines[j].strip() and _indent(lines[j]) <= 2):
            j += 1
        yield m.group(1), i, lines[i:j]
        i = j


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def lint_gh_on_arc(path: Path, text: str) -> list[str]:
    """Rule 12. For each job whose `runs-on:` names an `arc-*` label, flag
    every `run:` script line that calls `gh`."""
    errors: list[str] = []
    for job_name, key_line, block in _job_blocks(text.splitlines()):
        runs_on = next((b for b in block if JOB_RUNS_ON_RE.match(b)), None)
        label = ARC_IN_RUNS_ON_RE.search(_shell_code(runs_on)) if runs_on else None
        if label is None or any(GH_ALLOW_RE.search(b) for b in block):
            continue
        for n, line in _run_script_lines(block):
            if GH_CALL_RE.search(_shell_code(line)):
                errors.append(
                    f"{path}:{key_line + n}: Rule 12: `gh` in job `{job_name}` on "
                    f"`{label.group(0)}` - the arc pool has no gh CLI, so this "
                    f"dies with exit 127 at run time and nothing before then "
                    f"can see it. Use curl + jq, or an inline "
                    f"`# hygiene: allow-gh <reason>` if the job installs gh"
                )
    return errors


# Rule 11 - one version label per pinned action (#2828). The trailing
# `# vN` is what a reader trusts; one SHA under two labels means one is
# wrong. PIN_LABEL_RE reads the raw line, because code_part() strips the
# very comment it needs.
PIN_LABEL_RE = re.compile(
    r"""^\s*-?\s*uses:\s*['"]?([A-Za-z0-9_-]+/[A-Za-z0-9._/-]+@[0-9a-f]{40})['"]?\s*#\s*(v[0-9][0-9A-Za-z.+-]*)"""
)
# Deliberately looser, and only on a `uses:` key: a 40-hex ref followed by a
# `# v...` comment. A line this matches that PIN_LABEL_RE does not is a pin the
# check cannot see, so it is reported by line rather than silently skipped.
PIN_LABEL_LOOSE_RE = re.compile(r"^\s*-?\s*\{?\s*uses:.*@[0-9a-f]{40}\S*\s*#\s*v[0-9]")


def _collect_pin_labels(
    path: Path, text: str, sites: dict[str, dict[str, list[str]]], unreadable: list[str]
) -> None:
    for n, line in enumerate(text.splitlines(), 1):
        m = PIN_LABEL_RE.match(line)
        if m:
            sites.setdefault(m.group(1), {}).setdefault(m.group(2), []).append(
                f"{path}:{n}"
            )
        elif PIN_LABEL_LOOSE_RE.match(line):
            unreadable.append(f"{path}:{n}")


def lint_pin_labels(files: list[Path]) -> tuple[list[str], str]:
    """Rule 11 across every workflow and composite action, as (errors,
    summary). Compared repo-wide, since a conflict is files disagreeing.

    Both matchers start at a `uses:` key, so a commented-out step or a
    prose comment is never read as a pin. A labelled pin the strict matcher
    cannot read is an error naming its line, even when other pins were read,
    so a quoted or flow-style pin cannot hide a conflict."""
    sites: dict[str, dict[str, list[str]]] = {}
    unreadable: list[str] = []
    for path in files:
        _collect_pin_labels(path, path.read_text(), sites, unreadable)
    errors = [
        f"Rule 11: {pin}: one SHA under {len(labels)} version labels ("
        + "; ".join(
            f"`# {lab}` at {', '.join(where)}" for lab, where in sorted(labels.items())
        )
        + ") - at least one is wrong; label every site with the release this SHA is (#2828)"
        for pin, labels in sorted(sites.items())
        if len(labels) > 1
    ]
    if unreadable:
        errors.append(
            f"Rule 11: pin-label check: {len(unreadable)} labelled pin(s) the matcher cannot read, so a "
            f"conflict there would be missed: {', '.join(unreadable)} - write them as "
            f"`uses: owner/action@<sha>  # vN` (#2828)"
        )
    conflicting = sum(len(labels) > 1 for labels in sites.values())
    return errors, (
        f"workflow_hygiene: {len(sites)} distinct labelled action@sha pins, "
        f"{conflicting} with conflicting labels"
    )


def skipped_rules_label() -> str:
    """`rules 3, 4 and 10 skipped`, in the canonical linter's wording."""
    nums = [str(n) for n in sorted(SKIPPED_RULES)]
    named = nums[0] if len(nums) == 1 else f"{', '.join(nums[:-1])} and {nums[-1]}"
    return f"rule{'s' if len(nums) > 1 else ''} {named} skipped"


def lint_file(path: Path) -> list[str]:
    errors: list[str] = []
    text = path.read_text()
    lines = text.splitlines()

    for n, line in enumerate(lines, 1):
        code = code_part(line)
        m = USES_RE.match(code)
        if m:
            ref = m.group(2)
            if not SHA_RE.match(ref):
                errors.append(
                    f"{path}:{n}: unpinned action `{m.group(1)}@{ref}` - pin to a "
                    f"full 40-char commit SHA on a Node-24-capable major (see #18)"
                )
            else:
                # SHA-pinned - check for EOL Node major in the comment.
                action = m.group(1)
                if action in EOL_MAJOR:
                    comment_match = PIN_COMMENT_RE.search(line)
                    if comment_match and comment_match.group(1) in EOL_MAJOR[action]:
                        # Report the comment as WRITTEN, not the reduced major -
                        # `# v4.2.2` is what the author has to go find and edit.
                        written = comment_match.group(0).split("#", 1)[1].strip()
                        errors.append(
                            f"{path}:{n}: action `{action}@{ref}` is SHA-pinned but "
                            f"commented as `{written}` (major "
                            f"`{comment_match.group(1)}` = Node-20/EOL) - "
                            f"re-pin to a Node-24 major at a full SHA"
                        )

    if path.suffix == ".sh":
        errors.extend(lint_shell_script(path, text))
        errors.extend(lint_curl_timeouts(path, text))

    if path.suffix == ".yml":
        errors.extend(lint_curl_timeouts(path, text))
        errors.extend(lint_template_injection(path, text))
        if path.parent == WF_DIR:
            errors.extend(lint_job_timeouts(path, text))
            errors.extend(lint_branch_switch_local_action(path, text))
            errors.extend(lint_gh_on_arc(path, text))

    return errors


def main() -> int:
    targets = lint_targets()

    all_errors: list[str] = []
    for path in targets:
        all_errors.extend(lint_file(path))
    # Rule 11 reads the same workflows and action.yml files lint_file does.
    pin_errors, pin_summary = lint_pin_labels([p for p in targets if p.suffix == ".yml"])
    all_errors.extend(pin_errors)
    print(pin_summary)

    where = f"{len(targets)} files checked; {skipped_rules_label()}"
    if not all_errors:
        print(f"workflow_hygiene: clean ({where})")
        return 0

    for err in all_errors:
        print(f"::error::{err}")
    print(f"workflow_hygiene: {len(all_errors)} violation(s) in {where}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
