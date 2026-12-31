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

import os
import re
import tempfile
import unittest
from collections.abc import Iterator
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

    def test_synced_agents_has_one_pull_request_section(self) -> None:
        # Source: issue #251 criterion 1 (one pull request section matching Chief).
        for label, path in (
            ("templates/public-repo/AGENTS.md", ROOT / "templates" / "public-repo" / "AGENTS.md"),
            ("AGENTS.md", ROOT / "AGENTS.md"),
        ):
            with self.subTest(file=label):
                header = self._synced_header(path)
                pr_h2 = [
                    line
                    for line in header.splitlines()
                    if line.startswith("## ") and "pull request" in line.lower()
                ]
                self.assertEqual(pr_h2, ["## Pull requests"])
                self.assertNotIn("`Grug - Chief` reads the PR body.", header)
                # The review bot's README: agent attribution never exempts the plan.
                self.assertNotIn("Hunt Plan skipped", header)
                self.assertIn("Chief applies the same checks to every author", header)

    def test_later_box_is_a_plain_after_the_merge_line(self) -> None:
        # A later box is a plain line. An unticked checkbox with Proof fails open-box.
        for label, path in (
            ("templates/public-repo/AGENTS.md", ROOT / "templates" / "public-repo" / "AGENTS.md"),
            ("AGENTS.md", ROOT / "AGENTS.md"),
        ):
            with self.subTest(file=label):
                header = self._synced_header(path)
                evidence = next(
                    line for line in header.splitlines() if line.startswith("- `ticket-evidence`:")
                )
                completeness = next(
                    line
                    for line in header.splitlines()
                    if line.startswith("- `linked-issue-completeness`:")
                )
                self.assertIn("- After the merge:", evidence)
                self.assertNotIn("- [ ]", evidence)
                self.assertNotIn("`Proof:`", evidence)
                self.assertIn("`After the merge:`", completeness)
                self.assertNotIn("`Proof:`", completeness)

    def test_synced_agents_has_no_em_dashes_or_dated_words(self) -> None:
        # Source: issue #251 criterion 3 (no em dashes and no dated words).
        for label, path in (
            ("templates/public-repo/AGENTS.md", ROOT / "templates" / "public-repo" / "AGENTS.md"),
            ("AGENTS.md", ROOT / "AGENTS.md"),
        ):
            with self.subTest(file=label):
                header = self._synced_header(path)
                self.assertNotIn("\u2014", header)
                self.assertIsNone(re.search(r"\b(?:tonight|today|yesterday)\b", header, re.I))

    def test_synced_agents_describes_stopped_loom_factory(self) -> None:
        # Source: issue #251 body and 2026-12-25 comment: the Loom factory is stopped.
        for label, path in (
            ("templates/public-repo/AGENTS.md", ROOT / "templates" / "public-repo" / "AGENTS.md"),
            ("AGENTS.md", ROOT / "AGENTS.md"),
        ):
            with self.subTest(file=label):
                header = self._synced_header(path)
                self.assertIn("Loom factory is stopped", header)
                self.assertIn("stopped on 2026-12-04", header)
                self.assertIn("The factory's `loom:*` labels are leftovers while it is stopped.", header)
                self.assertNotIn("`loom:triage` (not ready)", header)


EXCLUDED_DOC_DIRS = frozenset(
    {
        ".git",
        ".pytest_cache",
        ".venv",
        "__pycache__",
        "archived",
        "node_modules",
    }
)

# Consumer-side destination paths shown in adoption guides (not files in this repo).
CONSUMER_DESTINATION_PATHS: dict[str, frozenset[str]] = {
    "examples/aggregate-gate/README.md": frozenset({".github/workflows/ci-gate.yml"}),
}

FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
BACKTICK_SPAN_RE = re.compile(r"`([^`]+)`")
OTHER_REPO_QUALIFIER_RE = re.compile(r"^\s+in\s+`([a-z0-9._-]+/[a-z0-9._-]+)`", re.I)
EXTERNAL_SCHEMES = ("http://", "https://", "mailto:")
PLACEHOLDER_TOKENS = ("<", ">", "*", "...", "{", "}", "$", "?", "|", "@", ":", "\\")
ISSUE_REF_RE = re.compile(r"#(?:\d+|N)\b")
CIDR_RE = re.compile(r"^\d+(?:\.\d+){3}/\d+$")
THIS_REPO_SLUG = "quadseven/infra-public"
PATH_FILE_EXTENSIONS = frozenset(
    {
        ".cfg",
        ".conf",
        ".go",
        ".hcl",
        ".ini",
        ".js",
        ".json",
        ".md",
        ".mk",
        ".py",
        ".sh",
        ".tf",
        ".toml",
        ".ts",
        ".txt",
        ".yaml",
        ".yml",
    }
)


def discover_active_docs(root: Path = ROOT) -> list[Path]:
    """Return sorted active README*.md and AGENTS.md files under root."""
    docs: list[Path] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DOC_DIRS)
        base = Path(current)
        for name in filenames:
            if name == "AGENTS.md" or (name.startswith("README") and name.endswith(".md")):
                docs.append(base / name)
    return sorted(docs)


def iter_prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield (line_number, line) outside fenced code blocks."""
    fence: tuple[str, int] | None = None
    for line_no, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        match = FENCE_RE.match(stripped)
        if match:
            char = match.group(1)[0]
            length = len(match.group(1))
            if fence is None:
                fence = (char, length)
                continue
            if fence[0] == char and length >= fence[1] and set(stripped) == {char}:
                fence = None
                continue
        if fence is None:
            yield line_no, line


def _is_external_or_placeholder(raw: str) -> bool:
    """Return True if raw is an external URL, pure anchor, or template placeholder."""
    if not raw or raw.startswith("#") or raw.startswith(EXTERNAL_SCHEMES):
        return True
    return any(token in raw for token in PLACEHOLDER_TOKENS)


def _strip_fragment(raw: str) -> str:
    """Drop #anchor and ?query suffixes from a path or link target."""
    return raw.split("#", 1)[0].split("?", 1)[0]


def _resolve_within_root(base_dir: Path, raw_target: str, root: Path) -> Path | None:
    """Resolve raw_target against base_dir and verify it exists inside root."""
    target = _strip_fragment(raw_target)
    if not target:
        return None
    root_resolved = root.resolve()
    resolved = (base_dir / target).resolve()
    if not resolved.is_relative_to(root_resolved) or not resolved.exists():
        return None
    return resolved


def _top_level_dirs(root: Path) -> frozenset[str]:
    """Return top-level directory names under root, excluding ignored dirs."""
    return frozenset(
        entry.name for entry in root.iterdir() if entry.is_dir() and entry.name not in EXCLUDED_DOC_DIRS
    )


def _is_other_repo_span(line: str, end_pos: int) -> bool:
    """Return True when a backticked span is immediately qualified with another repo."""
    qualifier = OTHER_REPO_QUALIFIER_RE.match(line[end_pos:])
    return qualifier is not None and qualifier.group(1).lower() != THIS_REPO_SLUG


def _looks_like_repo_path(cleaned: str) -> bool:
    """Return True if a slash token looks like a repo-root path even if its top dir is absent."""
    target = _strip_fragment(cleaned)
    if not target:
        return False
    first = target.split("/", 1)[0]
    if first.startswith(".") and len(first) > 1:
        return True
    if target.count("/") >= 2:
        return True
    return Path(target).suffix.lower() in PATH_FILE_EXTENSIONS


def _classify_backtick_token(
    token: str,
    top_dirs: frozenset[str],
    allowed: frozenset[str],
) -> bool | None:
    """Return True for a relative path, False for a repo-root path, or None to skip."""
    cleaned = token.strip("'\",;")
    if not cleaned or cleaned in allowed or _is_external_or_placeholder(cleaned):
        return None
    if cleaned.startswith("/") or CIDR_RE.match(cleaned) or ISSUE_REF_RE.search(cleaned):
        return None
    if cleaned.startswith(("./", "../")):
        return True
    if "/" not in cleaned:
        return None
    first = cleaned.split("/", 1)[0]
    if first in top_dirs or _looks_like_repo_path(cleaned):
        return False
    return None


def _check_markdown_links(doc_path: Path, line_no: int, line: str, root: Path) -> list[str]:
    """Validate local [label](target) markdown links on one prose line."""
    errors: list[str] = []
    rel_doc = doc_path.relative_to(root).as_posix()
    for match in MARKDOWN_LINK_RE.finditer(line):
        raw = match.group(1)
        if _is_external_or_placeholder(raw):
            continue
        if _resolve_within_root(doc_path.parent, raw, root) is None:
            errors.append(f"{rel_doc}:{line_no}: broken markdown link `{raw}`")
    return errors


def _check_backtick_paths(
    doc_path: Path,
    line_no: int,
    line: str,
    root: Path,
    top_dirs: frozenset[str],
    allowed: frozenset[str],
) -> list[str]:
    """Validate backticked repo and relative paths on one prose line."""
    errors: list[str] = []
    rel_doc = doc_path.relative_to(root).as_posix()
    for match in BACKTICK_SPAN_RE.finditer(line):
        if _is_other_repo_span(line, match.end()):
            continue
        for token in match.group(1).split():
            is_relative = _classify_backtick_token(token, top_dirs, allowed)
            if is_relative is None:
                continue
            cleaned = token.strip("'\",;")
            base_dir = doc_path.parent if is_relative else root
            if _resolve_within_root(base_dir, cleaned, root) is None:
                kind = "relative path" if is_relative else "backticked path"
                errors.append(f"{rel_doc}:{line_no}: dead {kind} `{cleaned}`")
    return errors


def validate_doc_paths_and_links(
    doc_path: Path,
    text: str,
    root: Path = ROOT,
    allowed_paths: dict[str, frozenset[str]] | None = None,
) -> list[str]:
    """Validate local backticked paths, relative paths, and markdown links in a doc."""
    top_dirs = _top_level_dirs(root)
    rel_doc = doc_path.relative_to(root).as_posix()
    allow_map = CONSUMER_DESTINATION_PATHS if allowed_paths is None else allowed_paths
    allowed = allow_map.get(rel_doc, frozenset())
    errors: list[str] = []
    for line_no, line in iter_prose_lines(text):
        errors.extend(_check_markdown_links(doc_path, line_no, line, root))
        errors.extend(_check_backtick_paths(doc_path, line_no, line, root, top_dirs, allowed))
    return errors


class PublicRepositoryScopeTest(unittest.TestCase):
    """The public repository holds reusable CI/CD building blocks, not personal assets."""

    def test_no_personal_assets_directory(self) -> None:
        assets_dir = ROOT / "assets"
        self.assertFalse(
            assets_dir.exists(),
            "Personal dashboard assets must not live under assets/ in this public repository.",
        )


class ActiveDocsPathAndLinkTest(unittest.TestCase):
    """Validate local paths and markdown links across all active README and AGENTS docs."""

    def test_discovers_all_active_docs(self) -> None:
        """Dynamic discovery includes root, example, package, and template docs."""
        discovered = {p.relative_to(ROOT).as_posix() for p in discover_active_docs(ROOT)}
        expected = {
            "AGENTS.md",
            "README.md",
            "examples/aggregate-gate/README.md",
            "examples/size-ratchet/README.md",
            "python/spark_cave/README.md",
            "templates/public-repo/AGENTS.md",
            "templates/public-repo/README-STANDARD.md",
        }
        self.assertTrue(expected.issubset(discovered), f"missing expected docs: {expected - discovered}")
        self.assertFalse(any(p.startswith("archived/") for p in discovered))

    def test_all_active_docs_links_and_paths_resolve(self) -> None:
        """Every active README*.md and AGENTS.md resolves all local paths and links."""
        docs = discover_active_docs(ROOT)
        self.assertGreaterEqual(len(docs), 7)
        for doc in docs:
            rel = doc.relative_to(ROOT).as_posix()
            with self.subTest(doc=rel):
                errors = validate_doc_paths_and_links(doc, doc.read_text(encoding="utf-8"), ROOT)
                self.assertEqual(errors, [], "\n".join(errors))

    def test_dead_backticked_path_fails(self) -> None:
        """A dead backticked repository path fails validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            doc = root / "README.md"
            text = "See `docs/does-not-exist.md` for details.\n"
            doc.write_text(text, encoding="utf-8")
            errors = validate_doc_paths_and_links(doc, text, root, allowed_paths={})
            self.assertEqual(len(errors), 1)
            self.assertIn("docs/does-not-exist.md", errors[0])

    def test_dead_backticked_path_under_nonexistent_top_dir_fails(self) -> None:
        """Dead backticked paths under nonexistent top-level dirs fail validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = root / "README.md"
            text = (
                "See `nonexistent/file.md`, `.missing/config`, and `foo/bar/baz`.\n"
                "Non-path tokens `owner/repo`, `CI/CD`, and `read/write` are skipped.\n"
            )
            doc.write_text(text, encoding="utf-8")
            errors = validate_doc_paths_and_links(doc, text, root, allowed_paths={})
            self.assertEqual(len(errors), 3)
            self.assertTrue(any("nonexistent/file.md" in e for e in errors))
            self.assertTrue(any(".missing/config" in e for e in errors))
            self.assertTrue(any("foo/bar/baz" in e for e in errors))

    def test_broken_relative_parent_link_fails(self) -> None:
        """Broken relative ./ and ../ paths fail in both backticks and markdown links."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "examples" / "demo"
            sub.mkdir(parents=True)
            doc = sub / "README.md"
            text = "See `./missing.md`, `../missing.md`, and [guide](../../docs/missing.md#top).\n"
            doc.write_text(text, encoding="utf-8")
            errors = validate_doc_paths_and_links(doc, text, root, allowed_paths={})
            self.assertEqual(len(errors), 3)
            self.assertTrue(any("./missing.md" in e for e in errors))
            self.assertTrue(any("../missing.md" in e for e in errors))
            self.assertTrue(any("../../docs/missing.md#top" in e for e in errors))

    def test_broken_markdown_link_fails(self) -> None:
        """A broken standard markdown link fails validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            doc = root / "README.md"
            text = "Read [the guide](docs/missing-guide.md#usage).\n"
            doc.write_text(text, encoding="utf-8")
            errors = validate_doc_paths_and_links(doc, text, root, allowed_paths={})
            self.assertEqual(len(errors), 1)
            self.assertIn("docs/missing-guide.md#usage", errors[0])

    def test_external_anchor_and_placeholder_links_skipped(self) -> None:
        """External URLs, anchors, placeholders, and other-repo refs do not false-positive."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "real.md").write_text("# Real\n", encoding="utf-8")
            doc = root / "README.md"
            text = (
                "External [web](https://example.com/a), [http](http://example.com), "
                "[mail](mailto:ops@example.com), [sec](#overview), "
                "[valid](docs/real.md#intro), [tmpl](<path/to/file>).\n"
                "Cross-repo `docs/other.md` in `o/alpha` and `docs/*.md`.\n"
            )
            doc.write_text(text, encoding="utf-8")
            errors = validate_doc_paths_and_links(doc, text, root, allowed_paths={})
            self.assertEqual(errors, [])

    def test_archived_docs_excluded_from_discovery(self) -> None:
        """Docs under archived/ are excluded by discover_active_docs."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Root\n", encoding="utf-8")
            archived = root / "archived" / "old"
            archived.mkdir(parents=True)
            (archived / "README.md").write_text("# Old\n", encoding="utf-8")
            (archived / "AGENTS.md").write_text("# Old\n", encoding="utf-8")
            discovered = [p.relative_to(root).as_posix() for p in discover_active_docs(root)]
            self.assertEqual(discovered, ["README.md"])


if __name__ == "__main__":
    unittest.main()
