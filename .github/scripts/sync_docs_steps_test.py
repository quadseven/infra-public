#!/usr/bin/env python3
"""Runs the real leak-scan steps of sync.public-repo-docs.yml under bash
(infra-public#113).

The docs-sync job is the one recurring PR whose whole diff is content copied
in from another repo, so it scans its own staged diff and PR text before it
opens the PR, and opens nothing on a finding. These tests lift two steps out
of the workflow file as it is on disk and run them, in order, against a real
git repo and the real scanner:

- `Prepare sync commit and PR text`
- `Scan sync diff and PR text`

A test that only read the YAML passed while the scan step called the scanner
with two mutually exclusive flags, which is a usage error on every run. Each
case here checks an exit code from the step as written, both ways: a clean
sync passes and a seeded one is refused.

The sync PR must be pushed by a GitHub App, because GitHub starts no
pull_request checks for a push or PR made with GITHUB_TOKEN. `Check sync App
secrets` runs the same way, and the job's step order is checked so the App key
reaches only the SHA-pinned token action, before any fetched code runs.

Python stdlib only (unittest), plus bash and git.

Run: python3 .github/scripts/sync_docs_steps_test.py
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy_k8s_steps_test import run, step_script

HERE = Path(__file__).resolve().parent
WORKFLOW = HERE.parent / "workflows" / "sync.public-repo-docs.yml"
SCANNER = HERE / "check_private_leaks.py"

PREPARE = "Prepare sync commit and PR text"
SCAN = "Scan sync diff and PR text"
CHECK = "Check sync App secrets"
MINT = "Mint sync App token"
FETCH = "Fetch leak scanner"
OPEN = "Open sync PR"
SELF_CALLER = HERE.parent / "workflows" / "self-sync.public-repo-docs.yml"


GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
    )


# fmt: off
# Fixture lines carry a trailing `leak-guard-allow` marker, which the scanner
# only honors on the SAME line as the hit, so the formatter stays out of here.
class SyncScan(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.target = self.work / "target"
        self.target.mkdir()
        git(self.target, "init", "-q", "-b", "main")
        (self.target / "AGENTS.md").write_text("# Agents\n\nOld policy.\n")
        (self.target / "CLAUDE.md").write_text("# Claude\n")
        git(self.target, "add", ".")
        git(self.target, "commit", "-qm", "base")
        text = WORKFLOW.read_text()
        self.prepare = step_script(PREPARE, text)
        self.scan = step_script(SCAN, text)

    def sync(self, agents: str, scanner: Path = SCANNER) -> subprocess.CompletedProcess[str]:
        """Leave AGENTS.md changed and unstaged, as `Diff and stage update`
        does, then run Prepare and Scan in order, as the job does."""
        (self.target / "AGENTS.md").write_text(agents)
        prepared = run(self.prepare, {"BRANCH": "chore/sync-public-repo-docs"}, cwd=str(self.target))
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        return run(self.scan, {"SCANNER": str(scanner)}, cwd=str(self.target))

    def test_a_clean_sync_passes(self):
        done = self.sync("# Agents\n\nNew policy.\n")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        # Both halves ran: the diff and the PR text are each reported clean.
        self.assertEqual(done.stdout.count("leak guard: clean"), 2, done.stdout)

    def test_the_pr_text_holds_no_open_box(self):
        """Nobody ticks a generated text, and a pull request with an open box is not merged."""
        self.sync("# Agents\n\nNew policy.\n")
        body = (self.work / "pr-body.txt").read_text()
        criteria = body.split("## Acceptance criteria\n", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(len(re.findall(r"^- \S", criteria, re.M)), 3)
        self.assertNotRegex(body, r"\[\s\]")

    def test_a_leak_in_the_synced_diff_is_refused(self):
        done = self.sync("# Agents\n\nSee 10.1.2.3 for details.\n")  # leak-guard-allow: fixture
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("BLOCKED", done.stderr)

    def test_a_leak_in_the_pr_text_is_refused(self):
        # Prepare writes the PR text, so seed it after Prepare and before Scan.
        (self.target / "AGENTS.md").write_text("# Agents\n\nNew policy.\n")
        prepared = run(self.prepare, {"BRANCH": "chore/sync-public-repo-docs"}, cwd=str(self.target))
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        with open(self.work / "pr-text.txt", "a", encoding="utf-8") as fh:
            fh.write("Ported from /Users/somebody/dev/x\n")  # leak-guard-allow: fixture
        done = run(self.scan, {"SCANNER": str(SCANNER)}, cwd=str(self.target))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("BLOCKED", done.stderr)

    def test_the_scan_covers_only_the_sync_commit(self):
        # A leak already on the default branch is not this PR's diff; the
        # full-tree sweep owns that. Only lines the sync adds are scanned.
        (self.target / "CLAUDE.md").write_text("# Claude\n\nhost 10.1.2.3\n")  # leak-guard-allow: fixture
        git(self.target, "commit", "-qam", "pre-existing")
        done = self.sync("# Agents\n\nNew policy.\n")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_missing_scanner_fails_closed(self):
        done = self.sync("# Agents\n\nNew policy.\n", scanner=self.work / "absent.py")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("leak scanner was not fetched", done.stdout)
# fmt: on


class Variants(unittest.TestCase):
    """`Diff and stage update` for both variants (infra-public#252), run as
    written, then judged by the shared documentation check itself: what the
    sync writes is what the check accepts."""

    ROOT = HERE.parents[1]
    MARKER = "<!-- repo-specific below -->\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.target = self.work / "target"
        self.target.mkdir()
        canonical = self.work / "canonical"
        shutil.copytree(self.ROOT / "templates", canonical / "templates")
        git(canonical, "init", "-q", "-b", "main")
        git(canonical, "add", ".")
        git(canonical, "commit", "-qm", "templates")

    def stage(self, variant: str) -> tuple[subprocess.CompletedProcess[str], str]:
        out = self.work / "github_output"
        out.write_text("")
        script = step_script("Diff and stage update", WORKFLOW.read_text())
        done = run(script, {"VARIANT": variant, "GITHUB_OUTPUT": str(out)}, cwd=str(self.work))
        return done, out.read_text()

    def drift(self, variant: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HERE / "template_drift.py"), "--variant", variant,
             "--templates", str(self.work / "canonical/templates/public-repo"), "--target", str(self.target)],
            capture_output=True, text=True, timeout=30,
        )

    OUTLINE = "## Layout\n\nOurs.\n## Commands\n## Checks\n## Traps\n## Deploy\n## Ownership\n"

    def test_a_synced_repo_passes_the_check_of_its_own_variant_only(self):
        for variant, other in (("public", "private"), ("private", "public")):
            for name in ("AGENTS.md", "CLAUDE.md"):
                (self.target / name).unlink(missing_ok=True)
            done, out = self.stage(variant)
            self.assertEqual((done.returncode, out), (0, "changed=true\n"), done.stdout + done.stderr)
            agents = self.target / "AGENTS.md"
            agents.write_text(agents.read_text() + self.OUTLINE)
            passed = self.drift(variant)
            self.assertEqual(passed.returncode, 0, passed.stdout)
            self.assertEqual(self.drift(other).returncode, 1)
            self.assertEqual(self.stage(variant)[1], "changed=false\n")

    def test_a_private_sync_keeps_the_repos_own_part(self):
        own = self.OUTLINE
        (self.target / "AGENTS.md").write_text("# Old hand copy\n" + self.MARKER + own)
        done, out = self.stage("private")
        self.assertEqual((done.returncode, out), (0, "changed=true\n"), done.stdout + done.stderr)
        text = (self.target / "AGENTS.md").read_text()
        self.assertTrue(text.endswith(self.MARKER + own))
        self.assertNotIn("Old hand copy", text)
        self.assertEqual(self.drift("private").returncode, 0)

    def test_a_private_file_without_the_marker_is_left_alone(self):
        (self.target / "AGENTS.md").write_text("# Hand copy\n")
        done, _ = self.stage("private")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("::warning title=AGENTS.md not synced::", done.stdout)
        self.assertEqual((self.target / "AGENTS.md").read_text(), "# Hand copy\n")

    def test_an_unknown_variant_stops_the_sync(self):
        done, out = self.stage("secret")
        self.assertEqual((done.returncode, out), (1, ""), done.stdout + done.stderr)
        self.assertIn("::error::variant must be public or private", done.stdout)

    def test_the_variant_defaults_to_public_in_both_workflows(self):
        for name in ("sync.public-repo-docs.yml", "_reusable.template-drift.yml"):
            text = (HERE.parent / "workflows" / name).read_text()
            block = re.search(r"^      variant:\n((?:        .*\n)+)", text, re.M)
            self.assertIsNotNone(block, name)
            self.assertRegex(block[1], r'default: "?public"?\n')

    def test_the_pr_text_names_the_private_rules(self):
        git(self.target, "init", "-q", "-b", "main")
        git(self.target, "commit", "-q", "--allow-empty", "-m", "base")
        self.stage("private")
        prepare = step_script(PREPARE, WORKFLOW.read_text())
        done = run(prepare, {"BRANCH": "b", "VARIANT": "private"}, cwd=str(self.target))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        body = (self.work / "pr-body.txt").read_text()
        self.assertIn("shared work rules", body)
        self.assertNotIn("public repo's issues", body)
        self.assertIn("## Acceptance criteria", body)


STEP_HEAD = re.compile(r"^      - name: (.+)$", re.M)


def steps(text: str) -> list[tuple[str, str]]:
    """(name, body) for each step of the sync job, in file order."""
    heads = list(STEP_HEAD.finditer(text))
    return [
        (m.group(1).strip().strip("\"'"), text[m.start() : heads[i + 1].start() if i + 1 < len(heads) else len(text)])
        for i, m in enumerate(heads)
    ]


class AppSecrets(unittest.TestCase):
    """`Check sync App secrets`, run as written. A sync PR pushed with
    GITHUB_TOKEN starts none of the target repo's pull_request checks, so a
    required check never reports and the PR never merges. Both secrets: use
    the App. Neither: warn and fall back. One: fail."""

    def check(self, has_client_id: str, has_key: str) -> tuple[subprocess.CompletedProcess[str], str]:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "github_output"
            out.write_text("")
            done = run(
                step_script(CHECK, WORKFLOW.read_text()),
                {"HAS_CLIENT_ID": has_client_id, "HAS_KEY": has_key, "GITHUB_OUTPUT": str(out)},
            )
            return done, out.read_text()

    def test_both_secrets_use_the_app(self):
        done, out = self.check("true", "true")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(out, "use_app=true\n")
        self.assertNotIn("::warning", done.stdout)

    def test_no_secrets_warn_and_fall_back_to_github_token(self):
        done, out = self.check("false", "false")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(out, "use_app=false\n")
        self.assertIn("::warning title=sync PR uses GITHUB_TOKEN::", done.stdout)

    def test_one_secret_fails(self):
        for pair in (("true", "false"), ("false", "true")):
            done, out = self.check(*pair)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn("only one of DOCS_SYNC_APP_CLIENT_ID and DOCS_SYNC_APP_KEY", done.stdout)
            self.assertEqual(out, "")


class KeyExposure(unittest.TestCase):
    """The App key reaches one step only, a SHA-pinned token action that runs
    before any code fetched at run time. Fetched code (the leak scanner) is
    taken at this workflow's own commit, and every later step sees only the
    scoped token."""

    def setUp(self) -> None:
        self.text = WORKFLOW.read_text()
        self.steps = steps(self.text)
        self.names = [name for name, _ in self.steps]
        self.body = dict(self.steps)

    def test_only_the_token_action_reads_the_key_value(self):
        readers = [n for n, b in self.steps if "secrets.DOCS_SYNC_APP_KEY" in b]
        self.assertEqual(readers, [CHECK, MINT])
        # The check step sees a boolean, never the value.
        self.assertIn("HAS_KEY: ${{ secrets.DOCS_SYNC_APP_KEY != '' }}", self.body[CHECK])
        self.assertIn("private-key: ${{ secrets.DOCS_SYNC_APP_KEY }}", self.body[MINT])
        self.assertNotIn("run:", self.body[MINT])

    def test_the_token_action_is_sha_pinned_and_scoped(self):
        mint = self.body[MINT]
        self.assertRegex(mint, r"uses: actions/create-github-app-token@[0-9a-f]{40} # v\d+\.\d+\.\d+")
        self.assertIn("repositories: ${{ github.repository }}", mint)
        self.assertIn("permission-contents: write", mint)
        self.assertIn("permission-pull-requests: write", mint)
        self.assertEqual(len(re.findall(r"^\s+permission-", mint, re.M)), 2, "no permission beyond the two")

    def test_the_token_is_minted_before_any_fetched_code(self):
        self.assertLess(self.names.index(CHECK), self.names.index(MINT))
        self.assertLess(self.names.index(MINT), self.names.index(FETCH))
        self.assertLess(self.names.index(MINT), self.names.index(SCAN))

    def test_the_scanner_is_fetched_at_this_workflows_own_commit(self):
        fetch = self.body[FETCH]
        self.assertIn("repository: ${{ job.workflow_repository }}", fetch)
        self.assertIn("ref: ${{ job.workflow_sha }}", fetch)
        self.assertNotIn("ref: main", fetch)
        self.assertIn("persist-credentials: false", fetch)

    def test_open_step_pushes_and_calls_gh_with_the_minted_token(self):
        # The fallback lives in the expression, the push in the script: both
        # must read GH_TOKEN, or the App token is minted and never used.
        self.assertIn("GH_TOKEN: ${{ steps.app.outputs.token || github.token }}", self.body[OPEN])
        open_pr = step_script(OPEN, self.text)
        self.assertIn('git push -f "https://x-access-token:${GH_TOKEN}@', open_pr)
        self.assertNotIn("git push -f origin", open_pr)

    def test_callers_pass_secrets_by_name_not_inherit(self):
        # `secrets: inherit` would hand this cross-repo workflow every secret
        # the caller holds. The documented caller and this repo's own caller
        # name the two secrets, or none.
        inherit = re.compile(r"^[#\s]*secrets:\s*inherit\s*$", re.M)
        self.assertIsNone(inherit.search(self.text), "the documented caller uses secrets: inherit")
        self.assertIn("#         DOCS_SYNC_APP_KEY: ${{ secrets.DOCS_SYNC_APP_KEY }}", self.text)
        self.assertIsNone(inherit.search(SELF_CALLER.read_text()), "this repo's caller uses secrets: inherit")


if __name__ == "__main__":
    unittest.main(verbosity=2)
