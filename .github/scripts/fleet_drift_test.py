#!/usr/bin/env python3
"""Fixture suite for fleet_drift.py (infra-public#167).

`fixtures/fleet_drift/` holds four small repos (`example__alpha` and so
on). alpha, beta and delta agree; gamma is behind on checkout, ruff and the
setup-uv `version:` input, ahead on python-version, and on `ubuntu-latest`
where the rest pin `ubuntu-24.04`. Only alpha and delta carry actionlint,
at different versions: the two-repo case.

Python stdlib only (unittest), matching the script.

Run: python3 .github/scripts/fleet_drift_test.py
"""

from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fleet_drift  # noqa: E402
from fleet_drift import (  # noqa: E402
    _compare_pin,
    PINS_FILE,
    Entry,
    GitHub,
    Occurrence,
    analyse,
    build_plan,
    compare,
    extract,
    fetch,
    fetch_pins,
    file_issues,
    main,
    read_pins,
    render_issue,
    repo_files,
    runner_compare,
    scan,
    settings,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fleet_drift"
CHECKOUT_V6 = "de0fac2e4500dabe0009e67214ff5f5447ce83dd"
CHECKOUT_V5 = "93cb6efe18208431cddfb8368fd83d5badbf9bfd"


def plan_for_fixtures():
    return build_plan(FIXTURES)


def entries_for(repo):
    _, occs = scan(FIXTURES)
    entries, ahead = analyse(settings(occs))
    return entries.get(repo, []), ahead


class Versions(unittest.TestCase):
    def test_numeric_order(self):
        self.assertEqual(compare("v5.0.1", "v6.0.2"), -1)
        self.assertEqual(compare("0.15.10", "0.9.5"), 1)
        self.assertEqual(compare("3.12", "3.12"), 0)

    def test_floating_tag_and_release_do_not_order(self):
        self.assertIsNone(compare("v5", "v5.0.0"))
        self.assertIsNone(compare(CHECKOUT_V5, CHECKOUT_V6))

    def test_runner_latest_does_not_order(self):
        self.assertIsNone(runner_compare("ubuntu-latest", "ubuntu-24.04"))
        self.assertEqual(runner_compare("ubuntu-22.04", "ubuntu-24.04"), -1)


class Extraction(unittest.TestCase):
    def test_every_setting_kind_is_read_with_its_line(self):
        text = (FIXTURES / "example__alpha/.github/workflows/ci.yml").read_text()
        got = {
            (o.key, o.value, o.line) for o in extract("example/alpha", "ci.yml", text)
        }
        self.assertEqual(
            got,
            {
                ("runner:ubuntu", "ubuntu-24.04", 5),
                ("action:actions/checkout", "v6.0.2", 8),
                ("action:actions/setup-python", "v6.3.0", 9),
                ("python-version", "3.12", 11),
                ("action:astral-sh/setup-uv", "v8.0.0", 12),
                ("with:astral-sh/setup-uv:version", "0.9.5", 14),
                ("tool:ruff", "0.15.10", 15),
                ("tool:actionlint", "1.7.8", 16),
            },
        )

    def test_local_actions_expressions_and_comments_are_skipped(self):
        text = (
            "jobs:\n"
            "  a:\n"
            "    runs-on: ${{ matrix.os }}\n"
            "    steps:\n"
            "      # - uses: actions/checkout@v1\n"
            "      - uses: ./.github/actions/setup\n"
            "      - uses: actions/setup-python@v6\n"
            "        with:\n"
            "          python-version: ${{ matrix.py }}\n"
            "      - name: unrelated\n"
            "        with:\n"
            "          version: 9.9.9\n"
        )
        got = [(o.key, o.value) for o in extract("r/x", "w.yml", text)]
        self.assertEqual(got, [("action:actions/setup-python", "v6")])

    def test_composite_action_files_are_read(self):
        _, occs = scan(FIXTURES)
        paths = {o.path for o in occs if o.repo == "example/beta"}
        self.assertIn(".github/actions/setup/action.yml", paths)


class Majority(unittest.TestCase):
    def test_report_lists_every_repo_value_and_the_majority_with_file_line(self):
        _, summary = plan_for_fixtures()
        row = next(
            line
            for line in summary.splitlines()
            if line.startswith("| `action:actions/checkout`")
        )
        self.assertIn("| `v6.0.2` |", row)
        for repo, value, where in [
            ("example/alpha", "v6.0.2", ".github/workflows/ci.yml:8"),
            ("example/beta", "v6.0.2", ".github/workflows/ci.yml:8"),
            ("example/delta", "v6.0.2", ".github/workflows/lint.yml:8"),
            ("example/gamma", "v5.0.1", ".github/workflows/ci.yml:8"),
        ]:
            self.assertIn(f"{repo}: `{value}` ({where})", row)

    def test_behind_repo_gets_one_issue_with_every_difference_and_the_exact_change(
        self,
    ):
        plan, _ = plan_for_fixtures()
        gamma = [i for i in plan["issues"] if i["repo"] == "example/gamma"]
        self.assertEqual(len(gamma), 1)
        body = gamma[0]["body"]
        self.assertIn(
            f"- [ ] `.github/workflows/ci.yml:8` `action:actions/checkout`: "
            f"`- uses: actions/checkout@{CHECKOUT_V5} # v5.0.1` -> "
            f"`- uses: actions/checkout@{CHECKOUT_V6} # v6.0.2`",
            body,
        )
        self.assertIn(
            "`- run: uv tool run ruff==0.14.0 check .` -> `- run: uv tool run ruff==0.15.10 check .`",
            body,
        )
        self.assertIn('`version: "0.8.0"` -> `version: "0.9.5"`', body)

    def test_newer_pin_is_never_asked_to_downgrade(self):
        entries, ahead = entries_for("example/gamma")
        self.assertNotIn("python-version", {e.occ.key for e in entries})
        self.assertIn(("python-version", "3.13"), {(s.key, o.value) for s, o in ahead})
        plan, summary = plan_for_fixtures()
        body = next(i["body"] for i in plan["issues"] if i["repo"] == "example/gamma")
        self.assertNotIn("python-version", body)
        self.assertIn(
            "ahead of the majority `3.12` with `3.13`; not asked to downgrade", summary
        )
        # The repos on the majority are not filed against for being behind gamma.
        self.assertEqual(plan["clean"], ["example/alpha", "example/beta"])

    def test_a_tie_never_suggests_the_older_value_to_the_newer_repo(self):
        texts = {
            "a": "      - run: uvx ruff@0.15.0 check .\n",
            "b": "      - run: uvx ruff@0.15.0 check .\n",
            "c": "      - run: uvx ruff@0.16.0 check .\n",
            "d": "      - run: uvx ruff@0.16.0 check .\n",
        }
        occs = [o for r, t in texts.items() for o in extract(f"x/{r}", "w.yml", t)]
        entries, _ = analyse(settings(occs))
        self.assertEqual(sorted(entries), ["x/a", "x/b"])
        self.assertTrue(
            all(e.kind == "judgment" and e.target == "0.16.0" for e in entries["x/a"])
        )


class JudgmentCalls(unittest.TestCase):
    def test_two_repo_difference_is_a_judgment_call_not_a_defect(self):
        entries, _ = entries_for("example/delta")
        self.assertEqual(
            [(e.kind, e.occ.key, e.target) for e in entries],
            [("judgment", "tool:actionlint", "1.7.8")],
        )
        self.assertIn("only two repos carry it", entries[0].change)
        alpha, _ = entries_for("example/alpha")
        self.assertEqual(alpha, [])
        plan, _ = plan_for_fixtures()
        body = next(i["body"] for i in plan["issues"] if i["repo"] == "example/delta")
        self.assertIn("## Judgment calls", body)
        self.assertNotIn("## Behind the majority", body)

    def test_values_that_do_not_order_are_judgment_calls(self):
        entries, _ = entries_for("example/gamma")
        runner = [e for e in entries if e.occ.key == "runner:ubuntu"]
        self.assertEqual([e.kind for e in runner], ["judgment"])


def write_fleet(root: Path, texts: dict[str, str]) -> None:
    """One `.github/workflows/ci.yml` per repo under root, as fetch lays them out."""
    for repo, text in texts.items():
        wf = root / repo.replace("/", "__", 1) / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text(text, encoding="utf-8")


class KeepMarker(unittest.TestCase):
    """`# fleet-drift: keep <reason>` settles a judgment call, never a defect."""

    RUNNER = "jobs:\n  a:\n    runs-on: {}\n"

    def test_marker_is_read_with_its_reason(self):
        text = self.RUNNER.format("ubuntu-24.04  # fleet-drift: keep pinned on purpose")
        (occ,) = extract("r/x", "w.yml", text)
        self.assertEqual((occ.value, occ.keep), ("ubuntu-24.04", "pinned on purpose"))
        (plain,) = extract("r/x", "w.yml", self.RUNNER.format("ubuntu-24.04"))
        self.assertEqual(plain.keep, "")

    def test_marked_judgment_call_is_dropped(self):
        texts = {
            "x/a": self.RUNNER.format("ubuntu-latest"),
            "x/b": self.RUNNER.format("ubuntu-latest"),
            "x/c": self.RUNNER.format("ubuntu-24.04  # fleet-drift: keep decided"),
        }
        occs = [o for r, t in texts.items() for o in extract(r, "w.yml", t)]
        entries, _ = analyse(settings(occs))
        self.assertEqual(entries, {})

    def test_marked_defect_is_still_reported(self):
        texts = {
            "x/a": "      - run: uvx ruff@0.15.10 check .\n",
            "x/b": "      - run: uvx ruff@0.15.10 check .\n",
            "x/c": "      - run: uvx ruff@0.14.0 check .  # fleet-drift: keep old\n",
        }
        occs = [o for r, t in texts.items() for o in extract(r, "w.yml", t)]
        entries, _ = analyse(settings(occs))
        self.assertEqual(
            [(e.kind, e.target) for e in entries["x/c"]], [("defect", "0.15.10")]
        )

    def test_marked_value_still_counts_toward_the_majority(self):
        texts = {
            "x/a": self.RUNNER.format("ubuntu-22.04  # fleet-drift: keep a"),
            "x/b": self.RUNNER.format("ubuntu-22.04  # fleet-drift: keep b"),
            "x/c": self.RUNNER.format("ubuntu-24.04"),
        }
        occs = [o for r, t in texts.items() for o in extract(r, "w.yml", t)]
        (s,) = settings(occs)
        self.assertEqual(s.majority, "ubuntu-22.04")

    def test_repo_with_only_marked_judgments_is_clean_and_its_issue_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_fleet(
                root,
                {
                    "x/a": self.RUNNER.format("ubuntu-latest"),
                    "x/b": self.RUNNER.format("ubuntu-latest"),
                    "x/c": self.RUNNER.format("ubuntu-24.04  # fleet-drift: keep x"),
                },
            )
            plan, _ = build_plan(root)
        self.assertEqual(plan["issues"], [])
        self.assertIn("x/c", plan["clean"])


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeAPI:
    """Records every request; answers from a table keyed by (method, path)."""

    def __init__(self, answers, on_call=None):
        self.answers = answers
        self.calls = []
        self._lock = threading.Lock()
        self._on_call = on_call

    def __call__(self, req, timeout):
        path = req.full_url.replace("https://api.github.com", "")
        body = json.loads(req.data) if req.data else None
        with self._lock:
            self.calls.append((req.get_method(), path, body, timeout))
        if self._on_call is not None:
            self._on_call(req.get_method(), path)
        ans = self.answers.get((req.get_method(), path.split("?")[0]))
        if isinstance(ans, Exception):
            raise ans
        return FakeResponse(json.dumps(ans).encode() if ans is not None else b"")


class Filing(unittest.TestCase):
    PLAN = {
        "repos": ["o/a", "o/b", "o/c"],
        "issues": [
            {"repo": "o/a", "title": "Fleet drift: o/a", "body": "A"},
            {"repo": "o/b", "title": "Fleet drift: o/b", "body": "B"},
        ],
        "clean": ["o/c"],
    }
    OPEN = [
        {"number": 7, "title": "Fleet drift: o/a"},
        {
            "number": 9,
            "title": "Fleet drift: o/c",
            "body": "- [x] `ci.yml:3` `k`: `1` -> `2`\n  Evidence: main has `2`\n",
        },
        {"number": 11, "title": "Fleet drift: o/z", "pull_request": {}},
    ]

    def api(self):
        exists = urllib.error.HTTPError("u", 422, "exists", {}, None)
        return FakeAPI(
            {
                ("GET", "/repos/t/r/issues"): self.OPEN,
                ("POST", "/repos/t/r/labels"): exists,
            }
        )

    def test_updates_existing_creates_missing_and_closes_clean(self):
        fake = self.api()
        with contextlib.redirect_stdout(io.StringIO()):
            file_issues(GitHub("tok", fake), self.PLAN, "t/r", dry_run=False)
        writes = [(m, p, b) for m, p, b, _ in fake.calls if m != "GET"]
        self.assertIn(("PATCH", "/repos/t/r/issues/7", {"body": "A"}), writes)
        self.assertIn(
            (
                "POST",
                "/repos/t/r/issues",
                {"title": "Fleet drift: o/b", "body": "B", "labels": ["fleet-drift"]},
            ),
            writes,
        )
        self.assertIn(
            (
                "PATCH",
                "/repos/t/r/issues/9",
                {"state": "closed", "state_reason": "completed"},
            ),
            writes,
        )
        self.assertTrue(all(t == 30 for *_, t in fake.calls))

    def test_dry_run_writes_nothing(self):
        fake = self.api()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            actions = file_issues(GitHub("tok", fake), self.PLAN, "t/r", dry_run=True)
        self.assertEqual({m for m, *_ in fake.calls}, {"GET"})
        self.assertEqual(
            actions,
            [
                "update #7 Fleet drift: o/a",
                "create Fleet drift: o/b",
                "close #9 Fleet drift: o/c",
            ],
        )


class OwnTicket(unittest.TestCase):
    """The program closes its ticket only when every box is ticked with proof,
    and a rewrite loses no box, no tick and no proof."""

    BOX = "`.github/workflows/ci.yml:3` `python-version`: `3.12` -> `3.13`"

    def run_on(self, body, *, issue_body=None, comments=None):
        plan = {"repos": ["o/a", "o/b"], "issues": [], "clean": ["o/a"]}
        if issue_body is not None:
            issue = {"repo": "o/a", "title": "Fleet drift: o/a", "body": issue_body}
            plan.update(issues=[issue], clean=[])
        fake = FakeAPI(
            {
                ("GET", "/repos/t/r/issues"): [
                    {"number": 7, "title": "Fleet drift: o/a", "body": body}
                ],
                ("GET", "/repos/t/r/issues/7/comments"): comments or [],
            }
        )
        with contextlib.redirect_stdout(io.StringIO()):
            file_issues(GitHub("tok", fake), plan, "t/r", dry_run=False)
        return [
            (m, p, b)
            for m, p, b, _ in fake.calls
            if m != "GET" and not p.endswith("/labels")
        ]

    def closes(self, body):
        return any((b or {}).get("state") == "closed" for *_, b in self.run_on(body))

    def test_closes_only_when_every_box_is_ticked_with_proof(self):
        proven = f"- [x] {self.BOX}\n  Evidence: main has `3.13`\n"
        self.assertTrue(self.closes(proven))
        self.assertTrue(self.closes(proven.replace("\n", "\r\n")))
        self.assertTrue(self.closes("## Judgment calls\n\n- `ci.yml:3` `k`: `1`\n"))
        for body in (
            f"- [ ] {self.BOX}\n",
            f"- [x] {self.BOX}\n",
            f"- [x] {self.BOX}\n  Evidence:\n",
            f"- [x] {self.BOX}\n\nEvidence: stands beside no box\n",
            f"{proven}- [ ] {self.BOX}\n",
            f"{proven}* [ ] a box in another list style\n",
            f"{proven}1. [ ] a numbered box\n",
            "",
            None,
        ):
            with self.subTest(body=body):
                self.assertFalse(self.closes(body))

    def test_an_open_box_is_named_in_one_comment_that_is_edited(self):
        first = self.run_on(f"- [ ] {self.BOX}\n")
        self.assertEqual(
            [(m, p) for m, p, _ in first], [("POST", "/repos/t/r/issues/7/comments")]
        )
        said = first[0][2]["body"]
        self.assertIn(self.BOX, said)
        self.assertNotIn("[ ]", said)
        comments = [{"id": 5, "body": "a person's words"}, {"id": 6, "body": said}]
        self.assertEqual(self.run_on(f"- [ ] {self.BOX}\n", comments=comments), [])
        done = f"- [x] {self.BOX}\n  Evidence: main has `3.13`\n"
        self.assertEqual(
            [(m, p) for m, p, _ in self.run_on(done, comments=comments)],
            [
                ("PATCH", "/repos/t/r/issues/comments/6"),
                ("PATCH", "/repos/t/r/issues/7"),
            ],
        )

    def rewritten(self, old, new):
        ((method, path, body),) = self.run_on(old, issue_body=new)
        self.assertEqual((method, path), ("PATCH", "/repos/t/r/issues/7"))
        return body["body"]

    def test_a_rewrite_keeps_every_box_tick_and_proof(self):
        done = "- [x] `a.yml:1` `k`: `1` -> `2`\n  Evidence: main has `2`"
        gone = "- [ ] `a.yml:9` `m`: `1` -> `2`"
        by_hand = "- [ ] a box a person wrote"
        entry = Entry(
            "defect", Occurrence("o/a", "z", "1", "z.yml", 4, ""), "2", "`1` -> `2`"
        )
        out = self.rewritten(
            "\n".join([done, gone, by_hand]), render_issue("o/a", [entry])
        )
        for kept in (done, gone, by_hand, "- [ ] `z.yml:4` `z`: `1` -> `2`"):
            self.assertIn(kept, out)
        self.assertIn(gone + "\n  Latest run: this setting no longer differs", out)
        self.assertEqual(out.count("## Behind the majority"), 1)
        self.assertEqual(self.rewritten(out, render_issue("o/a", [entry])), out)

    def test_a_setting_still_behind_keeps_its_box_and_says_the_new_reading(self):
        old = f"- [ ] {self.BOX}"
        new = "- [ ] `.github/workflows/ci.yml:8` `python-version`: `3.12` -> `3.14`"
        out = self.rewritten(old, f"## Behind the majority\n\n{new}\n\nend\n")
        self.assertIn(
            f"{old}\n  Latest run: `.github/workflows/ci.yml:8` `python-version`: "
            "`3.12` -> `3.14`",
            out,
        )
        self.assertEqual(out.count("- [ ]"), 1)

    def test_of_two_like_boxes_the_mended_one_is_the_one_that_waits(self):
        mended, behind = (f"- [ ] `ci.yml:{n}` `k`: `1` -> `2`" for n in (3, 9))
        out = self.rewritten(
            f"{mended}\n{behind}", f"## Behind the majority\n\n{behind}\n\nend\n"
        )
        self.assertIn(f"{mended}\n  Latest run: this setting no longer differs", out)
        self.assertIn(f"{behind}\n\nend", out)

    def test_a_setting_that_drifts_again_gets_a_new_box(self):
        old = f"- [x] {self.BOX}\n  Evidence: main has `3.13`"
        new = "- [ ] `.github/workflows/ci.yml:3` `python-version`: `3.13` -> `3.14`"
        out = self.rewritten(old, f"## Behind the majority\n\n{new}\n\nend\n")
        self.assertIn(old, out)
        self.assertIn(new, out)

    def test_old_boxes_stay_when_only_judgment_calls_are_left(self):
        entry = Entry(
            "judgment", Occurrence("o/a", "z", "1", "z.yml", 4, ""), "", "two values"
        )
        out = self.rewritten(f"- [ ] {self.BOX}", render_issue("o/a", [entry]))
        self.assertLess(out.index(self.BOX), out.index("## Judgment calls"))


class Client(unittest.TestCase):
    def test_only_api_paths_are_opened(self):
        fake = FakeAPI({})
        for bad in ("file:///etc/passwd", "https://example.com/x", "repos/o/a"):
            with self.assertRaises(ValueError):
                GitHub("tok", fake).call("GET", bad)
        self.assertEqual(fake.calls, [])


class Fetching(unittest.TestCase):
    def test_fetch_copies_only_workflow_and_action_files_read_only(self):
        content = base64.b64encode(b"name: ci\n").decode()
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {
                            "type": "blob",
                            "path": ".github/workflows/ci.yml",
                            "sha": "s1",
                        },
                        {
                            "type": "blob",
                            "path": ".github/actions/setup/action.yml",
                            "sha": "s2",
                        },
                        {"type": "blob", "path": "src/app.py", "sha": "s3"},
                        {
                            "type": "blob",
                            "path": ".github/workflows/nested/x.yml",
                            "sha": "s4",
                        },
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": content},
                ("GET", "/repos/o/a/git/blobs/s2"): {"content": content},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
            got = sorted(
                p.relative_to(tmp).as_posix()
                for p in Path(tmp).rglob("*")
                if p.is_file()
            )
        self.assertEqual(
            got,
            ["o__a/.github/actions/setup/action.yml", "o__a/.github/workflows/ci.yml"],
        )
        self.assertEqual({m for m, *_ in fake.calls}, {"GET"})

    def test_fetch_downloads_blobs_concurrently_with_deterministic_output(self):
        c1 = base64.b64encode(b"name: ci\n").decode()
        c2 = base64.b64encode(b"name: lint\n").decode()
        c3 = base64.b64encode(b"name: setup\n").decode()
        barrier = threading.Barrier(2, timeout=5)

        def on_call(_method, path):
            if path.endswith(("/blobs/s1", "/blobs/s2")):
                barrier.wait()

        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {
                            "type": "blob",
                            "path": ".github/workflows/lint.yml",
                            "sha": "s2",
                        },
                        {
                            "type": "blob",
                            "path": ".github/workflows/ci.yml",
                            "sha": "s1",
                        },
                    ]
                },
                ("GET", "/repos/o/b"): {"default_branch": "main"},
                ("GET", "/repos/o/b/git/trees/main"): {
                    "tree": [
                        {
                            "type": "blob",
                            "path": ".github/actions/setup/action.yml",
                            "sha": "s3",
                        },
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": c1},
                ("GET", "/repos/o/a/git/blobs/s2"): {"content": c2},
                ("GET", "/repos/o/b/git/blobs/s3"): {"content": c3},
            },
            on_call=on_call,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fetch(GitHub("tok", fake), ["o/a", "o/b"], root)
            got = {
                p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
                for p in sorted(root.rglob("*"))
                if p.is_file()
            }
        self.assertEqual(
            got,
            {
                "o__a/.github/workflows/ci.yml": "name: ci\n",
                "o__a/.github/workflows/lint.yml": "name: lint\n",
                "o__b/.github/actions/setup/action.yml": "name: setup\n",
            },
        )

    def test_fetch_propagates_blob_errors_cleanly(self):
        c1 = base64.b64encode(b"name: ci\n").decode()
        boom = urllib.error.HTTPError("u", 500, "Server Error", {}, None)
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {
                            "type": "blob",
                            "path": ".github/workflows/ci.yml",
                            "sha": "s1",
                        },
                        {
                            "type": "blob",
                            "path": ".github/workflows/lint.yml",
                            "sha": "s2",
                        },
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": c1},
                ("GET", "/repos/o/a/git/blobs/s2"): boom,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
        self.assertEqual(ctx.exception.code, 500)
        ctx.exception.close()


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


class Workflows(unittest.TestCase):
    def test_reusable_runs_fetch_report_then_file_and_honours_dry_run(self):
        text = (WORKFLOWS / "_reusable.fleet-drift.yml").read_text()
        order = [text.index(f"fleet_drift.py {cmd}") for cmd in ("fetch", "report")]
        order.append(text.index('"${args[@]}"'))
        self.assertEqual(order, sorted(order))
        self.assertIn("args=(file --plan", text)
        self.assertIn(
            'if [ "$DRY_RUN" = "true" ]; then\n            args+=(--dry-run)', text
        )
        self.assertIn("GH_TOKEN: ${{ secrets.token || github.token }}", text)

    def test_self_run_is_a_dry_run_on_pull_requests(self):
        text = (WORKFLOWS / "self-fleet-drift.yml").read_text()
        self.assertIn("uses: ./.github/workflows/_reusable.fleet-drift.yml", text)
        self.assertIn("dry-run: ${{ github.event_name == 'pull_request' }}", text)
        self.assertIn('cron: "0 13 * * 1"', text)


class Cli(unittest.TestCase):
    def test_report_then_dry_run_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, summary = Path(tmp) / "plan.json", Path(tmp) / "summary.md"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(
                        [
                            "report",
                            "--root",
                            str(FIXTURES),
                            "--plan",
                            str(plan),
                            "--summary",
                            str(summary),
                        ]
                    ),
                    0,
                )
            data = json.loads(plan.read_text())
            self.assertEqual(
                [i["title"] for i in data["issues"]],
                ["Fleet drift: example/delta", "Fleet drift: example/gamma"],
            )
            self.assertTrue(summary.read_text().isascii())
            fake = FakeAPI({("GET", "/repos/t/r/issues"): []})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(
                    ["file", "--plan", str(plan), "--issue-repo", "t/r", "--dry-run"],
                    opener=fake,
                )
            self.assertIn(
                "dry run: would create Fleet drift: example/gamma", out.getvalue()
            )
            self.assertEqual({m for m, *_ in fake.calls}, {"GET"})

    def test_bad_repo_name_is_refused(self):
        with self.assertRaises(SystemExit):
            main(["fetch", "--repos", "not-a-repo", "--out", "x"])


REPO_ROOT = Path(__file__).resolve().parents[2]


class OwnPins(unittest.TestCase):
    """This repo's own workflows sit at the fleet majority (infra-public#174).

    The weekly report filed every `actions/checkout` pin here as behind the
    fleet at v5.0.1 while the fleet ran v6.0.2. Read the pins the same way
    the report does, so a pin that slides back is caught in CI, not a week
    later in a drift issue.
    """

    def test_checkout_is_at_least_the_fleet_majority(self):
        files = repo_files(REPO_ROOT)
        self.assertTrue(files, "no workflow files found under the repo root")
        behind = []
        for f in files:
            rel = f.relative_to(REPO_ROOT).as_posix()
            for occ in extract("self", rel, f.read_text(encoding="utf-8")):
                if occ.key != "action:actions/checkout":
                    continue
                if occ.ref != CHECKOUT_V6 and compare(occ.value, "v6.0.2") != 1:
                    behind.append(f"{rel}:{occ.line} {occ.value}")
        self.assertEqual(behind, [])


# infra-public#204: three repos check the canonical hygiene linter out at
# three different SHAs through `with: ref:`, and the report could not see it.
LINTER_REPO = "quadseven/infra-public"
SHA_NEW = "a1" * 20
SHA_MID = "b2" * 20
SHA_OLD = "c3" * 20
SHA_HEAD = "d4" * 20


def hygiene_workflow(ref: str, keep: str = "") -> str:
    return (
        "jobs:\n"
        "  hygiene:\n"
        "    runs-on: ubuntu-24.04\n"
        "    steps:\n"
        f"      - uses: actions/checkout@{CHECKOUT_V6} # v6.0.2\n"
        "        with:\n"
        f"          repository: {LINTER_REPO}\n"
        f"          ref: {ref}{keep}\n"
        "          path: _hygiene\n"
        "      - run: python3 _hygiene/.github/scripts/workflow_hygiene.py\n"
    )


def fleet_of(root: Path, refs: dict[str, str]) -> None:
    for repo, ref in refs.items():
        wf = root / repo.replace("/", "__") / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "check.workflow-hygiene.yml").write_text(hygiene_workflow(ref))


ALLOWED_FIXTURE_REPOS = frozenset({"o/alpha", "o/beta", "o/gamma", "o/delta"})
THREE_PINS = {"o/alpha": SHA_NEW, "o/beta": SHA_OLD, "o/gamma": SHA_MID}


class CrossRepoRefPins(unittest.TestCase):
    def test_ref_of_a_cross_repo_checkout_is_read_as_a_pin(self):
        got = [
            (o.key, o.value, o.line)
            for o in extract("r/x", "w.yml", hygiene_workflow(SHA_OLD))
        ]
        self.assertIn((f"pin:{LINTER_REPO}", SHA_OLD, 8), got)

    def test_repository_after_ref_is_still_read(self):
        text = hygiene_workflow(SHA_OLD).replace(
            f"          repository: {LINTER_REPO}\n          ref: {SHA_OLD}\n",
            f"          ref: {SHA_OLD}\n          repository: {LINTER_REPO}\n",
        )
        got = [(o.key, o.value, o.line) for o in extract("r/x", "w.yml", text)]
        self.assertIn((f"pin:{LINTER_REPO}", SHA_OLD, 7), got)

    def test_own_repo_ref_and_expressions_are_not_pins(self):
        text = (
            "jobs:\n"
            "  a:\n"
            "    steps:\n"
            "      - uses: actions/checkout@v6\n"
            "        with:\n"
            "          ref: ${{ github.head_ref }}\n"
            "      - uses: actions/checkout@v6\n"
            "        with:\n"
            "          repository: o/other\n"
            "          ref: ${{ inputs.sha }}\n"
            "      - uses: actions/checkout@v6\n"
            "        with:\n"
            f"          ref: {SHA_OLD}\n"
            "      - name: next step\n"
            "        with:\n"
            "          repository: o/other\n"
        )
        got = [o.key for o in extract("r/x", "w.yml", text)]
        self.assertFalse([k for k in got if k.startswith("pin:")], got)

    def test_without_head_data_every_differing_pin_is_named(self):
        # Three bare SHAs do not order, so with no head read each repo still
        # gets a judgment call naming its pin; before #204 none was reported.
        with tempfile.TemporaryDirectory() as tmp:
            fleet_of(Path(tmp), THREE_PINS)
            plan, summary = build_plan(Path(tmp))
        self.assertEqual(
            sorted(i["repo"] for i in plan["issues"]),
            ["o/alpha", "o/beta", "o/gamma"],
        )
        for sha in (SHA_NEW, SHA_MID, SHA_OLD):
            self.assertIn(sha, summary)

    def test_pins_behind_the_pinned_repos_head_are_defects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet_of(root, THREE_PINS)
            (root / PINS_FILE).write_text(
                json.dumps(
                    {
                        LINTER_REPO: {
                            "head": SHA_HEAD,
                            "behind_by": {SHA_NEW: 0, SHA_MID: 22, SHA_OLD: 31},
                        }
                    }
                )
            )
            _, occs = scan(root)
            entries, _ = analyse(settings(occs), read_pins(root))
        self.assertNotIn("o/alpha", entries)
        for repo, sha, n in (("o/beta", SHA_OLD, 31), ("o/gamma", SHA_MID, 22)):
            (e,) = entries[repo]
            self.assertEqual(e.kind, "defect")
            self.assertEqual(e.target, SHA_HEAD)
            self.assertIn(f"{n} commit(s) behind {LINTER_REPO}", e.change)
            self.assertIn(f"`ref: {SHA_HEAD}`", e.change)
            self.assertIn(f"`ref: {sha}`", e.change)

    def entries_for(self, workflow: str, changed: dict | None) -> dict:
        reading = {"head": SHA_HEAD, "behind_by": {SHA_OLD: 8}}
        if changed is not None:
            reading["changed"] = changed
        occs = extract("o/alpha", ".github/workflows/h.yml", workflow)
        entries, _ = analyse(settings(occs), {LINTER_REPO: reading})
        return entries

    def test_a_pin_is_behind_only_when_a_file_it_uses_changed(self):
        # infra-public#230: the report named a pin after every commit of the
        # library, though the linter itself had not changed.
        linter = ".github/scripts/workflow_hygiene.py"
        other = {SHA_OLD: ["AGENTS.md", ".github/scripts/leak_scan_steps_test.py"]}
        text = hygiene_workflow(SHA_OLD)
        self.assertEqual(self.entries_for(text, other), {})
        (e,) = self.entries_for(text, {SHA_OLD: ["AGENTS.md", linter]})["o/alpha"]
        self.assertEqual((e.kind, e.target), ("defect", SHA_HEAD))

    def test_an_unknown_file_list_or_use_still_counts_every_commit(self):
        other = {SHA_OLD: ["AGENTS.md"]}
        text = hygiene_workflow(SHA_OLD)
        for name, workflow, changed in (
            ("the reply had no full list", text, None),
            ("a folder only", text.replace("workflow_hygiene.py", ""), other),
            ("no path", text.replace("          path: _hygiene\n", ""), other),
        ):
            with self.subTest(name):
                (e,) = self.entries_for(workflow, changed)["o/alpha"]
                self.assertEqual(e.kind, "defect")

    def test_the_file_is_found_beside_a_line_that_names_only_its_folder(self):
        text = hygiene_workflow(SHA_OLD).replace(
            "      - run: python3 _hygiene/.github/scripts/workflow_hygiene.py\n",
            "      - run: |\n"
            "          python3 -B - _hygiene/.github/scripts <<'PY'\n"
            "          out=$(python3 _hygiene/.github/scripts/workflow_hygiene.py)\n",
        )
        (pin,) = [o for o in extract("o/a", "w.yml", text) if o.key.startswith("pin:")]
        self.assertEqual(pin.used, (".github/scripts/workflow_hygiene.py",))

    def test_a_compare_reply_gives_its_files_unless_it_may_be_cut(self):
        path = f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"
        few = [
            {"filename": "b.py", "status": "renamed", "previous_filename": "a.py"},
            {"filename": "c.md", "status": "modified"},
        ]
        many = [{"filename": f"f{i}", "status": "added"} for i in range(300)]
        for files, want in ((few, ["a.py", "b.py", "c.md"]), (many, None)):
            with self.subTest(len(files)):
                reply = {"status": "ahead", "ahead_by": 8, "files": files}
                api = GitHub("tok", FakeAPI({("GET", path): reply}))
                got = _compare_pin(api, LINTER_REPO, SHA_OLD, SHA_HEAD)
                self.assertEqual(got, (8, want))

    def test_the_linter_reads_no_other_module_of_this_repo(self):
        # Its users name this one file, so a helper beside it would change
        # under their pins without the report seeing it.
        here = Path(__file__).resolve().parent
        tree = ast.parse((here / "workflow_hygiene.py").read_text(encoding="utf-8"))
        names = {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
        }
        names |= {
            n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
        }
        self.assertIn("re", names)
        beside = {p.stem for p in here.glob("*.py")}
        self.assertEqual({n.split(".")[0] for n in names} & beside, set())

    def test_three_pins_uses_only_generic_placeholder_repos(self):
        disallowed = sorted(set(THREE_PINS) - ALLOWED_FIXTURE_REPOS)
        self.assertEqual(
            disallowed,
            [],
            f"THREE_PINS must use only approved generic placeholder repos "
            f"({sorted(ALLOWED_FIXTURE_REPOS)}); found {disallowed}",
        )

    def test_kept_pin_behind_head_is_still_a_defect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / "o__a" / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "h.yml").write_text(
                hygiene_workflow(SHA_OLD, "  # fleet-drift: keep frozen")
            )
            pins = {LINTER_REPO: {"head": SHA_HEAD, "behind_by": {SHA_OLD: 3}}}
            _, occs = scan(root)
            entries, _ = analyse(settings(occs), pins)
        self.assertEqual([e.kind for e in entries["o/a"]], ["defect"])

    def test_fetch_records_how_far_each_pin_is_behind_head(self):
        text = base64.b64encode(hygiene_workflow(SHA_OLD).encode()).decode()
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {
                            "type": "blob",
                            "path": ".github/workflows/h.yml",
                            "sha": "s1",
                        }
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": text},
                ("GET", f"/repos/{LINTER_REPO}"): {"default_branch": "main"},
                ("GET", f"/repos/{LINTER_REPO}/commits/main"): {"sha": SHA_HEAD},
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"): {
                    "status": "ahead",
                    "ahead_by": 31,
                },
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
            pins = read_pins(Path(tmp))
        self.assertEqual(
            pins, {LINTER_REPO: {"head": SHA_HEAD, "behind_by": {SHA_OLD: 31}}}
        )
        self.assertEqual({m for m, *_ in fake.calls}, {"GET"})

    def test_a_pin_that_is_not_an_ancestor_of_head_is_left_to_judgment(self):
        text = base64.b64encode(hygiene_workflow(SHA_OLD).encode()).decode()
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {"type": "blob", "path": ".github/workflows/h.yml", "sha": "s1"}
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": text},
                ("GET", f"/repos/{LINTER_REPO}"): {"default_branch": "main"},
                ("GET", f"/repos/{LINTER_REPO}/commits/main"): {"sha": SHA_HEAD},
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"): {
                    "status": "diverged",
                    "ahead_by": 4,
                },
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
            pins = read_pins(Path(tmp))
        self.assertEqual(pins, {LINTER_REPO: {"head": SHA_HEAD, "behind_by": {}}})

    def test_an_unreadable_pinned_repo_does_not_fail_the_fetch(self):
        text = base64.b64encode(hygiene_workflow(SHA_OLD).encode()).decode()
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {"type": "blob", "path": ".github/workflows/h.yml", "sha": "s1"}
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": text},
                ("GET", f"/repos/{LINTER_REPO}"): urllib.error.HTTPError(
                    "u", 404, "Not Found", {}, None
                ),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
            self.assertEqual(read_pins(Path(tmp)), {})
        self.assertIn(LINTER_REPO, err.getvalue())

    def test_fetch_pins_compares_concurrently_with_deterministic_output(self):
        barrier = threading.Barrier(2, timeout=5)

        def on_call(_method, path):
            if "/compare/" in path:
                barrier.wait()

        fake = FakeAPI(
            {
                ("GET", f"/repos/{LINTER_REPO}"): {"default_branch": "main"},
                ("GET", f"/repos/{LINTER_REPO}/commits/main"): {"sha": SHA_HEAD},
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"): {
                    "status": "ahead",
                    "ahead_by": 31,
                },
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_MID}...{SHA_HEAD}"): {
                    "status": "ahead",
                    "ahead_by": 22,
                },
            },
            on_call=on_call,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet_of(root, {"o/a": SHA_OLD, "o/b": SHA_MID})
            fetch_pins(GitHub("tok", fake), root)
            raw = (root / PINS_FILE).read_text(encoding="utf-8")
            pins = read_pins(root)
        expected = {
            LINTER_REPO: {
                "head": SHA_HEAD,
                "behind_by": {SHA_MID: 22, SHA_OLD: 31},
            }
        }
        self.assertEqual(pins, expected)
        self.assertEqual(raw, json.dumps(expected, indent=2, sort_keys=True) + "\n")

    def test_fetch_pins_propagates_unexpected_compare_errors(self):
        fake = FakeAPI(
            {
                ("GET", f"/repos/{LINTER_REPO}"): {"default_branch": "main"},
                ("GET", f"/repos/{LINTER_REPO}/commits/main"): {"sha": SHA_HEAD},
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"): (
                    RuntimeError("boom")
                ),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet_of(root, {"o/a": SHA_OLD})
            with self.assertRaises(RuntimeError):
                fetch_pins(GitHub("tok", fake), root)


def rate_limited(code=429, headers=None, reason="Too Many Requests"):
    return urllib.error.HTTPError("u", code, reason, headers or {}, None)


class SequencedAPI(FakeAPI):
    """FakeAPI whose answer for a key may be a list consumed one call at a time."""

    def __init__(self, answers, sequences):
        super().__init__(answers)
        self.sequences = {k: list(v) for k, v in sequences.items()}

    def __call__(self, req, timeout):
        key = (req.get_method(), req.full_url.replace("https://api.github.com", ""))
        with self._lock:
            seq = self.sequences.get(key)
            nxt = seq.pop(0) if seq else None
        if nxt is None:
            return super().__call__(req, timeout)
        with self._lock:
            self.calls.append((key[0], key[1], None, timeout))
        if isinstance(nxt, Exception):
            raise nxt
        return FakeResponse(json.dumps(nxt).encode())


class RateLimits(unittest.TestCase):
    def test_429_with_retry_after_is_retried_then_succeeds(self):
        fake = SequencedAPI(
            {},
            {
                ("GET", "/repos/o/a"): [
                    rate_limited(429, {"Retry-After": "7"}),
                    {"default_branch": "main"},
                ]
            },
        )
        waits = []
        with contextlib.redirect_stderr(io.StringIO()):
            got = GitHub("tok", fake, sleep=waits.append).call("GET", "/repos/o/a")
        self.assertEqual(got, {"default_branch": "main"})
        self.assertEqual(waits, [7.0])
        self.assertEqual(len(fake.calls), 2)

    def test_403_rate_limit_waits_for_reset_capped(self):
        reset = str(int(time.time()) + 3600)
        err = rate_limited(
            403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}, "Forbidden"
        )
        fake = SequencedAPI({}, {("GET", "/repos/o/a"): [err, {"ok": 1}]})
        waits = []
        with contextlib.redirect_stderr(io.StringIO()):
            GitHub("tok", fake, sleep=waits.append).call("GET", "/repos/o/a")
        self.assertEqual(waits, [float(fleet_drift.RATE_LIMIT_MAX_WAIT)])

    def test_retries_are_bounded_then_the_error_is_raised(self):
        fake = FakeAPI({("GET", "/repos/o/a"): rate_limited(429, {"Retry-After": "1"})})
        waits = []
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(urllib.error.HTTPError):
                GitHub("tok", fake, sleep=waits.append).call("GET", "/repos/o/a")
        self.assertEqual(len(waits), fleet_drift.RATE_LIMIT_RETRIES)
        self.assertEqual(len(fake.calls), fleet_drift.RATE_LIMIT_RETRIES + 1)

    def test_a_permission_403_is_not_retried(self):
        fake = FakeAPI({("GET", "/repos/o/a"): rate_limited(403, {}, "Forbidden")})
        waits = []
        with self.assertRaises(urllib.error.HTTPError):
            GitHub("tok", fake, sleep=waits.append).call("GET", "/repos/o/a")
        self.assertEqual(waits, [])
        self.assertEqual(len(fake.calls), 1)

    def test_a_rate_limited_pin_compare_fails_the_run_not_drops_the_target(self):
        fake = FakeAPI(
            {
                ("GET", f"/repos/{LINTER_REPO}"): {"default_branch": "main"},
                ("GET", f"/repos/{LINTER_REPO}/commits/main"): {"sha": SHA_HEAD},
                ("GET", f"/repos/{LINTER_REPO}/compare/{SHA_OLD}...{SHA_HEAD}"): (
                    rate_limited(403, {"x-ratelimit-remaining": "0"}, "Forbidden")
                ),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet_of(root, {"o/a": SHA_OLD})
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    fetch_pins(GitHub("tok", fake, sleep=lambda _s: None), root)
            self.assertFalse((root / PINS_FILE).exists())
        self.assertEqual(ctx.exception.code, 403)

    def test_a_rate_limited_pin_head_read_fails_the_run_not_drops_the_target(self):
        fake = FakeAPI(
            {
                ("GET", f"/repos/{LINTER_REPO}"): rate_limited(
                    429, {"Retry-After": "1"}
                ),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet_of(root, {"o/a": SHA_OLD})
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(urllib.error.HTTPError):
                    fetch_pins(GitHub("tok", fake, sleep=lambda _s: None), root)
            self.assertFalse((root / PINS_FILE).exists())


class Workers(unittest.TestCase):
    def test_fetch_uses_four_workers(self):
        self.assertEqual(fleet_drift.FETCH_WORKERS, 4)
        seen = []
        real = fleet_drift.concurrent.futures.ThreadPoolExecutor

        def spy(max_workers):
            seen.append(max_workers)
            return real(max_workers=max_workers)

        content = base64.b64encode(b"name: ci\n").decode()
        fake = FakeAPI(
            {
                ("GET", "/repos/o/a"): {"default_branch": "main"},
                ("GET", "/repos/o/a/git/trees/main"): {
                    "tree": [
                        {"type": "blob", "path": ".github/workflows/c.yml", "sha": "s1"}
                    ]
                },
                ("GET", "/repos/o/a/git/blobs/s1"): {"content": content},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                fleet_drift.concurrent.futures, "ThreadPoolExecutor", spy
            ):
                fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
        self.assertEqual(seen, [4])

    def test_first_failure_cancels_queued_blob_fetches(self):
        release = threading.Event()
        tree = [
            {
                "type": "blob",
                "path": f".github/workflows/w{i:02d}.yml",
                "sha": f"s{i:02d}",
            }
            for i in range(20)
        ]
        content = base64.b64encode(b"name: ci\n").decode()
        answers = {
            ("GET", "/repos/o/a"): {"default_branch": "main"},
            ("GET", "/repos/o/a/git/trees/main"): {"tree": tree},
            ("GET", "/repos/o/a/git/blobs/s00"): RuntimeError("boom"),
        }
        for i in range(1, 20):
            answers[("GET", f"/repos/o/a/git/blobs/s{i:02d}")] = {"content": content}

        def on_call(_method, path):
            if path.endswith("/blobs/s00"):
                threading.Timer(0.2, release.set).start()
            elif "/blobs/" in path:
                release.wait(5)

        fake = FakeAPI(answers, on_call=on_call)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                fetch(GitHub("tok", fake), ["o/a"], Path(tmp))
        blobs = [p for _, p, *_ in fake.calls if "/blobs/" in p]
        self.assertLess(len(blobs), 20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
