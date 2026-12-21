#!/usr/bin/env python3
"""README.md follows the public README standard (#179).

The standard lives at templates/public-repo/README-STANDARD.md. This suite
checks the parts of its reviewer checklist a machine can check: the opening,
the seven required sections in order, a Mermaid diagram under How it works,
ASCII only, a live status link, a Contributing section that points to
AGENTS.md, and the facts the README must keep.

Python stdlib only (unittest), matching the other guard suites here.

Run: python3 .github/scripts/readme_standard_test.py
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import check_private_leaks

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"

REQUIRED = [
    "What it does",
    "Quick start",
    "How it works",
    "Run and test locally",
    "Configuration",
    "Status",
    "Contributing",
]

# Facts the README carried before the standard; rewriting it must not drop them.
KEPT_FACTS = [
    ".loom/validation.conf",
    "python3 .github/scripts/validation_contract.py --run",
    "uv run --frozen pytest -q",
    "docs/reusables.md",
    "full commit SHA",
    "AGENTS.md",
]

BOX_DRAWING = re.compile("[─-╿]")


def sections(text: str) -> dict[str, str]:
    """Map each `## ` heading to the body under it, outside code fences."""
    out: dict[str, str] = {}
    current = None
    fenced = False
    for line in text.splitlines():
        if line.startswith("```") or line.startswith("~~~"):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            current = line[3:].strip()
            out[current] = ""
            continue
        if current is not None:
            out[current] += line + "\n"
    return out


class ReadmeStandardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = README.read_text(encoding="utf-8")
        cls.sections = sections(cls.text)

    def test_opening(self) -> None:
        lines = self.text.splitlines()
        self.assertTrue(lines[0].startswith("# "), "line 1 is the # name")
        body = [ln for ln in lines[1:] if ln.strip()]
        self.assertFalse(body[0].startswith("#"), "a description follows")
        self.assertNotIn("![", "\n".join(lines[:5]), "no badge wall")

    def test_required_sections_in_order(self) -> None:
        headings = list(self.sections)
        missing = [h for h in REQUIRED if h not in headings]
        self.assertEqual(missing, [], "missing required sections")
        order = [headings.index(h) for h in REQUIRED]
        self.assertEqual(order, sorted(order), "sections out of order")

    def test_how_it_works_has_mermaid(self) -> None:
        self.assertIn("```mermaid", self.sections.get("How it works", ""))

    def test_ascii_only(self) -> None:
        bad = sorted({c for c in self.text if ord(c) > 127})
        self.assertEqual(bad, [], "non-ASCII characters")
        self.assertIsNone(BOX_DRAWING.search(self.text))

    def test_status_links_one_issue(self) -> None:
        links = re.findall(
            r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+",
            self.sections.get("Status", ""),
        )
        self.assertEqual(len(links), 1, "Status links one epic or goal")

    def test_contributing(self) -> None:
        body = self.sections.get("Contributing", "")
        self.assertIn("pull request", body)
        self.assertIn("AGENTS.md", body)

    def test_kept_facts(self) -> None:
        for fact in KEPT_FACTS:
            with self.subTest(fact=fact):
                self.assertIn(fact, self.text)


class SyncedTemplatesPassConsumerScans(unittest.TestCase):
    """The synced public-repo templates land verbatim in every public repo.

    Consumer repos run their own topology scanners, which refuse named cluster
    components and well-known cluster label domains. One such word in a
    template fails every consumer's weekly sync PR, so the
    templates describe the rule in generic words instead.
    """

    TEMPLATES = ("AGENTS.md", "CLAUDE.md")
    REFUSED = re.compile(r"\bCNPG\b|\bkubernetes\.io/", re.I)
    SYNC_MARKER = "<!-- repo-specific below -->"
    TRACKER_REF = re.compile(
        r"(?<![\w/-])(?!(?:owner/)?name#N\b)"
        r"(?:[a-z0-9][a-z0-9._-]*/)?"
        r"[a-z][a-z0-9_]*(?:-[a-z0-9]+)*[a-z0-9]#(?:\d+|N)\b",
        re.I,
    )
    INTERNAL_ADR = re.compile(r"\bADR\s+\d+\b", re.I)
    ORG_REPO = re.compile(r"\bquadseven/[a-z0-9][a-z0-9._-]*[a-z0-9]\b", re.I)
    PUBLIC_ORG_REPOS = frozenset(
        {
            "quadseven/infra-public",
            "quadseven/loom",
            "quadseven/grug",
        }
    )

    def _synced_header(self, path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        self.assertIn(self.SYNC_MARKER, text, f"missing sync marker in {path.name}")
        return text.split(self.SYNC_MARKER, 1)[0]

    def test_no_template_names_a_cluster_component(self):
        for name in self.TEMPLATES:
            text = (ROOT / "templates" / "public-repo" / name).read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), 1):
                with self.subTest(file=name, line=number):
                    self.assertIsNone(self.REFUSED.search(line), line)

    def test_agents_synced_header_matches_template(self) -> None:
        template_header = self._synced_header(ROOT / "templates" / "public-repo" / "AGENTS.md")
        root_header = self._synced_header(ROOT / "AGENTS.md")
        self.assertEqual(
            root_header,
            template_header,
            "AGENTS.md above the sync marker must match templates/public-repo/AGENTS.md byte-for-byte",
        )

    def test_synced_agents_leak_scan_rule_count_matches_script(self) -> None:
        header = self._synced_header(ROOT / "templates" / "public-repo" / "AGENTS.md")
        match = re.search(r"It has (\d+) (?:default )?rules:", header)
        self.assertIsNotNone(
            match,
            "templates/public-repo/AGENTS.md must state the default leak-scan rule count",
        )
        documented = int(match.group(1))
        actual = len(check_private_leaks.build_patterns())
        self.assertEqual(
            documented,
            actual,
            f"templates/public-repo/AGENTS.md documents {documented} leak-scan rules, "
            f"but check_private_leaks.build_patterns() compiles {actual}",
        )

    def test_synced_agents_has_no_private_tracker_or_repo_refs(self) -> None:
        targets = (
            ("templates/public-repo/AGENTS.md", ROOT / "templates" / "public-repo" / "AGENTS.md"),
            ("AGENTS.md", ROOT / "AGENTS.md"),
        )
        for label, path in targets:
            header = self._synced_header(path)
            for number, line in enumerate(header.splitlines(), 1):
                with self.subTest(file=label, line=number):
                    self.assertIsNone(self.TRACKER_REF.search(line), f"tracker ref: {line}")
                    self.assertIsNone(self.INTERNAL_ADR.search(line), f"internal ADR ref: {line}")
                    unexpected = [
                        repo for repo in self.ORG_REPO.findall(line) if repo.lower() not in self.PUBLIC_ORG_REPOS
                    ]
                    self.assertEqual(unexpected, [], f"unexpected org repo ref: {line}")


class PublicRepositoryScopeTest(unittest.TestCase):
    """The public repository holds reusable CI/CD building blocks, not personal assets."""

    def test_no_personal_assets_directory(self) -> None:
        assets_dir = ROOT / "assets"
        self.assertFalse(
            assets_dir.exists(),
            "Personal dashboard assets must not live under assets/ in this public repository.",
        )


if __name__ == "__main__":
    unittest.main()
