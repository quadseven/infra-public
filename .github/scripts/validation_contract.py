#!/usr/bin/env python3
"""Validate .loom/validation.conf against the workflows it claims to come from
(infra-public#120).

The contract is what a lane reads to learn which commands this repository
runs before a pull request opens. A drifted contract is worse than no
contract: it sends the lane through commands nobody runs, while the check it
was supposed to prepare for is never the one that was run. So every command
is verified twice - it must be a run step of a pull-request workflow in this
tree, and with --run it must exit 0 here, now.

Adding a command to the contract makes CI execute it (see
.github/workflows/check.loom-validation.yml), exactly as adding it to a
workflow would. Both are review-visible changes; neither is a free note.

`--run` executes a command directly - split into arguments and handed to
execve, never to a shell. The contract is a file in the repository, and
handing its text to a shell would turn it into a script: repository text run
as a script, in a job that holds a token. So a command carrying shell syntax
(`&&`, a redirect, a substitution) is refused outright, and the way to record
a step that runs several commands is one contract line per command.

Python stdlib only - the workflow parsing is regex over the YAML text, not a
YAML load, for the same reason workflow_hygiene.py does it that way: these
guard scripts run in CI jobs that install nothing.

Run: python3 .github/scripts/validation_contract.py [--run]

Exit 0 = contract valid (and, with --run, every command passed);
exit 1 = violations, printed as ::error:: for CI annotation.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from workflow_yaml import (
    has_pull_request_trigger,
    is_block_scalar,
    read_block_scalar,
    unquote_scalar,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONTRACT = Path(".loom/validation.conf")

# The order a contract MUST list its kinds in: what a lane runs before it
# opens a pull request, cheapest and broadest first. A kind with no command
# in this repository is simply absent from the file.
KINDS = ("lint", "format", "type", "test")

# Fields per line: kind | command | workflow file | step name.
FIELD_COUNT = 4

# A command that hangs must not hang CI with it.
DEFAULT_COMMAND_TIMEOUT = 900

LIST_ITEM_RE = re.compile(r"^(\s*)-\s+(.*)$")
KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*):\s*(.*)$")
# Shell syntax a contract command may not carry. A contract command is one
# command, run directly; anything here is a shell script, and running one
# means handing the text of a repository file to a shell (ruff S602).
SHELL_OPERATOR_RE = re.compile(r"&&|\|\||[|;&<>`]|\$\(")
OUTPUT_TAIL_LINES = 5
OUTPUT_TAIL_CHARS = 500


class ContractEntry(NamedTuple):
    """One command in the contract, with the workflow step it comes from."""

    lineno: int
    kind: str
    command: str
    workflow: str
    step: str


class WorkflowStep(NamedTuple):
    """A named `run:` step, and the working directory it runs in."""

    name: str
    run: str
    working_directory: str


def shell_operator(command: str) -> str | None:
    """The first piece of shell syntax in `command`, or None if it has none.

    A contract command is executed directly, never by a shell, so `&&`, a
    pipe or a substitution in one is either a command that cannot be run or a
    command that would not run what the step runs. Either way the lane is
    better served by giving each of the step's commands its own line.
    """
    found = SHELL_OPERATOR_RE.search(command)
    return found.group(0) if found else None


def _parse_contract_line(
    lineno: int, line: str
) -> tuple[ContractEntry | None, str | None]:
    fields = [field.strip() for field in line.split("|")]
    if len(fields) != FIELD_COUNT:
        return None, (
            f"{lineno}: expected {FIELD_COUNT} fields "
            f"(`kind | command | workflow | step`), got {len(fields)}: {line}"
        )
    if any(not field for field in fields):
        return None, f"{lineno}: empty field: {line}"
    kind = fields[0]
    if kind not in KINDS:
        return None, (
            f"{lineno}: unknown kind {kind!r} "
            f"(expected one of {', '.join(KINDS)}): {line}"
        )
    operator = shell_operator(fields[1])
    if operator is not None:
        return None, (
            f"{lineno}: {operator!r} is shell syntax, and a contract command is one "
            f"command run directly - give each command of that step its own line: {line}"
        )
    return ContractEntry(lineno, kind, fields[1], fields[2], fields[3]), None


def parse_contract(text: str) -> tuple[list[ContractEntry], list[str]]:
    """Parse contract text into entries and the errors found while parsing.

    Blank lines and whole-line `#` comments are ignored; everything else is
    `kind | command | workflow file | step name`.
    """
    entries: list[ContractEntry] = []
    errors: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entry, error = _parse_contract_line(lineno, line)
        if error is not None:
            errors.append(error)
        elif entry is not None:
            entries.append(entry)
    if not entries and not errors:
        errors.append(
            "no commands: a contract with no commands tells a lane to run nothing"
        )
    return entries, errors


def check_order(entries: list[ContractEntry]) -> list[str]:
    """Enforce KINDS order: a kind may repeat, but never after a later kind."""
    errors: list[str] = []
    highest = -1
    for entry in entries:
        index = KINDS.index(entry.kind)
        if index < highest:
            errors.append(
                f"{entry.workflow}:{entry.lineno}: `{entry.kind}` is listed after "
                f"`{KINDS[highest]}`; the contract lists {', '.join(KINDS)} in that order"
            )
            continue
        highest = index
    return errors


def _apply_step_key(
    key: str,
    value: str,
    lines: list[str],
    index: int,
    step_indent: int | None,
    state: dict[str, str],
    steps: list[WorkflowStep],
) -> int:
    if key == "name":
        state["name"] = _scalar(value)
        state["working_directory"] = ""
        return index
    if key == "working-directory":
        state["working_directory"] = _scalar(value)
        return index
    if key == "run":
        if is_block_scalar(value):
            script, index = _block_scalar(lines, index - 1, step_indent)
        else:
            script = value.strip()
        steps.append(WorkflowStep(state["name"], script, state["working_directory"]))
        return index
    # Any other step key (`uses:`, `with:`, `env:`, `if:` ...) belongs to a
    # step of its own; only `name:`, `run:` and `working-directory:` describe
    # the step the contract can name.
    state["name"] = ""
    state["working_directory"] = ""
    return index


def parse_steps(text: str) -> list[WorkflowStep]:
    """Every named `run:` step in a workflow, in file order.

    Step keys sit two columns right of their `- ` (a `with:` or `env:` key
    sits four), which is what keeps a nested `name:` input from being read as
    a step name. Unnamed steps are dropped: a contract names its step, so a
    step with no name cannot be referenced.
    """
    steps: list[WorkflowStep] = []
    lines = text.splitlines()
    step_indent: int | None = None
    state = {"name": "", "working_directory": ""}
    index = 0
    while index < len(lines):
        rest = _step_item_text(lines[index], step_indent)
        if rest is None:
            index += 1
            continue
        item = LIST_ITEM_RE.match(lines[index])
        if item:
            step_indent = len(item.group(1))
        pair = KEY_RE.match(rest)
        key, value = (pair.group(1), pair.group(2)) if pair else ("", "")
        index = _apply_step_key(key, value, lines, index + 1, step_indent, state, steps)
    return [step for step in steps if step.name]


def _step_item_text(line: str, step_indent: int | None) -> str | None:
    """The `key: value` text of a step's own key, or None for anything else.

    A `- ` list item starts a step at its own indent. A bare key belongs to
    the step in progress only at exactly two columns in from that indent -
    deeper lines are a nested mapping (`with:`, `env:`).
    """
    item = LIST_ITEM_RE.match(line)
    if item:
        return item.group(2)
    if step_indent is None or not line.strip():
        return None
    indent = len(line) - len(line.lstrip())
    if indent != step_indent + 2:
        return None
    return line.strip()


def _block_scalar(
    lines: list[str], index: int, step_indent: int | None
) -> tuple[str, int]:
    """Collect the lines of a block scalar opened at `index`, and the index
    of its first line after the block."""
    return read_block_scalar(
        lines, index, (step_indent or 0) + 1, join_with="\n", strip_lines=False
    )


def _scalar(value: str) -> str:
    """A YAML scalar as written: quotes stripped, block markers emptied."""
    if is_block_scalar(value):
        return ""
    return unquote_scalar(value)


def is_pull_request_workflow(text: str) -> bool:
    """True when the workflow's `on:` block carries a `pull_request:` trigger.

    `pull_request_target` is a different trigger and does not count: the
    contract may only claim checks a pull request actually runs.
    """
    return has_pull_request_trigger(text.splitlines())


def command_matches(command: str, run_script: str) -> bool:
    """Whether a step's script runs `command`.

    Whitespace is collapsed on both sides so a command written on one line
    matches a step that spells it across a continuation, and vice versa.
    """
    return " ".join(command.split()) in " ".join(run_script.split())


def check_repository(entries: list[ContractEntry], root: Path = REPO_ROOT) -> list[str]:
    """Every error in the contract: ordering, then each entry against the
    workflow file and step it names."""
    errors = check_order(entries)
    for entry in entries:
        errors.extend(_entry_errors(entry, root))
    return errors


def _entry_errors(entry: ContractEntry, root: Path) -> list[str]:
    where = f"{entry.workflow}:{entry.lineno}"
    path = root / entry.workflow
    if not path.is_file():
        return [f"{where}: no such workflow: {entry.workflow}"]
    text = path.read_text()
    if not is_pull_request_workflow(text):
        return [f"{where}: {entry.workflow} is not triggered by pull_request"]
    steps = [step for step in parse_steps(text) if step.name == entry.step]
    if not steps:
        return [f"{where}: no step named {entry.step!r} in {entry.workflow}"]
    relocated = [step for step in steps if step.working_directory]
    if len(relocated) == len(steps):
        return [
            f"{where}: step {entry.step!r} runs in working-directory "
            f"{relocated[0].working_directory!r}, which this format does not carry - "
            f"extend the format rather than record a command that would run "
            f"from the wrong directory"
        ]
    for step in steps:
        if command_matches(entry.command, step.run):
            return []
    return [
        f"{where}: {entry.workflow} step {entry.step!r} does not run {entry.command!r}"
    ]


def run_commands(
    entries: list[ContractEntry],
    root: Path = REPO_ROOT,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    jobs: int | None = None,
) -> list[str]:
    """Run each command from `root`, preserving contract error order. The list
    of errors is what a lane needs: which command went red, and what it printed."""
    workers = (os.cpu_count() or 1) if jobs is None else jobs
    if workers < 1:
        raise ValueError(f"jobs must be >= 1, got {workers}")
    if not entries:
        return []
    workers = min(workers, len(entries))
    errors: list[str] = []
    if workers == 1:
        for entry in entries:
            errors.extend(_run_one(entry, root, timeout))
        return errors
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        for entry_errors in executor.map(
            lambda entry: _run_one(entry, root, timeout), entries
        ):
            errors.extend(entry_errors)
    return errors


def _run_one(entry: ContractEntry, root: Path, timeout: float) -> list[str]:
    where = f"{entry.workflow}:{entry.lineno}"
    # The parser refuses a shell script, but run_commands is callable on its
    # own, so the refusal is repeated here rather than assumed.
    operator = shell_operator(entry.command)
    if operator is not None:
        return [
            f"{where}: refusing to run {entry.command!r}: {operator!r} is shell syntax, "
            f"and a contract command is one command run directly - give each command "
            f"of that step its own line"
        ]
    try:
        argv = shlex.split(entry.command)
    except ValueError as error:
        return [f"{where}: cannot split {entry.command!r} into a command: {error}"]
    try:
        # S603 (execution of input from outside the program) is the cost of not
        # using shell=True, and this is where the contract is meant to spend it:
        # no shell parses the text, so `&&` cannot smuggle a second command in,
        # and the operator guard above has already refused any line carrying it.
        done = subprocess.run(  # noqa: S603
            argv,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return [f"{where}: `{entry.command}` did not finish within {timeout}s"]
    except OSError as error:
        return [f"{where}: no such command: {entry.command}: {error}"]
    if done.returncode == 0:
        return []
    return [
        f"{where}: `{entry.command}` failed with exit "
        f"{done.returncode}: {_output_tail(done)}"
    ]


def _output_tail(done: subprocess.CompletedProcess[str]) -> str:
    """The last lines of the command's output, on one line - the part that
    says why it went red."""
    combined = "\n".join(part for part in (done.stdout, done.stderr) if part)
    lines = [line for line in combined.splitlines() if line.strip()]
    return " | ".join(lines[-OUTPUT_TAIL_LINES:])[:OUTPUT_TAIL_CHARS]


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate .loom/validation.conf.")
    parser.add_argument(
        "--contract", type=Path, default=DEFAULT_CONTRACT, help="contract file to check"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root the paths resolve from",
    )
    parser.add_argument(
        "--run",
        dest="run",
        action="store_true",
        help="also run every command in the contract",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_COMMAND_TIMEOUT,
        help="per-command timeout, seconds",
    )
    parser.add_argument(
        "--jobs",
        type=_positive_int,
        default=None,
        help="max commands to run concurrently (default: CPU count; 1 for serial)",
    )
    args = parser.parse_args(argv)

    if not args.contract.is_file():
        print(f"::error::{args.contract}: no validation contract to check")
        return 1

    entries, errors = parse_contract(args.contract.read_text())
    if not errors:
        errors = check_repository(entries, args.root)
    if args.run and not errors:
        errors = run_commands(entries, args.root, args.timeout, jobs=args.jobs)

    if errors:
        for error in errors:
            print(f"::error::{error}")
        print(f"validation_contract: {len(errors)} violation(s) in {args.contract}")
        return 1
    ran = " (and ran clean)" if args.run else ""
    print(
        f"validation_contract: {args.contract} - {len(entries)} command(s), clean{ran}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
