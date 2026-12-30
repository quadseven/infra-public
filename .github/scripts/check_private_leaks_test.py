#!/usr/bin/env python3
"""Fixture suite for check_private_leaks.py.

Two things are pinned here, and the second matters more than the first.

1. MATCHING. Every generic shape has a positive and a negative fixture, so a
   regex tweak cannot quietly stop matching a class of leak, and the
   false-positive exemptions that make the guard survivable (a CI runner's
   /home/runner path, this repo's own bare issue refs, a scrub's `-` line) are
   held in place.

2. FAILING CLOSED. The reason this repo has a leak guard at all is that a check
   which degrades to green is worse than no check - it certifies. So the exit-2
   paths are exercised through the REAL CLI against a REAL git repo: an
   unresolvable diff range, an empty diff under --require-changes, an SSM read
   that errors, and an SSM parameter that resolves to nothing. Each must exit
   non-zero. A unit test that only proved the happy path would leave exactly the
   failure this whole thing exists to prevent untested.

Lines carrying a deliberate fixture leak are marked `leak-guard-allow` so the
guard can scan its own test suite without blocking on its own fixtures - the
marker is noisy on purpose, so an exemption is visible in review.

Python stdlib only (unittest), matching the script's zero-dependency design.

Run: python3 .github/scripts/check_private_leaks_test.py
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from check_private_leaks import (
    DenyRule,
    HOUSEHOLD,
    PERSONAL_ALLOW_MARKER,
    _load_input_text,
    _load_rules,
    _parse_args,
    _run_text_or_diff_mode,
    build_patterns,
    compile_rules,
    deny_rules,
    deny_rule,
    load_ssm_deny_list,
    main as leaks_main,
    parse_deny_list,
    parse_example_addresses,
    repo_ref_pattern,
    repo_url_pattern,
    scan,
    scan_tree,
    tree_files,
)

SCRIPT = Path(__file__).with_name("check_private_leaks.py")
REPO_ROOT = Path(__file__).resolve().parents[2]
# Owner-qualified, as the reusable workflow passes the calling repo.
RULES = build_patterns(["quadseven/infra-public"])


def hits(text: str, *, diff_mode: bool = False, rules=None) -> list[str]:
    return scan(text, rules or RULES, label="t", diff_mode=diff_mode)


# fmt: off
# Below here, fixture lines carry a trailing `leak-guard-allow` marker, which
# the scanner only honors on the SAME line as the hit. `ruff format` wraps
# long calls and moves a trailing comment to the closing bracket, orphaning
# the fixture from its marker, so the formatter stays out of the tests.
class GenericShapes(unittest.TestCase):
    """One positive per shape. A leak class with no fixture is a leak class
    that can be deleted by accident."""

    def test_private_agent_signature_is_caught_and_redacted(self):
        marker = "<!-- fleet:sig v1 host=example-host session=example-session -->"  # leak-guard-allow: fixture
        for text in (marker, f"+{marker}"):
            with self.subTest(text=text):
                out = hits(text, diff_mode=text.startswith("+"))
                self.assertEqual(len(out), 1)
                self.assertIn("private-provenance", out[0])
                self.assertNotIn("example-host", out[0])
                self.assertNotIn("example-session", out[0])

    def test_generic_signature_reference_is_clean(self):
        self.assertEqual(hits("Public bodies may include a generic author signature."), [])
        self.assertEqual(hits("<!-- fleet:sig v1 model=example-model -->"), [])

    def test_tailnet_host(self):
        self.assertIn("tailnet-host", hits("box.ts.example.net")[0])  # leak-guard-allow: fixture

    def test_tailscale_cgnat_ip(self):
        self.assertIn("tailscale-ip", hits("100.101.102.103")[0])  # leak-guard-allow: fixture

    def test_rfc1918_ip(self):
        for ip in ("10.1.2.3", "192.168.4.5", "172.20.0.9"):  # leak-guard-allow: fixture
            with self.subTest(ip=ip):
                self.assertIn("rfc1918-ip", hits(ip)[0])

    def test_public_ip_is_clean(self):
        # 203.0.113.0/24 is RFC 5737 documentation space - what AGENTS.md tells
        # people to use instead. It must never trip the guard.
        self.assertEqual(hits("203.0.113.7"), [])

    def test_server_hostname(self):
        self.assertIn("server-hostname", hits("srv-thing-01")[0])  # leak-guard-allow: fixture

    def test_cluster_node(self):
        self.assertIn("cluster-node", hits("k8s-abc-pool-worker-2")[0])  # leak-guard-allow: fixture

    def test_mac_address(self):
        self.assertIn("mac-address", hits("a1:b2:c3:d4:e5:f6")[0])  # leak-guard-allow: fixture

    def test_a_certificate_fingerprint_is_not_a_mac(self):
        """A SHA-256 fingerprint is public, and holds five MAC shapes in a row."""
        fingerprint = ":".join(f"{n:02x}" for n in range(160, 192))
        for text in (fingerprint, fingerprint.upper(), f"SHA-256 {fingerprint}."):
            self.assertEqual(hits(text), [], text)

    def test_any_other_run_of_bytes_is_still_a_mac(self):
        """Only 32 bytes are a fingerprint: 8 and 20 are hardware addresses too."""
        for count in (6, 7, 8, 20, 31, 33):
            run = ":".join(f"{n:02x}" for n in range(160, 160 + count))
            for text in (run, f"face:{run}", f"mac:{run}", f"{run}: up"):
                self.assertIn("mac-address", "".join(hits(text)), text)

    def test_a_host_under_the_reserved_ending_is_an_example(self):
        for text in (
            "box.ts.example-home.invalid",  # leak-guard-allow: fixture
            "https://box.ts.example-home.invalid:8443/x",  # leak-guard-allow: fixture
            "it is box.ts.example-home.invalid.",  # leak-guard-allow: fixture
        ):
            self.assertEqual(hits(text), [], text)

    def test_the_reserved_ending_must_be_the_end(self):
        for text in (
            "box.ts.example.invalid.com",  # leak-guard-allow: fixture
            "box.ts.example.invalid-net",  # leak-guard-allow: fixture
            "box.ts.example.invalidnet",  # leak-guard-allow: fixture
            "box.ts.example.net",  # leak-guard-allow: fixture
        ):
            self.assertIn("tailnet-host", "".join(hits(text)), text)

    def test_version_string_is_not_a_mac(self):
        self.assertEqual(hits("timings 01:02:03 and 1.2.3"), [])

    def test_longer_dotted_number_run_is_not_an_ip(self):
        # An SVG path or a version string holds runs of dotted numbers; four
        # octets taken from the middle of a longer run are not an address.
        # Found by the first full-tree sweep (an inline SVG logo).
        self.assertEqual(hits('d="M7.86 10.92.58.11.79-.25"'), [])
        self.assertEqual(hits("v1.10.2.3.4 and 1.100.64.1.1"), [])

    def test_ip_at_end_of_sentence_is_still_caught(self):
        self.assertIn("rfc1918-ip", hits("the host was 10.1.2.3.")[0])  # leak-guard-allow: fixture


class ExampleAddresses(unittest.TestCase):
    """A repo's own list of made-up addresses, each named in full."""

    LISTED = "10.1.2.3\n10.0.0.0/8\n100.64.7.9\n00:00:00:00:00:01\n"  # leak-guard-allow: fixture

    def found(self, text: str) -> str:
        rules = build_patterns(examples=parse_example_addresses(self.LISTED))
        return "".join(hits(text, rules=rules))

    def test_a_listed_address_is_no_finding(self):
        for text in (
            "10.1.2.3", "http://10.1.2.3:8787/x", "10.1.2.3:80", "it was 10.1.2.3.",  # leak-guard-allow: fixture
            "10.0.0.0/8", "100.64.7.9,10.1.2.3", "00:00:00:00:00:01",  # leak-guard-allow: fixture
        ):
            self.assertEqual(self.found(text), "", text)

    def test_an_address_beside_a_listed_one_is_found(self):
        for text in ("10.1.2.3,10.1.2.4", "10.1.2.4 10.1.2.3"):  # leak-guard-allow: fixture
            self.assertIn("rfc1918-ip", self.found(text), text)
        self.assertIn("tailscale-ip", self.found("100.64.7.9 100.64.7.8"))  # leak-guard-allow: fixture
        self.assertIn("mac-address", self.found("00:00:00:00:00:01 a1:b2:c3:d4:e5:f6"))  # leak-guard-allow: fixture

    def test_only_the_exact_address_is_allowed(self):
        """No longer number, no other mask, and no host of a listed network."""
        for text in ("10.1.2.30", "110.1.2.3 10.1.2.33", "10.1.2.3/24", "10.0.0.0",  # leak-guard-allow: fixture
                     "10.0.0.0/24", "10.0.0.0/80", "10.9.9.9"):  # leak-guard-allow: fixture
            self.assertIn("rfc1918-ip", self.found(text), text)
        self.assertIn("mac-address", self.found("00:00:00:00:00:01:02:03"))  # leak-guard-allow: fixture

    def test_the_list_opens_no_other_rule(self):
        self.assertIn("tailnet-host", self.found("box.ts.example.net 10.1.2.3"))  # leak-guard-allow: fixture

    def test_blank_lines_and_comments_are_dropped(self):
        raw = "# made up\n\n10.1.2.3  # the router\n10.1.2.3\n"  # leak-guard-allow: fixture
        self.assertEqual(parse_example_addresses(raw), ["10.1.2.3"])  # leak-guard-allow: fixture

    def test_an_entry_that_is_no_single_address_is_refused(self):
        for entry in ("10.1.2", "10.1.2.*", "10.1.2.0-9", "10.1.2.300", "10.1.2.3/40",  # leak-guard-allow: fixture
                      "203.0.113.7", "a name", "10.1.2.3 10.1.2.4", ".*", "00:00:00:00:01"):  # leak-guard-allow: fixture
            with self.assertRaises(ValueError, msg=entry) as caught:
                parse_example_addresses(f"\n{entry}\n")
            self.assertEqual(str(caught.exception), "line 2")

    def test_the_command_reads_the_list_and_names_its_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            listed, text = Path(tmp, "list"), Path(tmp, "text.md")
            listed.write_text("10.1.2.3\n")  # leak-guard-allow: fixture
            text.write_text("10.1.2.3\n")  # leak-guard-allow: fixture
            command = [sys.executable, "-B", str(SCRIPT), "--text-file", str(text)]

            def run(*more: str) -> subprocess.CompletedProcess:
                return subprocess.run([*command, *more], capture_output=True, text=True)

            self.assertEqual(run().returncode, 1)
            out = run("--example-addresses", str(listed))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("1 example addresses allowed", out.stdout)
            listed.write_text("10.1.2.*\n")
            broken = run("--example-addresses", str(listed))
            self.assertEqual(broken.returncode, 2)
            self.assertIn("line 1", broken.stderr)
            self.assertNotIn("10.1.2", broken.stderr)
            self.assertEqual(run("--example-addresses", str(Path(tmp, "none"))).returncode, 2)


class StrayMention(unittest.TestCase):
    """A mention notifies and subscribes a real user; it cannot be undone."""

    def test_bare_mention_is_caught(self):
        self.assertIn("stray-mention", hits("@grug re-review")[0])  # leak-guard-allow: fixture

    def test_mention_mid_sentence_is_caught(self):
        self.assertIn("stray-mention", hits("thanks @grug, looks good")[0])  # leak-guard-allow: fixture

    def test_backticked_handle_is_clean(self):
        self.assertEqual(hits("never write `@grug` on GitHub"), [])

    def test_slash_command_and_bot_name_are_clean(self):
        self.assertEqual(hits("/grug improve, or ask grug-tribe[bot]"), [])

    def test_email_and_decorator_are_clean(self):
        for text in ("mail grug@example.com", "@grug_command", "@grug.register"):
            with self.subTest(text=text):
                self.assertEqual(hits(text), [])


class LocalUserPaths(unittest.TestCase):
    """AGENTS.md forbids a path that reveals a real local username. The runner
    and container accounts must stay clean or every Actions log line is a hit."""

    def test_macos_home_is_caught(self):
        self.assertIn("local-user-path", hits("/Users/somebody/dev/x")[0])  # leak-guard-allow: fixture

    def test_linux_home_is_caught(self):
        self.assertIn("local-user-path", hits("/home/somebody/dev/x")[0])  # leak-guard-allow: fixture

    def test_windows_home_is_caught(self):
        self.assertIn("local-user-path", hits(r"C:\Users\somebody\dev")[0])  # leak-guard-allow: fixture

    def test_ci_runner_home_is_clean(self):
        self.assertEqual(hits("/home/runner/work/repo/repo"), [])

    def test_url_path_is_not_a_home_directory(self):
        # github.com/users/<org>/projects is a web page. Found by the first
        # full-tree sweep.
        self.assertEqual(hits("https://github.com/users/someorg/projects/1"), [])

    def test_home_path_after_a_quote_or_colon_is_caught(self):
        for text in ('"/Users/somebody/x"', "PATH=/bin:/home/somebody/bin"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertIn("local-user-path", hits(text)[0])

    def test_container_and_placeholder_accounts_are_clean(self):
        for p in ("/home/root/x", "/home/node/app", "/Users/you/dev", "/home/appuser/x"):
            with self.subTest(path=p):
                self.assertEqual(hits(p), [])


class CrossRepoRefs(unittest.TestCase):
    """The rule that is parameterized per consuming repo. Measured against this
    repo's full history before shipping: the only hits were its OWN name and
    deliberate refs to the private tracker."""

    def test_own_repo_bare_ref_is_clean(self):
        self.assertEqual(hits("fixed in infra-public#46"), [])

    def test_own_repo_qualified_ref_is_clean(self):
        self.assertEqual(hits("fixed in quadseven/infra-public#46"), [])

    def test_other_repo_bare_ref_is_caught(self):
        self.assertIn("private-issue-ref", hits("see someplace#12")[0])  # leak-guard-allow: fixture

    def test_other_repo_qualified_ref_is_caught(self):
        # grug's original missed this form entirely: the lookbehind that stops
        # the repo half of a qualified ref matching on its own also
        # let the whole qualified ref sail through - the form that names
        # the owner too.
        self.assertIn("private-issue-ref", hits("see someone/someplace#12")[0])  # leak-guard-allow: fixture

    def test_upper_lower_and_mixed_case_repo_refs_are_all_caught(self):
        # No case-based exemption: an upper-case private repo name is still a
        # private repo name. A key prefix that reads like a ref (a sort key) is
        # exempted per caller with --allow-repo-ref, deliberately and visibly.
        for text in ("see someplace#12", "see SomePlace#12", "see PRIVATE#123",  # leak-guard-allow: fixture
                     "see OWNER/PRIVATE#123"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertIn("private-issue-ref", hits(text)[0])

    def test_key_prefix_is_exempt_only_when_allow_listed(self):
        rules = build_patterns(["infra-public", "USER"])
        self.assertEqual(hits("pk USER#100", rules=rules), [])  # leak-guard-allow: fixture
        self.assertIn("private-issue-ref", hits("pk USER#100")[0])  # leak-guard-allow: fixture

    def test_qualified_allow_entry_exempts_exactly_that_repo(self):
        # OWNER/NAME exempts that repo in both forms, and nothing that only
        # starts with its name or carries it under another owner: a private
        # `<name>-...` repo can sit beside a public one.
        rules = build_patterns(["acme/widget"])
        for text in ("see acme/widget#5", "see widget#5", "see ACME/Widget#5"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertEqual(hits(text, rules=rules), [])
        for text in ("see widget-api#5", "see other/widget#5",  # leak-guard-allow: fixture
                     "see acme/widget-api#5", "see someplace#12"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertIn("private-issue-ref", hits(text, rules=rules)[0])

    def test_bare_allow_entry_exempts_only_the_bare_ref(self):
        rules = build_patterns(["widget"])
        for text in ("see widget#5", "see Widget#5"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertEqual(hits(text, rules=rules), [])
        for text in ("see widget-api#5", "see other/widget#5",  # leak-guard-allow: fixture
                     "see someplace#12"):  # leak-guard-allow: fixture
            with self.subTest(text=text):
                self.assertIn("private-issue-ref", hits(text, rules=rules)[0])

    def test_bare_issue_number_is_clean(self):
        self.assertEqual(hits("closes #123"), [])

    def test_hyphenated_word_before_own_issue_is_clean(self):
        # "Post-#77" is a word followed by this repo's issue, not a repo ref.
        self.assertEqual(hits("Post-#77 cleanup and pre-#354 review"), [])

    def test_issue_url_is_clean(self):
        self.assertEqual(hits("https://github.com/quadseven/infra-public/issues/1"), [])

    def test_no_allow_list_still_builds_a_valid_pattern(self):
        # An empty allow-list must not produce an empty or always-matching
        # regex; it just means nothing is exempt.
        rules = build_patterns([])
        self.assertIn("private-issue-ref", hits("infra-public#46", rules=rules)[0])
        self.assertEqual(hits("closes #7", rules=rules), [])

    def test_allow_list_is_regex_escaped(self):
        # A repo name is spliced into a regex; a dot in it must stay literal.
        pattern = repo_ref_pattern(["my.repo"])
        self.assertIn(r"my\.repo", pattern)


class RepoUrls(unittest.TestCase):
    """The URL form of the cross-repo leak: a link into another repo of this
    org. The `owner/repo#<n>` shorthand was already covered; a bare link to
    the same ticket slipped past every pattern until 2026-12-13."""

    def test_own_repo_url_is_clean(self):
        self.assertEqual(hits("https://github.com/quadseven/infra-public/issues/1"), [])

    def test_own_repo_url_at_sentence_end_is_clean(self):
        # A sentence period ends the name: the exemption boundary includes it.
        self.assertEqual(hits("Cloned from https://github.com/quadseven/infra-public."), [])

    def test_own_repo_clone_url_with_git_suffix_is_clean(self):
        self.assertEqual(hits("git clone https://github.com/quadseven/infra-public.git"), [])

    def test_markdown_link_to_allowed_repo_is_clean(self):
        # A markdown link closes with `)` right after the name; that closer
        # ends the name for the exemption, same as a sentence period.
        self.assertEqual(hits("[Grug](https://github.com/quadseven/infra-public)"), [])
        self.assertEqual(hits("[Docs](https://github.com/quadseven/infra-public/issues/1)"), [])

    def test_markdown_link_to_other_repo_is_caught(self):
        self.assertIn(
            "private-repo-url",
            hits("[Docs](https://github.com/quadseven/someplace/pull/5)")[0],  # leak-guard-allow: fixture
        )

    def test_parenthesised_allowed_repo_url_is_clean(self):
        self.assertEqual(hits("(https://github.com/quadseven/infra-public)"), [])

    def test_angle_autolink_allowed_repo_url_is_clean(self):
        self.assertEqual(hits("<https://github.com/quadseven/infra-public>"), [])

    def test_closers_never_swallow_a_longer_private_name(self):
        # `infra-public` still fires when only `infra` is allowed, even when
        # a markdown closer follows the longer name.
        rules = build_patterns(["quadseven/infra"])
        self.assertIn(
            "private-repo-url",
            hits("[Docs](https://github.com/quadseven/infra-public)", rules=rules)[0],  # leak-guard-allow: fixture
        )

    def test_quoted_allowed_repo_url_is_clean(self):
        # Code embeds URLs in string literals; a quote ends the repo name for
        # the exemption, same as a markdown closer, because a quote is never
        # part of a repo name.
        self.assertEqual(hits('referer = "https://github.com/quadseven/infra-public"'), [])
        self.assertEqual(hits("clone 'https://github.com/quadseven/infra-public.git'"), [])

    def test_prose_space_after_allowed_repo_url_is_clean(self):
        # Prose and shell commands write a URL bare in the middle of a line;
        # the whitespace after the name ends the name for the exemption.
        self.assertEqual(hits("see https://github.com/quadseven/infra-public for details"), [])
        self.assertEqual(hits("git clone https://github.com/quadseven/infra-public && cd repo"), [])

    def test_space_after_other_repo_url_is_caught(self):
        self.assertIn(
            "private-repo-url",
            hits("see https://github.com/quadseven/someplace for details")[0],  # leak-guard-allow: fixture
        )

    def test_quote_never_swallows_a_longer_private_name(self):
        # `infra-public` still fires when only `infra` is allowed, even when
        # a string-literal quote follows the longer name.
        rules = build_patterns(["quadseven/infra"])
        self.assertIn(
            "private-repo-url",
            hits('x = "https://github.com/quadseven/infra-public"', rules=rules)[0],  # leak-guard-allow: fixture
        )

    def test_other_repo_url_is_caught(self):
        self.assertIn(
            "private-repo-url",
            hits("answer at https://github.com/quadseven/someplace/pull/5")[0],  # leak-guard-allow: fixture
        )

    def test_other_repo_bare_url_is_caught(self):
        self.assertIn(
            "private-repo-url",
            hits("see https://github.com/quadseven/someplace")[0],  # leak-guard-allow: fixture
        )

    def test_url_with_comment_anchor_is_caught(self):
        self.assertIn(
            "private-repo-url",
            hits("evidence: https://github.com/quadseven/someplace/pull/5#issuecomment-1")[0],  # leak-guard-allow: fixture
        )

    def test_other_owner_url_is_clean(self):
        # Only this org's owner is polled; links into other people's repos
        # are ordinary public context.
        self.assertEqual(hits("upstream: https://github.com/someone/someplace/pull/5"), [])

    def test_exemption_reaches_the_separator(self):
        # An exemption for one name must not swallow a longer name that
        # starts with it.
        rules = build_patterns(["quadseven/infra-public"])
        self.assertIn(
            "private-repo-url",
            hits("https://github.com/quadseven/infra-public-extra/pull/1", rules=rules)[0],  # leak-guard-allow: fixture
        )

    def test_bare_allow_entry_exempts_the_org_url(self):
        rules = build_patterns(["infra-public"])
        self.assertEqual(hits("https://github.com/quadseven/infra-public/pull/1", rules=rules), [])
        self.assertIn(
            "private-repo-url",
            hits("https://github.com/quadseven/someplace/pull/1", rules=rules)[0],  # leak-guard-allow: fixture
        )

    def test_case_is_never_an_exemption(self):
        rules = build_patterns(["quadseven/infra-public"])
        self.assertIn(
            "private-repo-url",
            hits("HTTPS://GITHUB.COM/QUADSEVEN/SOMEPLACE/pull/1", rules=rules)[0],  # leak-guard-allow: fixture
        )
        self.assertEqual(hits("https://github.com/quadseven/Infra-Public/issues/2", rules=rules), [])

    def test_pattern_escapes_dots_in_allow_entries(self):
        pattern = repo_url_pattern(["my.repo"])
        self.assertIn(r"my\.repo", pattern)


class DiffSemantics(unittest.TestCase):
    def test_removed_line_is_never_blocked(self):
        # A `-` line is someone SCRUBBING a leak. Blocking it would make the
        # guard forbid its own remedy.
        self.assertEqual(hits("-old 10.1.2.3 here", diff_mode=True), [])  # leak-guard-allow: fixture

    def test_added_line_is_blocked(self):
        self.assertIn("rfc1918-ip", hits("+new 10.1.2.3 here", diff_mode=True)[0])  # leak-guard-allow: fixture

    def test_diff_file_headers_are_skipped(self):
        text = "--- a/10.1.2.3.txt\n+++ b/10.1.2.3.txt\n"  # leak-guard-allow: fixture
        self.assertEqual(hits(text, diff_mode=True), [])

    def test_renaming_a_leaking_file_name_away_is_not_blocked(self):
        # A rename's old name appears in `diff --git a/<old> b/<new>` and
        # `rename from <old>`. Renaming a file whose name leaked is a scrub.
        text = ("diff --git a/srv-thing-01.md b/notes.md\n"  # leak-guard-allow: fixture
                "similarity index 90%\n"
                "rename from srv-thing-01.md\n"  # leak-guard-allow: fixture
                "rename to notes.md\n")
        self.assertEqual(hits(text, diff_mode=True), [])

    def test_renaming_to_a_leaking_file_name_is_blocked(self):
        text = ("diff --git a/notes.md b/srv-thing-01.md\n"  # leak-guard-allow: fixture
                "rename from notes.md\n"
                "rename to srv-thing-01.md\n")  # leak-guard-allow: fixture
        found = hits(text, diff_mode=True)
        self.assertEqual(len(found), 2, found)
        self.assertTrue(all("server-hostname" in h for h in found))

    def test_hunk_header_with_private_ip_is_skipped(self):
        # Hunk headers in diff mode carry line numbers and pre-image context,
        # never added content. If a removed line had a leak, the hunk header
        # repeats it. The leak is already gone; the header must not block the scrub.
        clean = "@@ -153 +153 @@ OLLAMA_URL = http://192.168.4.5:11434\n+new clean line\n"  # leak-guard-allow: fixture
        self.assertEqual(hits(clean, diff_mode=True), [])
        leaking = "@@ -153 +153 @@ OLLAMA_URL = http://192.168.4.5:11434\n+OLLAMA_URL = http://192.168.4.5:11434\n"  # leak-guard-allow: fixture
        found = hits(leaking, diff_mode=True)
        self.assertEqual(len(found), 1)
        self.assertIn("rfc1918-ip", found[0])

    def test_hunk_header_repeats_removed_leak_then_clean_plus_line_no_hit(self):
        # Two consecutive removals cause the second hunk header to repeat the
        # first removed line. The scrub itself must not trip the guard.
        text = ("@@ -10,7 +10,6 @@\n"
                "-the old host was 10.1.2.3 here\n"  # leak-guard-allow: fixture
                "-another removed line\n"
                "+completely clean addition\n")
        self.assertEqual(hits(text, diff_mode=True), [])

    def test_unchanged_context_line_is_not_scanned(self):
        # A saved `gh pr diff` carries unchanged context around each hunk. It
        # repeats what the base already holds, so it must not block the PR;
        # the added line beside it is still scanned.
        text = ("@@ -10,3 +10,4 @@\n"
                " the old host was 10.1.2.3 here\n"  # leak-guard-allow: fixture
                "+completely clean addition\n")
        self.assertEqual(hits(text, diff_mode=True), [])
        leaking = text + "+the new host is 10.1.2.4\n"  # leak-guard-allow: fixture
        found = hits(leaking, diff_mode=True)
        self.assertEqual(len(found), 1, found)
        self.assertIn("t:12  [", found[0])  # its line in the new version

    def test_markdown_bullet_is_scanned_in_text_mode(self):
        # The same leading `-` that means "removal" in a diff means "bullet" in
        # a PR body, and most of the leaks this guard exists for were prose.
        self.assertIn("rfc1918-ip", hits("- the host at 10.1.2.3", diff_mode=False)[0])  # leak-guard-allow: fixture

    def test_allow_marker_exempts_a_line(self):
        self.assertEqual(hits("10.1.2.3  # leak-guard-allow: documented example"), [])


    def test_control_char_continuations_of_a_removed_line_are_not_scanned(self):
        # str.splitlines() splits at \v \f \x1c \x1d \x1e \x85 \u2028
        # \u2029 and \r, which a `--text` diff of a deleted binary file
        # carries in bulk. Each split would cut the `-` prefix off a
        # continuation and scan raw bytes as added content. Diff mode splits
        # on \n only - the one boundary git prefixes lines at.
        for ch in ("\x0b", "\x0c", "\x1c", "\x1e", "\x85", "\u2028", "\r"):
            with self.subTest(char=hex(ord(ch))):
                line = "-removed\x01" + ch + "junk someplace#12"  # leak-guard-allow: fixture
                self.assertEqual(hits(line, diff_mode=True), [])
                self.assertIn(
                    "private-issue-ref",
                    hits(line.replace("-", "+", 1), diff_mode=True)[0],  # leak-guard-allow: fixture
                )

    def test_saved_diff_file_keeps_carriage_returns_raw(self):
        # `gh pr diff` output saved to a file: a text-mode read would
        # translate a lone \r into a line break git never emitted.
        with tempfile.TemporaryDirectory() as tmp:
            diff = Path(tmp) / "saved.diff"
            diff.write_bytes(b"-\x89PNG\rX someplace#12\n"  # leak-guard-allow: fixture
                             b"+a genuinely new 10.1.2.3 line\n")  # leak-guard-allow: fixture
            # The raw-\r removal line is skipped whole; the `+` line after it
            # is still scanned, so exactly one hit, on the second line.
            found = hits(diff.read_bytes().decode("utf-8", "replace"), diff_mode=True)
            self.assertEqual(len(found), 1, found)
            self.assertIn("rfc1918-ip", found[0])
            self.assertIn(":2", found[0])


class BinaryDeletion(unittest.TestCase):
    """End-to-end: a commit that DELETES a binary file, through the real CLI.

    git prefixes a `-` at every \n of the `--text` diff; the bytes between
    are not text. Before the fix, a stray control byte turned one
    `-`-prefixed line into a prefix-less continuation that got scanned as
    added content, and a caller pruning unused images got 1,114 false
    positives - its leak-scan check red through no fault of the PR.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls._tmp.name)
        cls._git("init", "-q", "-b", "main")
        # The blob is in the BASE commit: an ADDITION of binary content is
        # scanned as content by design (its `+` lines keep their prefix), so
        # adding it inside the range would rightly flag the shapes inside.
        # Only the deletion is the bug under test.
        (cls.repo / "clean.md").write_text("start\n")
        (cls.repo / "art.bin").write_bytes(
            # A lone \r (universal-newline translation), \x0b \x0c \x85
            # (str.splitlines extras), and two repo-ref shapes on the
            # continuations a naive line split would create.
            b"\x89PNG\r\n\x1a\n"
            b"junk\x0bsomeplace#12\x0cjunk\rX other-place#7\x85junk\x0cmore\x0c\n"  # leak-guard-allow: fixture
        )
        cls._git("add", "-A")
        cls._git("commit", "-q", "-m", "base")
        cls.base = cls._git("rev-parse", "HEAD").strip()
        cls._git("rm", "-q", "art.bin")
        (cls.repo / "clean.md").write_text("start\nstill clean\n")
        cls._git("add", "-A")
        cls._git("commit", "-q", "-m", "remove art")
        cls.head = cls._git("rev-parse", "HEAD").strip()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def _git(cls, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
        return subprocess.run(["git", "-C", str(cls.repo), *args], check=True,
                              capture_output=True, text=True, env=env).stdout

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *args],
                              cwd=self.repo, capture_output=True, text=True)

    def test_deleting_a_binary_file_is_clean(self):
        out = self._cli("--diff", f"{self.base}...{self.head}")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("clean", out.stdout)

    def test_the_same_range_still_catches_a_real_addition(self):
        # Proves the clean above is the binary being skipped, not the range:
        # one added leaking line in the same commit flips the exit to 1.
        (self.repo / "notes.md").write_text("added 10.9.8.7 here\n")  # leak-guard-allow: fixture
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "leak")
        head2 = self._git("rev-parse", "HEAD").strip()
        out = self._cli("--diff", f"{self.base}...{head2}")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("rfc1918-ip", out.stderr)

    def test_saved_diff_of_the_deletion_is_clean(self):
        saved = self.repo.parent / "saved.diff"
        raw = subprocess.run(
            ["git", "-C", str(self.repo), "diff", "-U0", "--text", "--no-textconv",
             "--no-ext-diff", f"{self.base}...{self.head}"],
            capture_output=True, check=True).stdout
        saved.write_bytes(raw)
        out = self._cli("--diff-file", str(saved))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


class SsmDenyList(unittest.TestCase):
    """Layer 2. Every failure here is fatal by design: a deny-list that does not
    arrive is not 'no extra terms', it is a guard running with the half that
    matches PEOPLE switched off - which is how a personal name sat in a guarded
    repo through two audits that both certified it clean."""

    def _run(self, returncode: int, stdout: str, stderr: str = ""):
        completed = subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr)
        with mock.patch("check_private_leaks.subprocess.run", return_value=completed):
            return load_ssm_deny_list("/some/param")

    def test_terms_become_rules(self):
        rules = self._run(0, "alpha\nbeta\n")
        self.assertEqual(len(rules), 2)
        self.assertIn("deny-list", scan("the alpha thing", rules, label="t")[0])

    def test_one_term_per_line_keeps_a_phrase_whole(self):
        # A full name is ONE term. Whitespace splitting would make each word
        # its own rule, so the second word alone would fire on prose.
        rules = self._run(0, "ada lovelace\n")
        self.assertEqual(len(rules), 1)
        self.assertEqual(scan("lovelace alone", rules, label="t"), [])
        self.assertEqual(len(scan("met Ada Lovelace", rules, label="t")), 1)

    def test_comments_and_blanks_are_not_terms(self):
        # The real deny-list documents itself with `#` lines. Read as terms,
        # every word of a comment would fire on ordinary prose.
        raw = "# operator identity: first name, surname\n\n  alpha  \n# x\n"
        self.assertEqual(parse_deny_list(raw), ["alpha"])

    def test_duplicates_collapse_case_insensitively(self):
        self.assertEqual(parse_deny_list("Alpha\nalpha\nALPHA\n"), ["Alpha"])

    def test_comment_only_parameter_is_fatal(self):
        # Present but with no active term is the same inert layer as empty.
        with self.assertRaises(SystemExit) as cm:
            self._run(0, "# nothing here yet\n")
        self.assertEqual(cm.exception.code, 2)

    def test_missing_aws_cli_is_fatal_not_a_finding(self):
        # Exit 1 means "found a leak" and warn mode softens it to green; a
        # scanner that could not even start must exit 2.
        with mock.patch("check_private_leaks.subprocess.run",
                        side_effect=FileNotFoundError("aws")):
            with self.assertRaises(SystemExit) as cm:
                load_ssm_deny_list("/some/param")
        self.assertEqual(cm.exception.code, 2)


    def test_aws_failure_is_fatal(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(255, "", "AccessDenied")
        self.assertEqual(cm.exception.code, 2)

    def test_empty_parameter_is_fatal(self):
        # A wiped or typo'd parameter must not read as "nothing to deny".
        with self.assertRaises(SystemExit) as cm:
            self._run(0, "\n")
        self.assertEqual(cm.exception.code, 2)


    def test_undecodable_cli_output_is_fatal_not_a_finding(self):
        err = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with mock.patch("check_private_leaks.subprocess.run", side_effect=err):
            with self.assertRaises(SystemExit) as cm:
                load_ssm_deny_list("/some/param")
        self.assertEqual(cm.exception.code, 2)


class DenyRuleAnchoring(unittest.TestCase):
    def test_short_name_does_not_fire_inside_a_word(self):
        self.assertIsNone(deny_rule("ada").search("flights to canada"))

    def test_short_name_fires_as_a_word(self):
        self.assertIsNotNone(deny_rule("ada").search("thanks, Ada."))

    def test_path_prefix_matches_mid_path(self):
        # Edge is `/`, so no boundary is added on that side.
        self.assertIsNotNone(deny_rule("/home/ada").search("x=/home/ada/src"))  # leak-guard-allow: fixture

    def test_domain_suffix_matches_mid_hostname(self):
        self.assertIsNotNone(deny_rule(".example.net").search("h1.example.net"))

    def test_term_is_regex_escaped(self):
        self.assertIsNone(deny_rule("a.b").search("axb"))


class NothingIsEchoed(unittest.TestCase):
    """Findings print to a public log, which keeps what an edit takes out of the
    text. So a hit is a place and a rule, never the match nor its length."""

    ADDED = (
        "diff --git a/docs/a.md b/docs/a.md\n--- a/docs/a.md\n+++ b/docs/a.md\n"
        "@@ -4,0 +5,2 @@\n+fine\n+at 10.1.2.3\n"  # leak-guard-allow: fixture
        "@@ -9 +11 @@ ctx\n-old\n+at 10.1.2.4\n"  # leak-guard-allow: fixture
    )

    def test_a_listed_term_and_a_shape_are_named_by_rule_only(self):
        rules = RULES + [("deny-list", deny_rule("zyxwv"), "denied")]
        self.assertEqual(
            scan("x\nhello zyxwv at 10.1.2.3", rules, label="t"),  # leak-guard-allow: fixture
            ["  t:2  [rfc1918-ip] - a private-range IP address", "  t:2  [deny-list] - denied"],
        )

    def test_a_rule_that_hits_twice_on_a_line_is_named_once(self):
        rules = [("deny-list", deny_rule(t), "denied") for t in ("zyxwv", "vwxyz")]
        self.assertEqual(scan("zyxwv vwxyz zyxwv", rules, label="t"), ["  t:1  [deny-list] - denied"])

    def test_a_diff_hit_names_the_file_and_its_new_line(self):
        found = hits(self.ADDED, diff_mode=True)
        self.assertEqual([h.split("  [")[0] for h in found], ["  t docs/a.md:6", "  t docs/a.md:11"])

    def test_context_lines_count_toward_the_line_number(self):
        text = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,3 @@\n one\n two\n+at 10.1.2.3\n"  # leak-guard-allow: fixture
        self.assertEqual(hits(text, diff_mode=True)[0].split("  [")[0], "  t x:3")

    def test_a_file_name_that_is_a_hit_is_not_the_place_of_another(self):
        name = "srv" + "-thing-01"
        found = hits(self.ADDED.replace("docs/a.md", f"docs/{name}.md"), diff_mode=True)
        self.assertEqual(len(found), 3)
        for hit in found:
            self.assertNotIn(name, hit)

    def test_an_added_line_that_looks_like_a_file_header_is_scanned(self):
        text = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1 @@\n+++ at 10.1.2.3\n"  # leak-guard-allow: fixture
        self.assertEqual(len(hits(text, diff_mode=True)), 1)


class CliAgainstRealGit(unittest.TestCase):
    """End-to-end through the real CLI and a real git repo. The exit codes are a
    contract the reusable workflow depends on (0 clean / 1 findings / 2 could
    not scan), so they are asserted here rather than assumed."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.repo = Path(cls._tmp.name)
        cls._git("init", "-q", "-b", "main")
        (cls.repo / "clean.md").write_text("nothing to see here\n")
        cls._git("add", "-A")
        cls._git("commit", "-q", "-m", "base")
        cls.base = cls._git("rev-parse", "HEAD").strip()
        # A seeded leak, exactly as a careless PR would introduce it.
        (cls.repo / "notes.md").write_text("the box at 10.9.8.7 needs a restart\n")  # leak-guard-allow: fixture
        cls._git("add", "-A")
        cls._git("commit", "-q", "-m", "seeded")
        cls.head = cls._git("rev-parse", "HEAD").strip()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def _git(cls, *args: str) -> str:
        env = {**os.environ, **GIT_ENV}
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(cls.repo), *args],
                              check=True, capture_output=True, text=True, env=env).stdout

    def _cli(self, *args: str, repo_env: str = "") -> subprocess.CompletedProcess[str]:
        return _run_in_process(list(args), cwd=self.repo, env=_scan_env(repo_env))

    def test_cli_subprocess_smoke(self):
        out = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--diff", f"{self.base}...{self.head}"],
            cwd=self.repo, capture_output=True, text=True, env=_scan_env(""),
        )
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("notes.md:1  [rfc1918-ip]", out.stderr)

    def test_seeded_leak_exits_1(self):
        out = self._cli("--diff", f"{self.base}...{self.head}")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("notes.md:1  [rfc1918-ip]", out.stderr)
        self.assertNotIn("10.9.8.7", out.stdout + out.stderr)  # leak-guard-allow: fixture

    def test_clean_range_exits_0(self):
        out = self._cli("--diff", f"{self.base}...{self.base}")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("clean", out.stdout)

    def test_unresolvable_range_exits_2_not_0(self):
        # THE failure mode this guard exists to avoid: `git diff` on a range
        # whose refs were never fetched returns nothing, and a scanner that
        # ignores the exit code reports "clean" on a diff it never read.
        out = self._cli("--diff", "deadbeef...cafed00d")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("FATAL", out.stderr)

    def test_empty_diff_with_require_changes_exits_2(self):
        out = self._cli("--diff", f"{self.base}...{self.base}", "--require-changes")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("empty", out.stderr)

    def test_empty_diff_without_require_changes_is_clean(self):
        out = self._cli("--diff", f"{self.base}...{self.base}")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_missing_text_file_exits_2(self):
        out = self._cli("--text-file", str(self.repo / "does-not-exist.md"))
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_text_file_with_leak_exits_1(self):
        body = self.repo / "body.md"
        body.write_text("- deploy touched 192.168.7.7 tonight\n")  # leak-guard-allow: fixture
        out = self._cli("--text-file", str(body))
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("body.md:1  [rfc1918-ip]", out.stderr)
        self.assertNotIn("192.168.7.7", out.stdout + out.stderr)  # leak-guard-allow: fixture

    def test_own_repo_ref_needs_the_flag(self):
        body = self.repo / "ref.md"
        body.write_text("closes infra-public#46\n")
        self.assertEqual(self._cli("--text-file", str(body)).returncode, 1)
        self.assertEqual(
            self._cli("--text-file", str(body),
                      "--allow-repo-ref", "infra-public").returncode, 0)

    def test_the_actions_repository_is_its_own_repo_in_both_forms(self):
        # A caller pinned to a reusable that passed only the bare name had
        # every owner-qualified ref to itself flagged once a bare name stopped
        # covering them (2026-10-20). Actions names the caller's repo in
        # GITHUB_REPOSITORY, which no pull request can set.
        body = self.repo / "ref.md"
        body.write_text("Refs my-org/infra-public#46\n")  # leak-guard-allow: fixture
        self.assertEqual(self._cli("--text-file", str(body), "--allow-repo-ref", "infra-public").returncode, 1)
        self.assertEqual(self._cli("--text-file", str(body), "--allow-repo-ref", "infra-public",
                                   repo_env="my-org/infra-public").returncode, 0)
        self.assertEqual(self._cli("--text-file", str(body), repo_env="my-org/infra-public").returncode, 0)

    def test_the_actions_repository_exempts_no_other_owner_or_longer_name(self):
        for ref in ("other/infra-public#46", "my-org/infra-public-xy#46", "infra-public-xy#46"):  # leak-guard-allow: fixture
            with self.subTest(ref=ref):
                body = self.repo / "ref.md"
                body.write_text(f"Refs {ref}\n")
                self.assertEqual(self._cli("--text-file", str(body),
                                           repo_env="my-org/infra-public").returncode, 1)

    def test_a_malformed_actions_repository_exempts_nothing(self):
        body = self.repo / "ref.md"
        body.write_text("Refs infra-public#46\n")
        for value in ("infra-public", "a/b/c", "my-org/(.*)"):
            with self.subTest(value=value):
                self.assertEqual(self._cli("--text-file", str(body), repo_env=value).returncode, 1)

    def test_no_source_argument_is_a_usage_error(self):
        self.assertEqual(self._cli().returncode, 2)



GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _run_in_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    out, err = io.StringIO(), io.StringIO()
    old_cwd = os.getcwd()
    old_env = os.environ.copy()
    old_stdin = sys.stdin
    try:
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(env)
        if stdin_text is not None:
            sys.stdin = io.StringIO(stdin_text)
        # The scanner's file is copied letter for letter into other repositories,
        # so the test sets the arguments and the file stays as it is.
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            mock.patch.object(sys, "argv", [str(SCRIPT), *argv]),
        ):
            try:
                rc = leaks_main()
            except SystemExit as exc:
                code = exc.code
                rc = 0 if code is None else (code if isinstance(code, int) else 1)
    finally:
        sys.stdin = old_stdin
        os.environ.clear()
        os.environ.update(old_env)
        os.chdir(old_cwd)
    return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())


def _scan_env(repo: str) -> dict[str, str]:
    """The test's environment with GITHUB_REPOSITORY set to `repo`, or unset
    when it is empty, so the runner's own value never decides a case."""
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_REPOSITORY"}
    if repo:
        env["GITHUB_REPOSITORY"] = repo
    return env


class TreeMode(unittest.TestCase):
    """--tree: the scheduled sweep of every tracked file. Same exit-code
    contract as the diff and text modes, plus: every hit is redacted, and a
    sweep that listed nothing fails closed."""

    @classmethod
    def setUpClass(cls):
        cls._template_tmp = tempfile.TemporaryDirectory()
        cls._template_repo = Path(cls._template_tmp.name) / "repo"
        cls._template_repo.mkdir()
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-C", str(cls._template_repo), "init", "-q", "-b", "main"],
            check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV},
        )

    @classmethod
    def tearDownClass(cls):
        cls._template_tmp.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        shutil.copytree(self._template_repo, self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        env = {**os.environ, **GIT_ENV}
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(self.repo), *args],
                              check=True, capture_output=True, text=True, env=env).stdout

    def _commit(self, files: dict[str, bytes]) -> None:
        for name, data in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "c")

    def _cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return _run_in_process(["--tree", *args], cwd=cwd or self.repo, env=_scan_env(""))

    def test_clean_tree_exits_0_and_says_what_it_scanned(self):
        self._commit({"a.md": b"nothing here\n", "b/c.py": b"x = 1\n"})
        out = self._cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("2 tracked files", out.stdout)

    def test_existing_leak_exits_1_with_its_match_redacted(self):
        self._commit({"docs/notes.md": b"ok\nthe box at 10.9.8.7 is up\n"})  # leak-guard-allow: fixture
        out = self._cli()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("docs/notes.md:2", out.stderr)
        self.assertIn("rfc1918-ip", out.stderr)
        self.assertNotIn("10.9.8.7", out.stdout + out.stderr)  # leak-guard-allow: fixture

    def test_file_name_is_scanned_too(self):
        self._commit({"srv-thing-01.md": b"clean\n"})  # leak-guard-allow: fixture
        out = self._cli()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("(path)", out.stderr)
        self.assertIn("server-hostname", out.stderr)
        self.assertNotIn("srv-thing-01", out.stderr)  # leak-guard-allow: fixture

    def test_binary_file_is_skipped_and_counted(self):
        self._commit({"img.bin": b"\x00\x01 10.9.8.7", "a.md": b"fine\n"})  # leak-guard-allow: fixture
        out = self._cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1 binary files skipped", out.stdout)

    def test_allow_marker_still_applies(self):
        self._commit({"a.md": b"10.9.8.7 leak-guard-allow: documented\n"})  # leak-guard-allow: fixture
        self.assertEqual(self._cli().returncode, 0)

    def test_deny_list_hit_is_found_and_redacted(self):
        self._commit({"a.md": b"ping zyxwv now\n"})
        completed = subprocess.CompletedProcess([], 0, stdout="zyxwv\n", stderr="")
        # The CLI reads SSM via the aws CLI; exercise the in-process path.
        with mock.patch("check_private_leaks.subprocess.run", return_value=completed):
            deny = load_ssm_deny_list("/x")
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            found, _lines, _bins = scan_tree(["a.md"], RULES + deny)
        finally:
            os.chdir(cwd)
        self.assertEqual(len(found), 1)
        self.assertIn("[deny-list]", found[0])
        self.assertNotIn("zyxwv", found[0])

    def test_outside_a_git_repo_exits_2(self):
        with tempfile.TemporaryDirectory() as bare:
            out = self._cli(cwd=Path(bare))
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("FATAL", out.stderr)

    def test_repo_with_no_tracked_files_exits_2(self):
        out = self._cli()
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("no files", out.stderr)

    def test_tree_is_exclusive_with_other_sources(self):
        self._commit({"a.md": b"x\n"})
        out = self._cli("--text-file", "a.md")
        self.assertEqual(out.returncode, 2)

class ConsumedFilesCarryNoTrackerRef(unittest.TestCase):
    """Other repos call, fetch, sync or copy the files under these roots, so
    a private tracker ref in one of them reaches every public consumer. This
    repo's own leak scan exempts the tracker's bare name (self-leak-scan.yml);
    here the same scanner runs over the files with only this repo allowed."""

    ROOTS = (".github/", "templates/", "examples/")

    def test_no_tracker_ref_in_a_consumed_file(self):
        cwd = os.getcwd()
        os.chdir(REPO_ROOT)
        try:
            paths = [p for p in tree_files() if p.startswith(self.ROOTS)]
            found, _lines, _bins = scan_tree(paths, RULES)
        finally:
            os.chdir(cwd)
        # A renamed root would drop out of the scan and still read as clean.
        for root in self.ROOTS:
            self.assertTrue(any(p.startswith(root) for p in paths), root)
        self.assertEqual(found, [], "\n" + "\n".join(found))


class PersonalData(unittest.TestCase):
    """Synthetic values only. Every fixture address here is invented, so the
    lines carry the marker for the scan of this file, not for any real value."""

    HOUSEHOLD = deny_rules(
        ["pat.synthetic@corp.invalid", "742 Evergreen Terrace"]  # personal-data-allow
    )

    def hits(self, line):
        return scan(line, RULES + self.HOUSEHOLD, label="t")

    def test_household_address_is_refused_and_never_echoed(self):
        hits = self.hits("owner = pat.synthetic@corp.invalid")
        self.assertEqual(len(hits), 1)
        self.assertNotIn("pat.synthetic", hits[0])
        self.assertIn("[personal-deny-list]", hits[0])

    def test_household_street_is_refused(self):
        self.assertEqual(len(self.hits("ship to 742 evergreen terrace")), 1)

    def test_no_marker_exempts_a_household_value(self):
        for marker in (PERSONAL_ALLOW_MARKER, "leak-guard-allow", "check_private_leaks"):
            self.assertEqual(
                len(self.hits(f"pat.synthetic@corp.invalid  # {marker}")), 1, marker
            )

    def test_personal_mail_shape_is_refused_and_never_echoed(self):
        for domain in ("gmail.com", "GMAIL.COM", "googlemail.com", "icloud.com",
                       "yahoo.co.uk", "outlook.com", "proton.me"):
            hits = scan(f"'kim.synthetic@{domain}': 'Kim'", RULES, label="t")
            self.assertEqual(len(hits), 1, domain)
            self.assertNotIn("kim.synthetic", hits[0], domain)

    def test_a_generic_marker_does_not_exempt_a_personal_shape(self):
        line = "kim.synthetic" + "@gmail.com  # leak-guard-allow"
        self.assertEqual(len(scan(line, RULES, label="t")), 1)

    def test_the_personal_marker_exempts_a_personal_shape(self):
        line = "kim.synthetic" + f"@gmail.com  # {PERSONAL_ALLOW_MARKER}"
        self.assertEqual(scan(line, RULES, label="t"), [])

    def test_street_shape_is_refused(self):
        streets = (
            "1600 Fictional Avenue",  # personal-data-allow
            "12 N Oak Hollow Rd",  # personal-data-allow
            "9 Old Mill Lane",  # personal-data-allow
        )
        for street in streets:
            self.assertEqual(len(scan(f"at {street}, town", RULES, label="t")), 1, street)

    def test_ordinal_street_with_a_direction_and_unit_is_refused(self):
        # The shape that slipped through: a house number, a direction, an
        # ordinal street name, a type, a unit, then city, state and ZIP.
        streets = (
            "4821 W 87th Ave Apt 12B",  # personal-data-allow
            "77 NE 3rd St, Unit 4",  # personal-data-allow
            "310 South 1st Street Suite 200",  # personal-data-allow
            "9 22nd Pl #5",  # personal-data-allow
            "15A N. 101st Terrace Ste. 3",  # personal-data-allow
        )
        for street in streets:
            self.assertEqual(len(scan(f"ship to {street}", RULES, label="t")), 1, street)

    def test_city_state_zip_line_is_refused(self):
        for line in (
            "Springfield, OR 97000",  # personal-data-allow
            "Lake Placeholder, WA 98000-1234",  # personal-data-allow
            "New Fakeburg,NY 10000",  # personal-data-allow
        ):
            hits = scan(line, RULES, label="t")
            self.assertEqual(len(hits), 1, line)
            self.assertNotIn(line, hits[0])

    def test_ordinals_and_state_codes_in_prose_are_not_addresses(self):
        for line in (
            "the 3rd St patch landed in 2 days",
            "ran 5 21st century tests",
            "Merged, PR 12345 is green",
            "Step 2, OR 3 if it fails",
            "Seattle, WA is 3 hours away",
            "build 12 1st try",
        ):
            self.assertEqual(scan(line, RULES, label="t"), [], line)

    def test_placeholder_and_bot_addresses_pass(self):
        for line in (
            "a@example.com",
            "b@sub.example.org",
            "12345+agent[bot]@users.noreply.github.com",
            "noreply@gmail.com",
            "no-reply@googlemail.com",
            "mailer-daemon@googlemail.com",
            "git@github.com:owner/name.git",
        ):
            self.assertEqual(scan(line, RULES, label="t"), [], line)

    def test_ordinary_prose_is_not_a_street(self):
        for line in ("took 5 minutes on the way", "line 12 of main.py"):
            self.assertEqual(scan(line, RULES, label="t"), [], line)

    def test_a_scrub_is_never_refused(self):
        diff = "--- a/t\n+++ b/t\n-pat.synthetic@corp.invalid\n"
        self.assertEqual(scan(diff, RULES + self.HOUSEHOLD, label="d", diff_mode=True), [])


class PersonalDataCli(unittest.TestCase):
    """--personal-data, the mode a private repo runs: only personal rules, so
    a private repo's own hosts and names stay legal there."""

    @classmethod
    def setUpClass(cls):
        cls._template_tmp = tempfile.TemporaryDirectory()
        cls._template_repo = Path(cls._template_tmp.name) / "r"
        cls._template_repo.mkdir()
        git_env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "-c", "commit.gpgsign=false", "init", "-q"],
                       cwd=cls._template_repo, env=git_env, check=True)
        (cls._template_repo / "a.txt").write_text("x\n")
        subprocess.run(["git", "-c", "commit.gpgsign=false", "add", "."],
                       cwd=cls._template_repo, env=git_env, check=True)
        subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                       cwd=cls._template_repo, env=git_env, check=True)
        cls._template_bin = Path(cls._template_tmp.name) / "bin"
        cls._template_bin.mkdir()
        fake = cls._template_bin / "aws"
        fake.write_text(
            "#!/bin/sh\n"
            "printf 'Fakeproduct\\npat.synthetic@corp.invalid\\n"
            "742 Evergreen Terrace\\n"  # personal-data-allow
            "lee.synthetic" "@gmail.com\\n'\n"
        )
        fake.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls._template_tmp.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "r"
        shutil.copytree(self._template_repo, self.repo)
        bindir = Path(self.tmp.name) / "bin"
        shutil.copytree(self._template_bin, bindir)
        self.env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        self.env.pop("GITHUB_REPOSITORY", None)

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, env={**os.environ, **GIT_ENV}, check=True,
        )

    def _invoke(self, *args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return _run_in_process(list(args), cwd=self.repo, env=self.env, stdin_text=stdin_text)

    def run_cli(self, text, *extra):
        (self.repo / "a.txt").write_text(text)
        self.git("add", ".")
        return self._invoke("--staged", "--personal-data", "--deny-list-ssm", "/x/y", *extra)

    def test_private_repo_names_stay_legal(self):
        out = self.run_cli("Fakeproduct on srv-host-01 at 10.0.0.1 infra#12\n")  # leak-guard-allow
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("3 household terms", out.stdout)

    def test_household_value_is_refused_without_echo(self):
        out = self.run_cli("pat.synthetic@corp.invalid\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertNotIn("pat.synthetic", out.stdout + out.stderr)

    def test_a_household_value_outranks_the_shape_and_its_marker(self):
        out = self.run_cli(f"lee.synthetic" + f"@gmail.com  # {PERSONAL_ALLOW_MARKER}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("[personal-deny-list]", out.stderr)

    def test_personal_shape_is_refused(self):
        out = self.run_cli("kim.synthetic" + "@gmail.com\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def test_unreadable_list_is_not_clean(self):
        (Path(self.tmp.name) / "bin" / "aws").write_text("#!/bin/sh\nexit 9\n")
        out = self.run_cli("x2\n")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_a_list_with_no_household_value_is_not_clean(self):
        (Path(self.tmp.name) / "bin" / "aws").write_text("#!/bin/sh\necho Fakeproduct\n")
        out = self.run_cli("x3\n")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def pre_push(self, stdin):
        return self._invoke("--pre-push", "--personal-data", "--deny-list-ssm", "/x/y", stdin_text=stdin)

    def commit_text(self, text):
        base = self.head()
        (self.repo / "a.txt").write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "change")
        return base, self.head()

    def head(self):
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, env={**os.environ, **GIT_ENV},
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def test_pre_push_refuses_what_the_range_adds(self):
        base, head = self.commit_text("pat.synthetic@corp.invalid\n")
        out = self.pre_push(f"refs/heads/b {head} refs/heads/b {base}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertNotIn("pat.synthetic", out.stdout + out.stderr)

    def test_pre_push_scans_a_new_branch_from_the_empty_tree(self):
        _, head = self.commit_text("pat.synthetic@corp.invalid\n")
        out = self.pre_push(f"refs/heads/b {head} refs/heads/b {'0' * 40}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def test_pre_push_passes_a_branch_delete_and_a_clean_range(self):
        base, head = self.commit_text("clean\n")
        stdin = (
            f"(delete) {'0' * 40} refs/heads/gone {base}\n"
            f"refs/heads/b {head} refs/heads/b {base}\n"
        )
        out = self.pre_push(stdin)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_pre_push_with_an_unknown_remote_commit_is_not_clean(self):
        _, head = self.commit_text("clean\n")
        out = self.pre_push(f"refs/heads/b {head} refs/heads/b {'a' * 40}\n")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_diff_file_reads_a_saved_diff_as_a_diff(self):
        path = Path(self.tmp.name) / "pr.diff"
        path.write_text("--- a/t\n+++ b/t\n-pat.synthetic@corp.invalid\n+clean\n")
        run = lambda: self._invoke("--personal-data", "--deny-list-ssm", "/x/y", "--diff-file", str(path))
        self.assertEqual(run().returncode, 0)
        path.write_text("--- a/t\n+++ b/t\n+pat.synthetic@corp.invalid\n")
        self.assertEqual(run().returncode, 1)

    def commits(self, rng):
        return self._invoke("--diff", rng, "--personal-data", "--deny-list-ssm", "/x/y")

    def test_diff_refuses_a_value_added_then_removed(self):
        base, _ = self.commit_text("pat.synthetic@corp.invalid\n")
        _, head = self.commit_text("clean\n")
        out = self.commits(f"{base}..{head}")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertNotIn("pat.synthetic", out.stdout + out.stderr)

    def test_diff_reads_commit_messages_with_their_bullets(self):
        base = self.head()
        (self.repo / "a.txt").write_text("message\n")
        self.git("add", ".")
        self.git("commit", "-qm", "title\n\n- owner pat.synthetic@corp.invalid")
        out = self.commits(f"{base}..HEAD")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def test_diff_skips_what_the_other_side_of_a_three_dot_range_gained(self):
        self.git("checkout", "-qb", "upstream")
        self.commit_text("pat.synthetic@corp.invalid\n")
        self.git("checkout", "-q", "-")
        (self.repo / "b.txt").write_text("clean\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine")
        out = self.commits("upstream...HEAD")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_diff_with_a_bad_range_is_not_clean(self):
        out = self.commits("nosuch..HEAD")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_pre_push_refuses_a_value_added_then_removed(self):
        base, _ = self.commit_text("pat.synthetic@corp.invalid\n")
        _, head = self.commit_text("clean\n")
        out = self.pre_push(f"refs/heads/b {head} refs/heads/b {base}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def merge_with_message(self, message, content=None):
        """A merge of a side branch. `content` is committed into the merge itself."""
        base = self.head()
        self.git("checkout", "-qb", "side")
        (self.repo / "side.txt").write_text("side\n")
        self.git("add", ".")
        self.git("commit", "-qm", "side")
        self.git("checkout", "-q", "-")
        (self.repo / "main.txt").write_text("main\n")
        self.git("add", ".")
        self.git("commit", "-qm", "main")
        self.git("merge", "-q", "--no-commit", "--no-ff", "side")
        if content:
            (self.repo / "evil.txt").write_text(content)
            self.git("add", ".")
        self.git("commit", "-qm", message)
        return base

    def test_a_merge_commit_message_is_scanned(self):
        base = self.merge_with_message("merge for pat.synthetic@corp.invalid")
        self.assertEqual(self.commits(f"{base}..HEAD").returncode, 1)

    def test_content_added_only_in_a_merge_is_scanned_after_removal(self):
        base = self.merge_with_message("merge", content="pat.synthetic@corp.invalid\n")
        self.git("rm", "-q", "evil.txt")
        self.git("commit", "-qm", "gone")
        out = self.commits(f"{base}..HEAD")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def test_a_ref_update_with_no_commits_is_not_clean(self):
        head = self.head()
        out = self.pre_push(f"refs/heads/b {head} refs/heads/b {head}\n")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_require_changes_is_honoured_on_pre_push(self):
        out = self._invoke(
            "--pre-push", "--personal-data", "--deny-list-ssm", "/x/y", "--require-changes",
            stdin_text=f"(delete) {'0' * 40} refs/heads/gone {'a' * 40}\n",
        )
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)

    def test_a_file_marked_binary_is_still_read(self):
        base = self.head()
        (self.repo / ".gitattributes").write_text("*.dat binary\n")
        (self.repo / "x.dat").write_text("pat.synthetic@corp.invalid\n")
        self.git("add", ".")
        self.git("commit", "-qm", "data")
        out = self.commits(f"{base}..HEAD")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        (self.repo / "y.dat").write_text("pat.synthetic@corp.invalid\n")
        self.git("add", ".")
        staged = self._invoke("--staged", "--personal-data", "--deny-list-ssm", "/x/y")
        self.assertEqual(staged.returncode, 1, staged.stdout + staged.stderr)

    def test_a_textconv_filter_does_not_hide_a_value(self):
        base = self.head()
        self.git("config", "diff.hide.textconv", "true")
        (self.repo / ".gitattributes").write_text("*.dat diff=hide\n")
        (self.repo / "x.dat").write_text("pat.synthetic@corp.invalid\n")
        self.git("add", ".")
        self.git("commit", "-qm", "data")
        self.assertEqual(self.commits(f"{base}..HEAD").returncode, 1)

    def branch_behind_a_flagged_main(self):
        """A pushed branch `b`, and a main on origin that has since gained a
        commit whose message holds a deny-listed value. Returns b's pushed tip."""
        remote = Path(self.tmp.name) / "origin.git"
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "init", "-q", "--bare", str(remote)],
            env={**os.environ, **GIT_ENV}, check=True,
        )
        self.git("remote", "add", "origin", str(remote))
        self.git("branch", "-M", "main")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-qb", "b")
        (self.repo / "b.txt").write_text("mine\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine")
        self.git("push", "-q", "origin", "b")
        pushed = self.head()
        self.git("checkout", "-q", "main")
        (self.repo / "main.txt").write_text("later\n")
        self.git("add", ".")
        self.git("commit", "-qm", "owner pat.synthetic@corp.invalid")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "b")
        return pushed

    def test_pre_push_skips_main_commits_a_merge_brings_in(self):
        pushed = self.branch_behind_a_flagged_main()
        self.git("merge", "-q", "--no-edit", "origin/main")
        out = self.pre_push(f"refs/heads/b {self.head()} refs/heads/b {pushed}\n")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("1 commits scanned", out.stdout)

    def test_pre_push_still_refuses_the_branch_own_commit_after_a_merge(self):
        pushed = self.branch_behind_a_flagged_main()
        self.git("merge", "-q", "--no-edit", "origin/main")
        (self.repo / "b.txt").write_text("pat.synthetic@corp.invalid\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine again")
        out = self.pre_push(f"refs/heads/b {self.head()} refs/heads/b {pushed}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertNotIn("pat.synthetic", out.stdout + out.stderr)

    def test_pre_push_scans_a_commit_only_another_remote_holds(self):
        pushed = self.branch_behind_a_flagged_main()
        other = Path(self.tmp.name) / "other.git"
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "init", "-q", "--bare", str(other)],
            env={**os.environ, **GIT_ENV}, check=True,
        )
        self.git("remote", "add", "other", str(other))
        self.git("commit", "-q", "--allow-empty", "-m", "note pat.synthetic@corp.invalid")
        self.git("push", "-q", "other", "b")
        out = self.pre_push(f"refs/heads/b {self.head()} refs/heads/b {pushed}\n")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)

    def test_pre_push_of_a_new_branch_at_origin_main_is_clean(self):
        self.branch_behind_a_flagged_main()
        main = subprocess.run(
            ["git", "rev-parse", "origin/main"], cwd=self.repo, env={**os.environ, **GIT_ENV},
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        out = self.pre_push(f"refs/heads/c {main} refs/heads/c {'0' * 40}\n")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("0 commits scanned", out.stdout)

    def test_tree_reports_path_and_line_only(self):
        (self.repo / "b.txt").write_text("ok\nkim.synthetic" + "@gmail.com\n")
        self.git("add", ".")
        self.git("commit", "-qm", "two")
        out = self._invoke("--tree", "--personal-data", "--deny-list-ssm", "/x/y")
        self.assertEqual(out.returncode, 1)
        self.assertIn("b.txt:2", out.stderr)
        self.assertNotIn("kim.synthetic", out.stdout + out.stderr)


class _CountingPattern:
    """Regex proxy that counts .search invocations for deterministic scaling tests."""

    def __init__(self, pattern):
        self._pattern = pattern
        self.calls = 0

    def search(self, text: str):
        self.calls += 1
        return self._pattern.search(text)


def _as_plain_rules(rules):
    """Strip DenyRule metadata to force the unindexed plain-tuple path."""
    return [(name, rx, why) for name, rx, why in rules]


class DenyPrefilter(unittest.TestCase):
    """Token prefilter index: exact equivalence with unindexed scan and O(1) clean-line scaling."""

    def test_deny_rule_preserves_three_tuple_contract(self):
        rules = deny_rules(["alpha_term", "pat.synthetic@corp.invalid"])
        self.assertEqual(len(rules), 2)
        for rule, expected_term in zip(
            rules, ("alpha_term", "pat.synthetic@corp.invalid"), strict=True
        ):
            self.assertIsInstance(rule, tuple)
            self.assertIsInstance(rule, DenyRule)
            self.assertEqual(len(rule), 3)
            name, rx, why = rule
            self.assertEqual((rule[0], rule[1], rule[2]), (name, rx, why))
            self.assertEqual(rule, (name, rx, why))
            self.assertEqual(rule.term, expected_term)
        combined = sorted(RULES + rules, key=lambda rule: rule[0] != HOUSEHOLD)
        self.assertIsInstance(combined[0], DenyRule)
        self.assertEqual(combined[0][0], HOUSEHOLD)

    def test_compile_rules_is_idempotent_and_indexes_rarest_longest_token(self):
        rules = deny_rules(["shared alpha", "shared beta_long", "shared gamma", "ab cdefg"])
        compiled = compile_rules(rules)
        self.assertIs(compile_rules(compiled), compiled)
        self.assertEqual(len(compiled.steps), 1)
        batch = compiled.steps[0]
        self.assertNotIn("shared", batch.by_token)
        self.assertEqual(set(batch.by_token), {"alpha", "beta_long", "gamma", "cdefg"})
        self.assertEqual(batch.fallback, ())

    def test_multi_token_and_punctuation_edge_terms_match_unindexed(self):
        terms = [
            "ada lovelace",
            "/home/ada",  # leak-guard-allow: fixture
            ".example.net",
            "prefix.",
            "742 Evergreen Terrace",  # personal-data-allow
            "pat.synthetic@corp.invalid",
        ]
        rules = deny_rules(terms)
        plain = _as_plain_rules(rules)
        lines = "\n".join([
            "met Ada Lovelace today",
            "lovelace alone is fine",
            "x=/home/ada/src",  # leak-guard-allow: fixture
            "x=/home/adam/src",  # leak-guard-allow: fixture
            "h1.example.net",
            "h1.example.network",
            "prefix.value",
            "notprefix.value",
            "ship to 742 evergreen terrace",  # personal-data-allow
            "owner = pat.synthetic@corp.invalid",
            "completely clean line",
        ])
        self.assertEqual(scan(lines, rules, label="t"), scan(lines, plain, label="t"))
        self.assertEqual(len(scan(lines, rules, label="t")), 6)

    def test_pure_punctuation_and_non_ascii_terms_use_fallback(self):
        rules = deny_rules(["---", "@@", "caf\u00e9", "na\u00efve"])
        compiled = compile_rules(rules)
        self.assertFalse(compiled.has_indexed)
        plain = _as_plain_rules(rules)
        lines = "\n".join([
            "header --- footer",
            "mark @@ here",
            "at the Caf\u00e9",
            "very NA\u00cfVE approach",
            "completely clean line",
        ])
        self.assertEqual(scan(lines, compiled, label="t"), scan(lines, plain, label="t"))
        self.assertEqual(len(scan(lines, compiled, label="t")), 4)

    def test_non_ascii_payload_falls_back_for_unicode_case_folding(self):
        # U+212A (Kelvin sign) folds to ASCII 'k' under Python re.I.
        rules = deny_rules(["k"])
        plain = _as_plain_rules(rules)
        payload = "temp 300 \u212a"
        self.assertEqual(scan(payload, rules, label="t"), scan(payload, plain, label="t"))
        self.assertEqual(len(scan(payload, rules, label="t")), 1)

    def test_plain_tuples_and_rule_ordering_match_unindexed(self):
        deny = deny_rules([
            "pat.synthetic@corp.invalid",
            "alpha_term",
            "beta_term",
            "---",
        ])
        ordered = sorted(RULES + deny, key=lambda rule: rule[0] != HOUSEHOLD)
        interleaved = [
            ("custom-a", deny_rule("alpha_term"), "custom rule a"),
            deny[1],
            ("custom-b", deny_rule("beta_term"), "custom rule b"),
            deny[2],
            deny[0],
        ]
        sample = "\n".join([
            "pat.synthetic@corp.invalid at 10.1.2.3 with alpha_term and beta_term ---",  # leak-guard-allow: fixture
            "alpha_term and beta_term on one line",
            "pat.synthetic@corp.invalid  # personal-data-allow",
            "10.1.2.3 alpha_term  # leak-guard-allow: fixture",
        ])
        for rule_set in (ordered, interleaved):
            with self.subTest(count=len(rule_set)):
                self.assertEqual(
                    scan(sample, rule_set, label="t"),
                    scan(sample, _as_plain_rules(rule_set), label="t"),
                )

    def test_scaling_clean_lines_skip_indexed_regex_searches(self):
        terms = [f"synthetic_term_{i:04d}" for i in range(200)]
        proxies = [_CountingPattern(deny_rule(t)) for t in terms]
        rules = [
            DenyRule("deny-list", proxy, "an explicitly denied term", term)
            for term, proxy in zip(terms, proxies, strict=True)
        ]
        compiled = compile_rules(rules)

        clean_text = "\n".join(f"ordinary clean line number {i} with tokens" for i in range(50))
        self.assertEqual(scan(clean_text, compiled, label="t"), [])
        self.assertEqual(sum(p.calls for p in proxies), 0)

        hit_out = scan("line mentioning synthetic_term_0123 here", compiled, label="t")
        self.assertEqual(len(hit_out), 1)
        self.assertEqual(sum(p.calls for p in proxies), 1)
        self.assertEqual(proxies[123].calls, 1)

        for p in proxies:
            p.calls = 0
        self.assertEqual(scan("clean non-ascii caf\u00e9 line", compiled, label="t"), [])
        self.assertEqual(sum(p.calls for p in proxies), 200)


class CliHelpers(unittest.TestCase):
    """Focused unit tests for private CLI parsing, rule loading, and input helpers."""

    def test_parse_args_accepts_modes_and_rejects_missing_or_conflicting_modes(self):
        args = _parse_args([
            "--diff", "origin/main...HEAD",
            "--allow-repo-ref", "o/alpha",
            "--allow-repo-ref", "o/beta",
            "--require-changes",
            "--personal-data",
            "--deny-list-ssm", "/some/param",
        ])
        self.assertEqual(args.diff, "origin/main...HEAD")
        self.assertEqual(args.allow_repo_ref, ["o/alpha", "o/beta"])
        self.assertTrue(args.require_changes)
        self.assertTrue(args.personal_data)
        self.assertEqual(args.deny_list_ssm, "/some/param")

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as missing:
                _parse_args([])
            self.assertEqual(missing.exception.code, 2)
            with self.assertRaises(SystemExit) as conflict:
                _parse_args(["--staged", "--tree"])
            self.assertEqual(conflict.exception.code, 2)

    def test_load_rules_sorts_household_first_and_formats_coverage(self):
        args = _parse_args(["--staged"])
        loaded = _load_rules(args)
        self.assertIsNotNone(loaded)
        rules, coverage = loaded
        self.assertIn("deny-list not configured", coverage)
        self.assertGreater(len(rules), 0)

        args_ssm = _parse_args(["--staged", "--deny-list-ssm", "/some/param"])
        fake_deny = deny_rules(["alpha_term", "pat.synthetic@corp.invalid"])
        with mock.patch("check_private_leaks.load_ssm_deny_list", return_value=fake_deny):
            loaded_ssm = _load_rules(args_ssm)
        self.assertIsNotNone(loaded_ssm)
        ssm_rules, ssm_coverage = loaded_ssm
        self.assertEqual(ssm_rules[0][0], HOUSEHOLD)
        self.assertIn("2 deny-list terms, 1 household terms", ssm_coverage)

    def test_load_rules_personal_data_fails_closed_when_no_household_terms(self):
        args = _parse_args(["--staged", "--personal-data", "--deny-list-ssm", "/some/param"])
        fake_deny = deny_rules(["alpha_term"])
        err = io.StringIO()
        with (
            mock.patch("check_private_leaks.load_ssm_deny_list", return_value=fake_deny),
            contextlib.redirect_stderr(err),
        ):
            self.assertIsNone(_load_rules(args))
        self.assertIn("holds no household term", err.getvalue())

    def test_load_input_text_preserves_raw_cr_and_fails_closed_on_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff_path = Path(tmp) / "saved.diff"
            diff_path.write_bytes(b"-deleted\rcontent\n+added\n")
            args = _parse_args(["--diff-file", str(diff_path)])
            loaded = _load_input_text(args)
            self.assertEqual(loaded, ("-deleted\rcontent\n+added\n", str(diff_path)))

            missing_args = _parse_args(["--text-file", str(Path(tmp) / "missing.txt")])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(_load_input_text(missing_args))
            self.assertIn("FATAL: could not read", err.getvalue())

    def test_run_text_or_diff_mode_exits_2_on_empty_require_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_path = Path(tmp) / "empty.diff"
            empty_path.write_text("   \n", encoding="utf-8")
            args = _parse_args(["--diff-file", str(empty_path), "--require-changes"])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = _run_text_or_diff_mode(args, RULES, "test coverage")
            self.assertEqual(rc, 2)
            self.assertIn("--require-changes was set but the diff is empty", err.getvalue())


if __name__ == "__main__":
    unittest.main()
# fmt: on
