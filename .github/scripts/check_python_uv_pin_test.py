#!/usr/bin/env python3
"""check.python.yml pins uv and a setup-uv that retries its manifest read
(infra-public#216).

`Set up uv` failed with `fetch failed` when one request for the uv version
manifest dropped. The step passed no `version:`, so setup-uv resolved
`latest`, and the pinned setup-uv (fac544c0, v8.2.0) read the manifest once,
from one URL, with a 5 s timeout and no retry.

An exact `version:` alone does not avoid the read: every setup-uv release
reads the manifest to find the download URL. v10.4.0 makes the read
tolerate a blip (3 attempts with backoff on the Astral mirror, then the
GitHub copy). So the step needs both: an exact uv version and a setup-uv
listed in RETRYING_SETUP_UV.

To allow a new setup-uv sha: confirm its src/download/manifest.ts retries
the manifest fetch (MANIFEST_FETCH_ATTEMPTS) and falls back to
GITHUB_VERSIONS_MANIFEST_URL, then add it below with its tag.

Python stdlib only, so no yaml: the checks read the two blocks by indent.

Run: python3 .github/scripts/check_python_uv_pin_test.py
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "check.python.yml"
)

# setup-uv shas whose manifest read retries and falls back to a second URL.
RETRYING_SETUP_UV = {
    "1db35dd8eee11c5894872e0b383ae6c406cf738d",  # v10.4.0
}

EXACT_VERSION = re.compile(r"^\d+\.\d+\.\d+$")


def block(text: str, header: str) -> str:
    """The lines under `header` until the next line at or above its indent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.rstrip() == header:
            indent = len(line) - len(line.lstrip())
            out = []
            for nxt in lines[i + 1 :]:
                if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                out.append(nxt)
            return "\n".join(out)
    return ""


def uv_version_default(text: str) -> str | None:
    m = re.search(
        r'^\s*default:\s*"?([^"\n]*)"?\s*$', block(text, "      uv-version:"), re.M
    )
    return m.group(1) if m else None


def setup_uv_step(text: str) -> str:
    """The `Set up uv` step, from its `- name:` line to the next step."""
    m = re.search(
        r'^      - name: "Set up uv"\n(.*?)(?=^      - |\Z)', text, re.M | re.S
    )
    return m.group(1) if m else ""


def problems(text: str) -> list[str]:
    out = []
    default = uv_version_default(text)
    if default is None:
        out.append("no uv-version input with a default")
    elif not EXACT_VERSION.match(default):
        out.append(f"uv-version default {default!r} is not an exact version")
    step = setup_uv_step(text)
    if not step:
        return out + ["no `Set up uv` step"]
    pin = re.search(r"uses:\s*astral-sh/setup-uv@([0-9a-f]+)", step)
    if not pin or pin.group(1) not in RETRYING_SETUP_UV:
        out.append(
            f"setup-uv pin {pin.group(1) if pin else None} does not retry its manifest read"
        )
    if not re.search(
        r"^\s*version:\s*\$\{\{\s*inputs\.uv-version\s*\}\}\s*$", step, re.M
    ):
        out.append("`Set up uv` does not pass inputs.uv-version as version:")
    return out


OLD_STEP = """      uv-version-is-missing: {}
    steps:
      - name: "Set up uv"
        timeout-minutes: 5
        uses: astral-sh/setup-uv@fac544c07dec837d0ccb6301d7b5580bf5edae39  # v8
        with:
          enable-cache: true
      - name: "Install dependencies"
"""


class CheckPythonPinsUv(unittest.TestCase):
    def test_the_workflow_has_no_problems(self) -> None:
        self.assertEqual(problems(WORKFLOW.read_text()), [])

    def test_the_default_is_an_exact_version(self) -> None:
        # Non-vacuous: the parser must find the real default.
        self.assertRegex(uv_version_default(WORKFLOW.read_text()) or "", EXACT_VERSION)


class TheGuardCanFail(unittest.TestCase):
    def test_the_pre_fix_step_is_rejected(self) -> None:
        found = problems(OLD_STEP)
        self.assertEqual(len(found), 3, found)

    def test_a_range_default_is_rejected(self) -> None:
        text = WORKFLOW.read_text().replace(
            'default: "0.11.30"', 'default: ">=0.11"', 1
        )
        self.assertIn("is not an exact version", " ".join(problems(text)))

    def test_dropping_the_version_line_is_rejected(self) -> None:
        text = WORKFLOW.read_text().replace("version: ${{ inputs.uv-version }}", "", 1)
        self.assertEqual(
            problems(text), ["`Set up uv` does not pass inputs.uv-version as version:"]
        )


if __name__ == "__main__":
    unittest.main()
