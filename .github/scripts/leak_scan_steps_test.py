#!/usr/bin/env python3
"""Runs the PR fetch and issue-comment steps of _reusable.leak-scan.yml under bash.

On an `issues` event the leak scan has no check to fail, so step 9 tells the
filer through a comment, and each comment is an email. The test lifts that
step's `run:` script out of the workflow file as it is on disk and runs it
against a fake `gh` that serves canned comments and records every write, the
same approach as deploy_k8s_steps_test.py.

Python stdlib only (unittest), plus bash and jq (both on the runner).

Run: python3 .github/scripts/leak_scan_steps_test.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / "workflows" / "_reusable.leak-scan.yml"
SCANNER = Path(__file__).resolve().parent / "check_private_leaks.py"
STEP_RE = re.compile(r"^(\s*)- name:\s*(.+?)\s*$")


def step(prefix: str) -> tuple[str, str]:
    """The `if:` line and dedented `run: |` block of the step whose name
    starts with `prefix`, so a renamed step is still found by its number."""
    lines = WORKFLOW.read_text().splitlines()
    for i, line in enumerate(lines):
        m = STEP_RE.match(line)
        if not m or not m.group(2).strip("\"'").startswith(prefix):
            continue
        step_indent = len(m.group(1))
        cond = ""
        for j in range(i + 1, len(lines)):
            cur = lines[j]
            if cur.strip() and len(cur) - len(cur.lstrip()) <= step_indent:
                break
            if cur.strip().startswith("if:"):
                cond = cur.strip()[3:].strip()
            if re.match(r"^\s*run:\s*\|\s*$", cur):
                key_indent = len(cur) - len(cur.lstrip())
                body = []
                for k in range(j + 1, len(lines)):
                    nxt = lines[k]
                    if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= key_indent:
                        break
                    body.append(nxt)
                indent = min(len(b) - len(b.lstrip()) for b in body if b.strip())
                return cond, "\n".join(b[indent:] for b in body) + "\n"
        raise AssertionError(f"step {prefix!r} has no `run: |` block")
    raise AssertionError(f"no step starting {prefix!r} in {WORKFLOW.name}")


FAKE_GH = r"""#!/usr/bin/env bash
# Logs each call; a GET of the comments list prints the canned comments.
printf '%s\0' "$@" >> "$GH_LOG"; printf '\036' >> "$GH_LOG"
if [ "$1" = api ] && [[ " $* " != *" -X "* ]] && [[ "$*" == *"/comments"* ]]; then
  if [ -n "${GH_LIST_FAILS:-}" ]; then echo "HTTP 502" >&2; exit 1; fi
  cat "$GH_COMMENTS"
fi
"""

COMMENT_STEP = "9."
BOT = "github-actions[bot]"
FINDING_OUTPUT = """BLOCKED: private infrastructure identifiers found (9 shape patterns)

  {path}:1  [private-issue-ref] - a cross-repo issue reference (may name a private repo)
  {path}:4  [deny-list] - a deny-listed term

This repo is PUBLIC.
"""


# Never skipped in CI (CI=true on every Actions runner): a skip there would
# report green over tests that did not run.
@unittest.skipIf(shutil.which("jq") is None and not os.environ.get("CI"), "jq is on the runner; install it to run this here")
class IssueComment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-step-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.log = self.tmp / "gh.log"
        self.log.write_text("")
        self.comments = self.tmp / "comments.json"
        self.scan = self.tmp / "text-scan.txt"
        self.path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"

    def run_step(self, worst: str, comments: list[dict], scan_output: str = "", **env: str) -> list[list[str]]:
        done, writes = self.attempt(worst, comments, scan_output, **env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return writes

    def attempt(
        self, worst: str, comments: list[dict], scan_output: str = "", **env: str
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        self.comments.write_text(json.dumps(comments))
        self.scan.write_text(scan_output.format(path=self.tmp / "text.md"))
        _, script = step(COMMENT_STEP)
        done = subprocess.run(
            [shutil.which("bash") or "bash", "-e", "-c", script],
            env={
                "PATH": self.path,
                "GH_LOG": str(self.log),
                "GH_COMMENTS": str(self.comments),
                "GH_TOKEN": "unused",
                "REPO": "owner/public-repo",
                "ISSUE_NUMBER": "7",
                "WORST": worst,
                "SCAN_OUTPUT": str(self.scan),
                "RUN_URL": "https://github.com/owner/public-repo/actions/runs/1",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        calls = [c.split("\0")[:-1] for c in self.log.read_text().split("\036") if c]
        return done, [c for c in calls if not (c[0] == "api" and "-X" not in c)]

    def body_of(self, call: list[str]) -> str:
        for i, arg in enumerate(call):
            if arg == "--body":
                return call[i + 1]
            if arg.startswith("body="):
                return arg[len("body="):]
        raise AssertionError(f"no body in {call}")

    def test_the_comment_names_each_flagged_line_and_rule(self):
        writes = self.run_step("1", [], FINDING_OUTPUT)
        self.assertEqual(len(writes), 1, writes)
        body = self.body_of(writes[0])
        self.assertIn("title: private-issue-ref\n", body)
        self.assertIn("body line 3: deny-list\n", body)
        self.assertIn("https://github.com/owner/public-repo/actions/runs/1", body)

    def test_the_comment_never_repeats_the_matched_text(self):
        body = self.body_of(self.run_step("1", [], FINDING_OUTPUT)[0])
        self.assertNotIn("other-repo", body)
        self.assertNotIn("redacted", body)

    def test_the_real_scanner_output_is_read_line_by_line(self):
        # Built at run time so this file's own diff carries no reference.
        ref = "other" + "-repo#" + "12"
        text = self.tmp / "text.md"
        text.write_text(f"A title\nfirst line\nsee {ref}\n")
        scanned = subprocess.run(
            ["python3", str(SCANNER), "--text-file", str(text), "--allow-repo-ref", "owner/public-repo"],
            # Both streams, as step 8's `2>&1` keeps them: findings go to stderr.
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30, check=False,
        )
        self.assertEqual(scanned.returncode, 1, scanned.stdout)
        body = self.body_of(self.run_step("1", [], scanned.stdout.replace("{", "{{").replace("}", "}}"))[0])
        self.assertIn("body line 2: private-issue-ref\n", body)
        self.assertNotIn(ref, body)

    def test_step_8_keeps_both_scanner_streams_for_step_9(self):
        _, script = step("8.")
        self.assertRegex(script, r'--text-file "\$RUNNER_TEMP/text.md".*> "\$RUNNER_TEMP/text-scan.txt" 2>&1')
        self.assertIn('echo "textscan=$RUNNER_TEMP/text-scan.txt"', script)

    def test_a_failed_comment_listing_fails_the_step_and_posts_nothing(self):
        done, writes = self.attempt("1", [], FINDING_OUTPUT, GH_LIST_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(writes, [])

    def test_a_second_finding_edits_the_earlier_comment_instead_of_mailing_again(self):
        earlier = {"id": 55, "user": {"login": BOT}, "body": "<!-- leak-scan:issue-text -->\nold"}
        writes = self.run_step("1", [earlier], FINDING_OUTPUT)
        self.assertEqual(len(writes), 1, writes)
        self.assertEqual(writes[0][:4], ["api", "-X", "PATCH", "repos/owner/public-repo/issues/comments/55"])

    def test_an_older_unmarked_warning_is_reused_too(self):
        legacy = {"id": 41, "user": {"login": BOT}, "body": ":warning: **Leak scan found a possible thing.**"}
        writes = self.run_step("1", [legacy], FINDING_OUTPUT)
        self.assertEqual(writes[0][:4], ["api", "-X", "PATCH", "repos/owner/public-repo/issues/comments/41"])

    def test_a_clean_rescan_removes_the_warning(self):
        earlier = {"id": 55, "user": {"login": BOT}, "body": "<!-- leak-scan:issue-text -->\nold"}
        writes = self.run_step("0", [earlier], "leak guard: clean\n")
        self.assertEqual(writes, [["api", "-X", "DELETE", "repos/owner/public-repo/issues/comments/55"]])

    def test_a_clean_scan_with_no_warning_writes_nothing(self):
        self.assertEqual(self.run_step("0", [], "leak guard: clean\n"), [])

    def test_a_person_quoting_the_marker_is_left_alone(self):
        quoted = {"id": 9, "user": {"login": "someone"}, "body": "<!-- leak-scan:issue-text -->\nmine"}
        writes = self.run_step("0", [quoted], "leak guard: clean\n")
        self.assertEqual(writes, [])

    def test_the_step_runs_on_clean_and_finding_issue_scans_but_not_on_scan_failure(self):
        cond, _ = step(COMMENT_STEP)
        self.assertIn("github.event_name == 'issues'", cond)
        self.assertIn("steps.scan.outputs.worst == '0'", cond)
        self.assertIn("steps.scan.outputs.worst == '1'", cond)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, capture_output=True, text=True, timeout=30, check=True,
    )
    return done.stdout.strip()


FETCH_STEP = "7b."


def event_file(folder: Path, kind: str, title: str, body: str | None) -> str:
    """The event file as the runner writes it: a body left empty is null."""
    path = folder / "event.json"
    path.write_text(json.dumps({"action": "edited", kind: {"number": 7, "title": title, "body": body}}))
    return str(path)


class TextStaysOutOfTheLog(unittest.TestCase):
    """The runner prints a step's `env` and output into a public log, which
    outlives an edit of the text. So no step takes the text as a value, and the
    scan step prints places, rules and the rule sets that ran."""

    TEXT = re.compile(r"github\.event\.(?:issue|pull_request|comment|review)\.(?:title|body)|github\.event\s*}}"
                      r"|toJSON\(\s*github")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-quiet-"))
        self.addCleanup(shutil.rmtree, self.tmp)

    def scan(self, kind: str, title: str, body: str | None, event: str = "", deny: str = "") -> tuple[str, str]:
        _, script = step("8.")
        out = self.tmp / "out.txt"
        out.write_text("")
        done = subprocess.run(
            [shutil.which("bash") or "bash", "-e", "-c", script], cwd=self.tmp,
            env={"PATH": f"{self.tmp}:" + os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp), "MODE": "pr",
                 "EVENT": "issues", "SCANNER": str(SCANNER), "OWN_REPO": "owner/public-repo", "EXTRA_REFS": "", "EXAMPLES_FILE": "",
                 "DENY_PARAM": deny, "PERSONAL_DATA": "false", "GITHUB_OUTPUT": str(out), "RUNNER_TEMP": str(self.tmp),
                 "GITHUB_EVENT_PATH": event or event_file(self.tmp, kind, title, body)},
            capture_output=True, text=True, timeout=60, check=False,
        )
        worst = dict(line.split("=", 1) for line in out.read_text().splitlines()).get("worst", "")
        return worst, done.stdout + done.stderr

    def test_no_step_takes_the_text_as_a_value(self):
        for name in (WORKFLOW, WORKFLOW.with_name("self-leak-scan.yml")):
            for line in name.read_text().splitlines():
                if not line.lstrip().startswith("#"):
                    self.assertNotRegex(line, self.TEXT)

    def test_the_own_caller_shows_no_title_as_its_run_name(self):
        self.assertRegex(WORKFLOW.with_name("self-leak-scan.yml").read_text(), r"(?m)^run-name: [\w -]+$")

    def test_the_log_names_the_place_and_the_rule_and_holds_no_text(self):
        # Built at run time so this file's own diff carries no hostname.
        name = "srv" + "-box-01"
        for kind in ("issue", "pull_request"):
            worst, log = self.scan(kind, f"about {name}", f"a quiet word\r\n\r\nsee {name}")
            self.assertEqual(worst, "1", log)
            self.assertIn("text.md:1  [server-hostname]", log)
            self.assertIn("text.md:4  [server-hostname]", log)
            self.assertNotIn(name, log)
            self.assertNotIn("quiet word", log)

    def test_the_log_states_the_rule_sets_that_ran(self):
        _, log = self.scan("issue", "a title", "a body")
        self.assertRegex(log, r"\d+ shape patterns, deny-list not configured")
        aws = self.tmp / "aws"
        aws.write_text("#!/bin/sh\necho zyxwv\n")
        aws.chmod(0o755)
        worst, log = self.scan("issue", "a title", "by zyxwv", deny="/some/param")
        self.assertEqual(worst, "1", log)
        self.assertRegex(log, r"\d+ shape patterns, 1 deny-list terms")
        self.assertNotIn("zyxwv", log)

    def test_an_empty_body_is_scanned_as_empty(self):
        self.assertEqual(self.scan("issue", "a title", None)[0], "0")

    def test_an_event_without_a_text_is_not_clean(self):
        empty = self.tmp / "none.json"
        for text in ("{}", "", "not json"):
            empty.write_text(text)
            self.assertNotEqual(self.scan("", "", "", event=str(empty))[0], "0", text)


class SquashMergedPrDiff(unittest.TestCase):
    """An edit to a PR after a squash merge and source-branch deletion
    (a consumer hit exit 128 here). The squash commit is new, so the old head is
    reachable only through the retained `refs/pull/<n>/head`; the clone that
    actions/checkout makes (every branch and tag) does not hold it."""

    @classmethod
    def _make_template(cls, name: str, feature_line: str) -> tuple[Path, str, str]:
        root = Path(cls._template_tmp.name) / name
        root.mkdir()
        work = root / "work"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        (work / "a.txt").write_text("base\n")
        git(work, "add", "a.txt")
        git(work, "commit", "-q", "-m", "base")
        base = git(work, "rev-parse", "HEAD")
        git(work, "checkout", "-q", "-b", "feature")
        (work / "a.txt").write_text("base\n" + feature_line + "\n")
        git(work, "commit", "-q", "-am", "feature")
        head = git(work, "rev-parse", "HEAD")
        git(work, "checkout", "-q", "main")
        git(work, "merge", "-q", "--squash", "feature")
        git(work, "commit", "-q", "-m", "squash")
        origin = root / "origin.git"
        git(root, "clone", "-q", "--bare", str(work), str(origin))
        git(origin, "update-ref", "refs/pull/7/head", head)
        git(origin, "branch", "-D", "feature")
        git(origin, "reflog", "expire", "--expire=now", "--all")
        git(origin, "gc", "-q", "--prune=now")
        # What checkout with fetch-depth 0 leaves: every branch and tag.
        git(root, "clone", "-q", "--no-local", str(origin), "_repo")
        missing = subprocess.run(
            ["git", "cat-file", "-e", head + "^{commit}"],
            cwd=root / "_repo", capture_output=True, check=False,
        )
        if missing.returncode == 0:
            raise AssertionError("the clone must not already hold the old head")
        return root, base, head

    @classmethod
    def setUpClass(cls) -> None:
        cls._template_tmp = tempfile.TemporaryDirectory(prefix="leak-scan-squash-tpl-")
        cls._templates = {
            "an ordinary line": cls._make_template("clean", "an ordinary line"),
            "see " + "srv" + "-box-01": cls._make_template("denied", "see " + "srv" + "-box-01"),
        }

    @classmethod
    def tearDownClass(cls) -> None:
        cls._template_tmp.cleanup()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-squash-"))
        self.addCleanup(shutil.rmtree, self.tmp)

    def build(self, feature_line: str, keep_pull_ref: bool = True) -> tuple[str, str]:
        tpl_root, base, head = self._templates[feature_line]
        origin = self.tmp / "origin.git"
        repo = self.tmp / "_repo"
        shutil.copytree(tpl_root / "origin.git", origin)
        shutil.copytree(tpl_root / "_repo", repo)
        git(repo, "remote", "set-url", "origin", str(origin))
        if not keep_pull_ref:
            git(origin, "update-ref", "-d", "refs/pull/7/head")
            git(origin, "gc", "-q", "--prune=now")
        return base, head

    def run_script(self, prefix: str, **env: str) -> subprocess.CompletedProcess[str]:
        _, script = step(prefix)
        return subprocess.run(
            [shutil.which("bash") or "bash", "-e", "-c", script],
            cwd=self.tmp,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp), **env},
            capture_output=True, text=True, timeout=60, check=False,
        )

    def fetch(self, base: str, head: str) -> subprocess.CompletedProcess[str]:
        return self.run_script(FETCH_STEP, BASE_SHA=base, HEAD_SHA=head, PR_NUMBER="7", FETCH_TOKEN="")

    def scan(self, base: str, head: str) -> str:
        out = self.tmp / "out.txt"
        out.write_text("")
        done = self.run_script(
            "8.", MODE="pr", EVENT="pull_request", SCANNER=str(SCANNER), BASE_SHA=base, HEAD_SHA=head,
            CHANGED_FILES="1", OWN_REPO="owner/public-repo", EXTRA_REFS="", DENY_PARAM="", PERSONAL_DATA="false", EXAMPLES_FILE="",
            GITHUB_EVENT_PATH=event_file(self.tmp, "pull_request", "A title", "A body"),
            GITHUB_OUTPUT=str(out), RUNNER_TEMP=str(self.tmp),
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return dict(line.split("=", 1) for line in out.read_text().splitlines())["worst"]

    def test_the_old_head_is_recovered_through_the_pull_ref_and_scans_clean(self):
        base, head = self.build("an ordinary line")
        done = self.fetch(base, head)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.scan(base, head), "0")

    def test_a_denied_line_on_the_recovered_head_still_fails(self):
        # Built at run time so this file's own diff carries no hostname.
        base, head = self.build("see " + "srv" + "-box-01")
        done = self.fetch(base, head)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.scan(base, head), "1")

    def test_an_unrecoverable_head_fails_closed(self):
        base, head = self.build("an ordinary line", keep_pull_ref=False)
        done = self.fetch(base, head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("::error::", done.stdout)
        self.assertIn(head, done.stdout)

    def test_a_pull_ref_at_another_commit_is_not_taken_for_the_head(self):
        base, _ = self.build("an ordinary line")
        done = self.fetch(base, "0" * 40)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("::error::", done.stdout)

    def test_an_unrecoverable_base_fails_closed(self):
        _, head = self.build("an ordinary line")
        done = self.fetch("1" * 40, head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("::error::", done.stdout)

    def test_the_fetch_runs_only_for_pull_requests_in_pr_mode(self):
        cond, _ = step(FETCH_STEP)
        self.assertEqual(cond, "github.event_name == 'pull_request' && inputs.mode == 'pr'")


FAKE_SCANNER = r"""import json, os, sys
with open(os.environ["SCANNER_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
"""


class PersonalDataInput(unittest.TestCase):
    """The `personal-data` input (infra-public#184): a private repo runs only
    the personal rules, so its own hosts are not flagged, and the run must
    carry a deny-list because the household layer is the point of the scan."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-personal-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "_repo").mkdir()
        self.scanner = self.tmp / "fake_scanner.py"
        self.scanner.write_text(FAKE_SCANNER)
        self.log = self.tmp / "scanner.log"
        self.log.write_text("")

    def run_script(self, prefix: str, **env: str) -> subprocess.CompletedProcess[str]:
        _, script = step(prefix)
        return subprocess.run(
            [shutil.which("bash") or "bash", "-e", "-c", script],
            cwd=self.tmp,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp), **env},
            capture_output=True, text=True, timeout=60, check=False,
        )

    def scan_calls(self, mode: str, event: str, personal: str) -> list[list[str]]:
        out = self.tmp / "out.txt"
        out.write_text("")
        done = self.run_script(
            "8.", MODE=mode, EVENT=event, SCANNER=str(self.scanner), SCANNER_LOG=str(self.log),
            BASE_SHA="a" * 40, HEAD_SHA="b" * 40, CHANGED_FILES="1", OWN_REPO="owner/private-repo",
            EXTRA_REFS="", DENY_PARAM="/some/param", PERSONAL_DATA=personal, EXAMPLES_FILE="",
            GITHUB_EVENT_PATH=event_file(
                self.tmp, "issue" if event == "issues" else "pull_request", "A title", "A body"),
            GITHUB_OUTPUT=str(out), RUNNER_TEMP=str(self.tmp),
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def resolve(self, **env: str) -> subprocess.CompletedProcess[str]:
        out = self.tmp / "deny-out.txt"
        out.write_text("")
        base = {"EXPLICIT_PARAM": "", "USE_SHARED": "false", "PERSONAL_DATA": "false",
                "SHARED_DENY_LIST_PARAM": "/shared/param", "GITHUB_OUTPUT": str(out)}
        return self.run_script("5b.", **{**base, **env})

    def test_the_flag_reaches_the_diff_and_the_text_scans_when_true(self):
        calls = self.scan_calls("pr", "pull_request", "true")
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("--diff", calls[0])
        self.assertIn("--text-file", calls[1])
        for call in calls:
            self.assertIn("--personal-data", call)
            self.assertIn("--deny-list-ssm", call)

    def test_the_flag_reaches_an_issue_text_scan_when_true(self):
        calls = self.scan_calls("pr", "issues", "true")
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("--personal-data", calls[0])

    def test_the_flag_reaches_the_full_tree_scan_when_true(self):
        calls = self.scan_calls("full-tree", "schedule", "true")
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("--tree", calls[0])
        self.assertIn("--personal-data", calls[0])

    def test_the_flag_is_absent_when_false(self):
        for mode, event in (("pr", "pull_request"), ("full-tree", "schedule")):
            self.log.write_text("")
            calls = self.scan_calls(mode, event, "false")
            self.assertTrue(calls)
            for call in calls:
                self.assertNotIn("--personal-data", call)

    def test_personal_data_without_a_deny_list_fails_closed_by_name(self):
        done = self.resolve(PERSONAL_DATA="true")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("::error::", done.stdout)
        self.assertIn("personal-data", done.stdout)

    def test_personal_data_with_either_deny_list_passes(self):
        self.assertEqual(self.resolve(PERSONAL_DATA="true", USE_SHARED="true").returncode, 0)
        self.assertEqual(self.resolve(PERSONAL_DATA="true", EXPLICIT_PARAM="/p").returncode, 0)

    def test_no_personal_data_and_no_deny_list_still_passes(self):
        self.assertEqual(self.resolve().returncode, 0)

    def test_the_input_is_a_boolean_that_defaults_to_false(self):
        text = WORKFLOW.read_text()
        m = re.search(r"\n      personal-data:\n((?:        .*\n)+)", text)
        self.assertIsNotNone(m, "no personal-data input")
        self.assertIn("type: boolean", m.group(1))
        self.assertIn("default: false", m.group(1))
        self.assertIn("PERSONAL_DATA: ${{ inputs.personal-data }}", text)


class AwsCliInstall(unittest.TestCase):
    """Step 6b: a runner with no `aws` gets a pinned, checksum-checked one."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-aws-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        # PATH is this directory alone, so a real `aws` on the host is unseen.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in ("bash", "mktemp", "mkdir", "cat", "chmod"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.path_file = self.tmp / "github_path"
        self.path_file.touch()
        self.fake("uname", 'echo "${FAKE_ARCH:-x86_64}"')
        self.fake("curl", 'echo "$@" >> "$RUNNER_TEMP/curl.log"')
        self.fake("sha256sum", 'cat >> "$RUNNER_TEMP/sums.log"; exit "${SUM_RC:-0}"')
        # "Unpacks" an installer that drops a working `aws` into --bin-dir.
        self.fake(
            "unzip",
            'mkdir -p "$4/aws"\n'
            "cat > \"$4/aws/install\" <<'EOF'\n"
            "#!/usr/bin/env bash\n"
            'mkdir -p "$4"; printf \'#!/usr/bin/env bash\\necho aws-cli/fake\\n\' > "$4/aws"; chmod +x "$4/aws"\n'
            "EOF\n"
            'chmod +x "$4/aws/install"',
        )

    def fake(self, name: str, body: str) -> None:
        f = self.bin / name
        f.write_text(f"#!{shutil.which('bash')}\n{body}\n")
        f.chmod(0o755)

    def run_step(self, **env: str) -> subprocess.CompletedProcess:
        _, script = step("6b.")
        text = WORKFLOW.read_text()
        block = text[text.index('"6b.') : text.index('"7. Assume')]
        pins = dict(re.findall(r'^          (AWSCLI_VERSION|SHA256_\w+): "?([\w.]+)"?$', block, re.M))
        return subprocess.run(
            [shutil.which("bash"), "-c", script],
            env={"PATH": str(self.bin), "RUNNER_TEMP": str(self.tmp), "GITHUB_PATH": str(self.path_file), **pins, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_a_runner_with_the_cli_downloads_nothing(self) -> None:
        self.fake("aws", "true")
        res = self.run_step()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((self.tmp / "curl.log").exists())
        self.assertEqual(self.path_file.read_text(), "")

    def test_a_runner_without_it_installs_and_exports_the_path(self) -> None:
        res = self.run_step()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("awscli-exe-linux-x86_64-2.36.20.zip", (self.tmp / "curl.log").read_text())
        self.assertIn("59bdfab4035b", (self.tmp / "sums.log").read_text())
        self.assertTrue((Path(self.path_file.read_text().strip()) / "aws").is_file())

    def test_arm_gets_the_arm_checksum(self) -> None:
        res = self.run_step(FAKE_ARCH="aarch64")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("e20779afe4c9", (self.tmp / "sums.log").read_text())

    def test_a_checksum_mismatch_fails_and_installs_nothing(self) -> None:
        res = self.run_step(SUM_RC="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.path_file.read_text(), "")

    def test_an_unpinned_architecture_fails(self) -> None:
        res = self.run_step(FAKE_ARCH="riscv64")
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse((self.tmp / "curl.log").exists())


class ExampleAddressList(unittest.TestCase):
    """Step 8 takes the list of made-up addresses from a commit no pull request
    can write to, so a change cannot add a real address and allow it."""

    LIST = "leak-examples.txt"
    LISTED = "10.1.2." + "3"
    OTHER = "10.1.2." + "4"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="leak-scan-examples-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / "_repo"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "-b", "main")

    def commit(self, **files: str) -> str:
        for name, text in files.items():
            (self.repo / name.replace("_", "-").replace("-txt", ".txt")).write_text(text + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "a change")
        return git(self.repo, "rev-parse", "HEAD")

    def scan(self, base: str = "", head: str = "", mode: str = "pr", event: str = "pull_request",
             listed: str = LIST, text: str = "A body") -> tuple[str, str]:
        out = self.tmp / "out.txt"
        out.write_text("")
        _, script = step("8.")
        kind = "issue" if event == "issues" else "pull_request"
        done = subprocess.run(
            [shutil.which("bash") or "bash", "-e", "-c", script], cwd=self.tmp,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
                 "MODE": mode, "EVENT": event, "SCANNER": str(SCANNER), "BASE_SHA": base, "HEAD_SHA": head,
                 "CHANGED_FILES": "1", "OWN_REPO": "owner/public-repo", "EXTRA_REFS": "", "DENY_PARAM": "",
                 "PERSONAL_DATA": "false", "EXAMPLES_FILE": listed, "RUNNER_TEMP": str(self.tmp),
                 "GITHUB_EVENT_PATH": event_file(self.tmp, kind, "A title", text),
                 "GITHUB_OUTPUT": str(out)},
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        worst = dict(line.split("=", 1) for line in out.read_text().splitlines())["worst"]
        return worst, done.stdout + done.stderr

    def test_an_address_the_base_lists_is_allowed_and_its_neighbour_is_not(self):
        base = self.commit(leak_examples_txt=self.LISTED)
        self.assertEqual(self.scan(base, self.commit(a_txt=self.LISTED), text=f"see {self.LISTED}")[0], "0")
        self.assertEqual(self.scan(base, self.commit(b_txt=self.OTHER))[0], "1")

    def test_a_pull_request_cannot_allow_its_own_address(self):
        base = self.commit(leak_examples_txt=self.LISTED)
        head = self.commit(leak_examples_txt=f"{self.LISTED}\n{self.OTHER}", a_txt=self.OTHER)
        self.assertEqual(self.scan(base, head)[0], "1")

    def test_a_pull_request_that_brings_the_first_list_is_scanned_without_it(self):
        base = self.commit(a_txt="nothing")
        worst, log = self.scan(base, self.commit(leak_examples_txt=self.LISTED))
        self.assertEqual(worst, "1", log)
        self.assertIn("not on the base commit yet", log)

    def test_the_full_tree_uses_the_list_of_its_own_commit(self):
        self.commit(leak_examples_txt=self.LISTED, a_txt=self.LISTED)
        self.assertEqual(self.scan(mode="full-tree", event="schedule")[0], "0")
        self.commit(a_txt=self.OTHER)
        self.assertEqual(self.scan(mode="full-tree", event="schedule")[0], "1")

    def test_a_full_tree_without_the_named_list_fails_closed(self):
        self.commit(a_txt="nothing")
        self.assertEqual(self.scan(mode="full-tree", event="schedule")[0], "2")

    def test_a_broken_list_is_refused_in_the_change_that_brings_it(self):
        for before in ({"a_txt": "nothing"}, {"leak_examples_txt": self.LISTED}):
            base = self.commit(**before)
            worst, log = self.scan(base, self.commit(leak_examples_txt="10.1.2.*"))
            self.assertEqual(worst, "2", log)
            self.assertIn("line 1", log)
            self.assertNotIn("10.1.2.*", log)

    def test_a_broken_list_on_the_base_allows_nothing_and_can_be_mended(self):
        base = self.commit(leak_examples_txt=f"{self.LISTED}\n10.1.2.*")
        worst, log = self.scan(base, self.commit(leak_examples_txt="# none"))
        self.assertEqual(worst, "0", log)
        self.assertIn("::warning::", log)
        git(self.repo, "checkout", "--quiet", "-B", "other", base)
        self.assertEqual(self.scan(base, self.commit(a_txt="nothing"))[0], "0")
        self.assertEqual(self.scan(base, self.commit(a_txt=self.LISTED))[0], "1")

    def test_a_full_tree_with_a_broken_list_fails_closed(self):
        self.commit(leak_examples_txt="10.1.2.*")
        self.assertEqual(self.scan(mode="full-tree", event="schedule")[0], "2")

    def test_a_change_that_removes_the_named_list_is_refused(self):
        base = self.commit(leak_examples_txt=self.LISTED)
        git(self.repo, "rm", "--quiet", self.LIST)
        self.assertEqual(self.scan(base, self.commit(a_txt="nothing"))[0], "2")

    def test_a_caller_that_names_no_existing_list_is_refused(self):
        base = self.commit(a_txt="nothing")
        self.assertEqual(self.scan(base, self.commit(b_txt="nothing"))[0], "2")

    def test_an_older_branch_without_the_list_is_not_blamed(self):
        fork = self.commit(a_txt="nothing")
        base = self.commit(leak_examples_txt=self.LISTED)
        git(self.repo, "checkout", "--quiet", "-b", "older", fork)
        self.assertEqual(self.scan(base, self.commit(b_txt="nothing"))[0], "0")

    def test_an_issue_is_scanned_without_the_list(self):
        self.commit(leak_examples_txt=self.LISTED)
        self.assertEqual(self.scan(event="issues", text=f"see {self.LISTED}")[0], "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
