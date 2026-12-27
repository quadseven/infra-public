"""Fixtures for the reusable docs check (_reusable.template-drift.yml)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from template_drift import headings, render

SCRIPT = Path(__file__).with_name("template_drift.py")
MARKER = "<!-- repo-specific below -->\n"
SHARED = "# Policy\n\nShared policy.\n" + MARKER
POINTER = "# Read first\n\nRead AGENTS.md.\n" + MARKER
OUTLINE = "\n".join(f"## {name}" for name in (
    "Layout", "Commands", "Checks", "Traps", "Deploy", "Ownership"
)) + "\n"


class TemplateDriftTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.templates = Path(scratch.name) / "templates"
        self.target = Path(scratch.name) / "target"
        self.templates.mkdir()
        self.target.mkdir()
        for folder in (self.templates, self.target):
            (folder / "AGENTS.md").write_text(SHARED)
            (folder / "CLAUDE.md").write_text(POINTER)
        self.agents = self.target / "AGENTS.md"
        self.agents.write_text(SHARED + OUTLINE)

    def check(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--templates", str(self.templates),
             "--target", str(self.target)], capture_output=True, text=True, timeout=10,
        )

    def test_in_sync(self):
        # Ticket #250: matching shared bytes with a repo-specific outline pass.
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("::warning", result.stdout)

    def test_stale_block(self):
        self.agents.write_text(SHARED.replace("Shared policy.", "Old policy.") + OUTLINE)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("shared block differs", result.stdout)

    def test_two_h1s(self):
        self.agents.write_text(SHARED + "# Extra\n" + OUTLINE)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("more than one H1", result.stdout)

    def test_fenced_shell_comment(self):
        self.agents.write_text(SHARED + OUTLINE + "```sh\n# shell comment\n```\n")
        self.assertEqual(self.check().returncode, 0)

    def test_missing_outline_heading(self):
        self.agents.write_text(SHARED + OUTLINE.replace("## Layout\n", "~~~\n## Layout\n~~~\n"))
        result = self.check()
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning", result.stdout)
        self.assertIn("Layout", result.stdout)

    def test_long_claude(self):
        (self.target / "CLAUDE.md").write_text(POINTER + "Additional policy.\n" * 100)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("pointer", result.stdout)

    def test_missing_marker(self):
        self.agents.write_text(SHARED.replace(MARKER, "") + OUTLINE)
        self.assertEqual(self.check().returncode, 1)

    def test_gemini_pointer(self):
        pointer = self.target / "GEMINI.md"
        pointer.write_text("@AGENTS.md\n")
        self.assertEqual(self.check().returncode, 0)
        pointer.write_text("@AGENTS.md\nAdditional rules.\n")
        self.assertEqual(self.check().returncode, 1)

    def test_setext_h1(self):
        self.agents.write_text(SHARED + "Extra\n=====\n" + OUTLINE)
        self.assertEqual(self.check().returncode, 1)

    def test_byte_drift(self):
        self.agents.write_bytes((SHARED + OUTLINE).replace("\n", "\r\n").encode())
        self.assertEqual(self.check().returncode, 1)


class PrivateVariantTest(unittest.TestCase):
    """Ticket #252: the private variant is the work rules alone, cut from the
    same template file and put under the private heading."""

    HEAD = "# How this repository works\n\nShared rules.\n\n"
    # The second rule quotes the phrase of the bullet that is cut, and stays.
    RULES = "## How work moves here\n\nClaim first.\n- Never write that this repo is public.\n"
    PUBLIC_ONLY = "- Runners: this repo is public, so jobs are free.\n"
    POINTER = "# Read first\n\nThis repository is private.\n" + MARKER

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.templates, private, self.target = root / "public-repo", root / "private-repo", root / "target"
        for folder in (self.templates, private, self.target):
            folder.mkdir()
        self.template = self.templates / "AGENTS.md"
        self.template.write_text("# Public policy\n\n" + self.RULES + self.PUBLIC_ONLY + MARKER)
        (self.templates / "CLAUDE.md").write_text(POINTER)
        (private / "AGENTS.md").write_text(self.HEAD)
        (private / "CLAUDE.md").write_text(self.POINTER)
        self.agents = self.target / "AGENTS.md"
        self.agents.write_text(self.HEAD + self.RULES + MARKER + OUTLINE)
        (self.target / "CLAUDE.md").write_text(self.POINTER)

    def check(self, *variant):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--templates", str(self.templates),
             "--target", str(self.target), *variant], capture_output=True, text=True, timeout=10,
        )

    def test_in_sync(self):
        result = self.check("--variant", "private")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_work_rule_edit_makes_the_private_copy_stale(self):
        self.template.write_text(self.template.read_text().replace("Claim first.", "Claim, then read back."))
        result = self.check("--variant", "private")
        self.assertEqual(result.returncode, 1)
        self.assertIn("AGENTS.md: shared block differs", result.stdout)

    def test_the_default_variant_is_public(self):
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("shared block differs", result.stdout)

    def test_an_unknown_variant_is_refused(self):
        self.assertEqual(self.check("--variant", "secret").returncode, 2)

    def test_a_template_without_the_work_rules_fails(self):
        self.template.write_text(SHARED)
        result = self.check("--variant", "private")
        self.assertEqual(result.returncode, 1)
        self.assertIn("How work moves here", result.stdout)


class RealTemplateTest(unittest.TestCase):
    """Ticket #252: both variants of the template this repo ships."""

    ROOT = SCRIPT.parents[2]
    PUBLIC = ROOT / "templates" / "public-repo"

    def test_the_public_render_is_the_template_byte_for_byte(self):
        for name in ("AGENTS.md", "CLAUDE.md"):
            self.assertEqual(render(self.PUBLIC, name, "public"), (self.PUBLIC / name).read_bytes())

    def test_the_private_render_is_the_work_rules_only(self):
        text = render(self.PUBLIC, "AGENTS.md", "private").decode()
        public = (self.PUBLIC / "AGENTS.md").read_text(encoding="utf-8")
        titles = [title for level, title in headings(text) if level == 2]
        every = [title for level, title in headings(public) if level == 2]
        self.assertEqual(titles, every[every.index("How work moves here"):])
        self.assertNotRegex(text, r"(?i)this repo(sitory)? is public")
        self.assertTrue(text.endswith(MARKER))
        # Exactly one line is lost from the rules: the public runners bullet.
        rules = public[public.index("## How work moves here\n"):].splitlines()
        kept = text[text.index("## How work moves here\n"):].splitlines()
        [runners] = [line for line in rules if line.startswith("- Runners: ")]
        self.assertEqual(kept, [line for line in rules if line != runners])

    def test_the_private_render_is_public_safe(self):
        scanner = SCRIPT.with_name("check_private_leaks.py")
        for name in ("AGENTS.md", "CLAUDE.md"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "render.md"
                path.write_bytes(render(self.PUBLIC, name, "private"))
                done = subprocess.run(
                    [sys.executable, str(scanner), "--text-file", str(path)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
