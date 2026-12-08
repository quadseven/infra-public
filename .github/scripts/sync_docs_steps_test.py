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

`Mint sync App token` runs the same way, against a local fake of the two
GitHub App endpoints: the sync PR must be pushed by an App, because GitHub
starts no pull_request checks for a push or PR made with GITHUB_TOKEN.

Python stdlib only (unittest), plus bash, git, curl and openssl.

Run: python3 .github/scripts/sync_docs_steps_test.py
"""

from __future__ import annotations

import base64
import http.server
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from deploy_k8s_steps_test import run, step_script

HERE = Path(__file__).resolve().parent
WORKFLOW = HERE.parent / "workflows" / "sync.public-repo-docs.yml"
SCANNER = HERE / "check_private_leaks.py"

PREPARE = "Prepare sync commit and PR text"
SCAN = "Scan sync diff and PR text"
MINT = "Mint sync App token"
OPEN = "Open sync PR"


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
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


class FakeGitHub:
    """A local stand-in for the two GitHub App endpoints the mint step calls.
    Records each request so a test can read the JWT and the token request."""

    def __init__(self, installed: bool = True) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def reply(self, code: int, payload: dict[str, object]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def record(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                fake.requests.append((self.command, self.path, dict(self.headers), self.rfile.read(size)))

            def do_GET(self) -> None:
                self.record()
                if self.path == "/repos/quadseven/target/installation" and installed:
                    self.reply(200, {"id": 4242})
                else:
                    self.reply(404, {"message": "Not Found"})

            def do_POST(self) -> None:
                self.record()
                if self.path == "/app/installations/4242/access_tokens":
                    self.reply(201, {"token": "ghs_minted_by_the_fake"})
                else:
                    self.reply(404, {"message": "Not Found"})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@unittest.skipUnless(shutil.which("openssl") and shutil.which("curl"), "needs openssl and curl")
class MintAppToken(unittest.TestCase):
    """`Mint sync App token`: a sync PR pushed with GITHUB_TOKEN starts none of
    the target repo's pull_request checks, so a required check never reports
    and the PR never merges. The step mints an App token when the App secrets
    are passed, warns and falls back when neither is, and fails otherwise."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.output = self.work / "github_output"
        self.output.write_text("")
        key = self.work / "app.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
        self.key_file = key
        self.key = key.read_text()
        self.mint = step_script(MINT, WORKFLOW.read_text())

    def run_mint(self, api: str, app_id: str, app_key: str) -> subprocess.CompletedProcess[str]:
        return run(
            self.mint,
            {
                "APP_ID": app_id,
                "APP_KEY": app_key,
                "REPO": "quadseven/target",
                "API_URL": api,
                "GITHUB_OUTPUT": str(self.output),
            },
            cwd=str(self.work),
        )

    def fake(self, installed: bool = True) -> FakeGitHub:
        gh = FakeGitHub(installed)
        self.addCleanup(gh.close)
        return gh

    def test_no_app_secrets_warns_and_leaves_github_token(self):
        gh = self.fake()
        done = self.run_mint(gh.url, "", "")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("::warning title=sync PR uses GITHUB_TOKEN::", done.stdout)
        self.assertEqual(self.output.read_text(), "", "no token output means Open sync PR uses github.token")
        self.assertEqual(gh.requests, [], "no App, no API call")

    def test_app_secrets_mint_a_scoped_token(self):
        gh = self.fake()
        done = self.run_mint(gh.url, "123456", self.key)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.output.read_text(), "token=ghs_minted_by_the_fake\n")
        self.assertIn("::add-mask::ghs_minted_by_the_fake", done.stdout)
        self.assertNotIn("::warning", done.stdout)

        (get_method, get_path, headers, _), (post_method, post_path, _, body) = gh.requests
        self.assertEqual((get_method, get_path), ("GET", "/repos/quadseven/target/installation"))
        self.assertEqual((post_method, post_path), ("POST", "/app/installations/4242/access_tokens"))
        # The token is scoped to the target repo and the sync's two permissions.
        self.assertEqual(
            json.loads(body),
            {"repositories": ["target"], "permissions": {"contents": "write", "pull_requests": "write"}},
        )
        # The JWT names the App, is short-lived, and is signed by the App key.
        jwt = headers["Authorization"].removeprefix("Bearer ")
        head, claims, sig = jwt.split(".")
        self.assertEqual(json.loads(b64url_decode(head)), {"alg": "RS256", "typ": "JWT"})
        payload = json.loads(b64url_decode(claims))
        self.assertEqual(payload["iss"], "123456")
        self.assertLessEqual(payload["exp"] - payload["iat"], 600)
        pub = self.work / "app.pub"
        subprocess.run(["openssl", "rsa", "-in", str(self.key_file), "-pubout", "-out", str(pub)], check=True, capture_output=True)
        (self.work / "signed").write_text(f"{head}.{claims}")
        (self.work / "sig").write_bytes(b64url_decode(sig))
        verified = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(self.work / "sig"), str(self.work / "signed")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_only_one_app_secret_fails(self):
        gh = self.fake()
        for app_id, app_key in (("123456", ""), ("", self.key)):
            done = self.run_mint(gh.url, app_id, app_key)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn("only one of DOCS_SYNC_APP_ID and DOCS_SYNC_APP_KEY", done.stdout)
        self.assertEqual(self.output.read_text(), "")

    def test_an_app_not_installed_on_the_repo_fails_instead_of_falling_back(self):
        done = self.run_mint(self.fake(installed=False).url, "123456", self.key)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("not installed on quadseven/target", done.stdout)
        self.assertEqual(self.output.read_text(), "")

    def test_open_step_pushes_and_calls_gh_with_the_minted_token(self):
        # The fallback lives in the expression, the push in the script: both
        # must read GH_TOKEN, or the App token is minted and never used.
        text = WORKFLOW.read_text()
        self.assertIn("GH_TOKEN: ${{ steps.app.outputs.token || github.token }}", text)
        open_pr = step_script(OPEN, text)
        self.assertIn('git push -f "https://x-access-token:${GH_TOKEN}@', open_pr)
        self.assertNotIn("git push -f origin", open_pr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
