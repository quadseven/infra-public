"""Allowlist placeholder hygiene guard for spark_cave docstrings and tests.

Ensures public docstrings and test fixtures use only approved generic
placeholders for environment prefixes, S3 buckets, FIFO queue URLs, personas,
and consumer helper names, without embedding any private identifiers in the
guard itself.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = PACKAGE_ROOT / "spark_cave"
TESTS_DIR = PACKAGE_ROOT / "tests"
SELF_PATH = Path(__file__).resolve()

ALLOWED_ENV_PREFIXES = frozenset(
    {"APP", "APP_SECONDARY", "DEMO", "EXAMPLE", "TEST", "THIRD", "ALPHA", "BETA"}
)
ALLOWED_BUCKETS = frozenset(
    {
        "b",
        "B",
        "bucket",
        "example-cave-payloads",
        "demo-cave-payloads",
        "test-cave-payloads",
        "attacker-bucket",
    }
)
ALLOWED_FIFO_QUEUES = frozenset(
    {
        "x",
        "jobs",
        "results",
        "example-jobs",
        "example-results",
        "demo-jobs",
        "demo-results",
        "secondary",
        "secondary-jobs",
        "secondary-results",
        "third",
        "third-jobs",
        "third-results",
        "alpha",
        "beta",
    }
)
ALLOWED_PERSONAS = frozenset(
    {
        "persona",
        "some-persona",
        "other-persona",
        "other",
        "demo-persona",
        "secondary-persona",
        "third-persona",
        "throwaway",
        "code-review",
        "doc-summary",
        "alpha",
        "beta",
    }
)

_ENV_PATTERNS = (
    re.compile(r"(?<![A-Z0-9_<])([A-Z][A-Z0-9_]*)_CAVE_ENABLED\b"),
    re.compile(r"\bSPARK_CAVE_([A-Z][A-Z0-9_]*)_JOBS_QUEUE_URL\b"),
    re.compile(r"\bSPARK_CAVE_([A-Z][A-Z0-9_]*)_RESULTS_QUEUE_URL\b"),
    re.compile(r"\bSPARK_CAVE_([A-Z][A-Z0-9_]*)_PAYLOAD_BUCKET\b"),
)
_FIFO_URL_RE = re.compile(r"https?://[^\s\"'`]+/([^/\s\"'`]+)\.fifo\b")
_FORBIDDEN_HELPER_RE = re.compile(r"\b[a-z0-9_]*" + "cave" + r"_tail[a-z0-9_]*\b", re.IGNORECASE)


def _iter_docstrings(tree: ast.AST) -> list[tuple[int, str]]:
    docs: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                lineno = getattr(node, "lineno", 1)
                docs.append((lineno, doc))
    return docs


def _iter_comments(source: str) -> list[tuple[int, str]]:
    comments: list[tuple[int, str]] = []
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for tok_type, tok_str, (lineno, _), _, _ in tokens:
        if tok_type == tokenize.COMMENT:
            comments.append((lineno, tok_str))
    return comments


def _iter_string_literals(tree: ast.AST) -> list[tuple[int, str]]:
    strings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.append((node.lineno, node.value))
    return strings


def _iter_identifiers(tree: ast.AST) -> list[tuple[int, str]]:
    names: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append((node.lineno, node.name))
        elif isinstance(node, ast.Name):
            names.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            names.append((node.lineno, node.attr))
    return names


def _check_text_tokens(label: str, lineno: int, text: str) -> list[str]:
    violations: list[str] = []
    for pattern in _ENV_PATTERNS:
        for match in pattern.finditer(text):
            prefix = match.group(1)
            if prefix not in ALLOWED_ENV_PREFIXES:
                violations.append(
                    f"{label}:{lineno}: unapproved env prefix {prefix!r} in {match.group(0)!r}; "
                    f"use one of {sorted(ALLOWED_ENV_PREFIXES)}"
                )
    for match in _FIFO_URL_RE.finditer(text):
        queue_name = match.group(1)
        if queue_name not in ALLOWED_FIFO_QUEUES:
            violations.append(
                f"{label}:{lineno}: unapproved FIFO queue {queue_name!r} in {match.group(0)!r}; "
                f"use one of {sorted(ALLOWED_FIFO_QUEUES)}"
            )
    for match in _FORBIDDEN_HELPER_RE.finditer(text):
        violations.append(
            f"{label}:{lineno}: forbidden consumer helper name {match.group(0)!r}; use generic terminology"
        )
    return violations


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _check_bucket_and_persona_ast(label: str, tree: ast.AST) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            violations.extend(_check_dict_node(label, node))
        elif isinstance(node, ast.Call):
            violations.extend(_check_call_node(label, node))
    return violations


def _check_dict_node(label: str, node: ast.Dict) -> list[str]:
    violations: list[str] = []
    for key_node, val_node in zip(node.keys, node.values, strict=True):
        if _str_const(key_node) == "bucket":
            bucket = _str_const(val_node)
            if bucket is not None and bucket not in ALLOWED_BUCKETS:
                violations.append(
                    f"{label}:{val_node.lineno}: unapproved S3 bucket {bucket!r}; "
                    f"use one of {sorted(ALLOWED_BUCKETS)}"
                )
    return violations


_POSITIONAL_PERSONA_FUNCS = frozenset({"FallbackJob", "FallbackResult", "_read_cave_enable_flag"})


def _check_persona_value(label: str, node: ast.AST | None, *, kind: str = "persona") -> list[str]:
    persona = _str_const(node)
    if persona is None or persona in ALLOWED_PERSONAS:
        return []
    lineno = getattr(node, "lineno", 1)
    return [f"{label}:{lineno}: unapproved {kind} {persona!r}; use one of {sorted(ALLOWED_PERSONAS)}"]


def _check_setenv_bucket(label: str, node: ast.Call) -> list[str]:
    if len(node.args) < 2:
        return []
    env_key = _str_const(node.args[0])
    env_val = _str_const(node.args[1])
    if not env_key or not env_key.endswith("_PAYLOAD_BUCKET"):
        return []
    if env_val is None or env_val in ALLOWED_BUCKETS:
        return []
    return [
        f"{label}:{node.args[1].lineno}: unapproved S3 bucket {env_val!r}; "
        f"use one of {sorted(ALLOWED_BUCKETS)}"
    ]


def _check_call_keywords(label: str, keywords: list[ast.keyword]) -> list[str]:
    violations: list[str] = []
    for kw in keywords:
        if kw.arg == "persona":
            violations.extend(_check_persona_value(label, kw.value))
        elif kw.arg == "handlers" and isinstance(kw.value, ast.Dict):
            for key_node in kw.value.keys:
                violations.extend(_check_persona_value(label, key_node, kind="handler persona"))
    return violations


def _check_positional_persona(label: str, func_name: str, args: list[ast.expr]) -> list[str]:
    if func_name not in _POSITIONAL_PERSONA_FUNCS or len(args) < 2:
        return []
    return _check_persona_value(label, args[1])


def _check_call_node(label: str, node: ast.Call) -> list[str]:
    func_name = _call_name(node.func)
    violations: list[str] = []
    if func_name == "setenv":
        violations.extend(_check_setenv_bucket(label, node))
    violations.extend(_check_call_keywords(label, node.keywords))
    violations.extend(_check_positional_persona(label, func_name, node.args))
    return violations


def _call_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def scan_module_docstrings(source: str, *, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations: list[str] = []
    for lineno, doc in _iter_docstrings(tree):
        violations.extend(_check_text_tokens(label, lineno, doc))
    return violations


def scan_test_source(source: str, *, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations: list[str] = []
    for lineno, text in _iter_string_literals(tree):
        violations.extend(_check_text_tokens(label, lineno, text))
    for lineno, comment in _iter_comments(source):
        violations.extend(_check_text_tokens(label, lineno, comment))
    for lineno, ident in _iter_identifiers(tree):
        for match in _FORBIDDEN_HELPER_RE.finditer(ident):
            violations.append(
                f"{label}:{lineno}: forbidden consumer helper name {match.group(0)!r}; "
                "use generic terminology"
            )
    violations.extend(_check_bucket_and_persona_ast(label, tree))
    return violations


def test_package_docstrings_use_only_approved_placeholders():
    violations: list[str] = []
    for path in sorted(SOURCE_DIR.glob("*.py")):
        rel = str(path.relative_to(PACKAGE_ROOT))
        violations.extend(scan_module_docstrings(path.read_text(encoding="utf-8"), label=rel))
    assert violations == [], "\n".join(violations)


def test_test_fixtures_use_only_approved_placeholders():
    violations: list[str] = []
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        if path.resolve() == SELF_PATH:
            continue
        rel = str(path.relative_to(PACKAGE_ROOT))
        violations.extend(scan_test_source(path.read_text(encoding="utf-8"), label=rel))
    assert violations == [], "\n".join(violations)


def test_guard_rejects_unapproved_env_prefix_bucket_queue_persona_and_helper():
    bad_helper = "custom_" + "cave" + "_tail"
    sample = (
        f"def test_{bad_helper}(monkeypatch):\n"
        "    # SPARK_CAVE_UNLISTED_JOBS_QUEUE_URL\n"
        '    monkeypatch.setenv("UNLISTED_CAVE_ENABLED", "1")\n'
        '    monkeypatch.setenv("SPARK_CAVE_APP_PAYLOAD_BUCKET", "unlisted-payloads")\n'
        '    url = "https://q/unlisted-jobs.fifo"\n'
        '    ptr = {"bucket": "unlisted-bucket", "key": "k"}\n'
        '    build_lane_from_env("UNLISTED", persona="unlisted-persona")\n'
        "    return url, ptr\n"
    )
    violations = scan_test_source(sample, label="synthetic_test.py")
    joined = "\n".join(violations)
    assert "unapproved env prefix 'UNLISTED'" in joined
    assert "unapproved S3 bucket 'unlisted-payloads'" in joined
    assert "unapproved S3 bucket 'unlisted-bucket'" in joined
    assert "unapproved FIFO queue 'unlisted-jobs'" in joined
    assert "unapproved persona 'unlisted-persona'" in joined
    assert "forbidden consumer helper name" in joined
