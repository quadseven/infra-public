"""Fixtures for the reusable docs check (_reusable.template-drift.yml)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
