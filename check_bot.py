#!/usr/bin/env python3
"""Standalone validator for Overseer Media Bot source.

Usage:
    python3 check_bot.py [path/to/bot.py]

Checks Python syntax and rejects hardcoded Discord tokens/secrets. Exits 0 on
pass and non-zero on fail. No third-party packages required.
"""
from __future__ import annotations

import ast
import py_compile
import re
import sys
from pathlib import Path
from typing import Iterable, Optional

# Discord bot tokens are three base64-ish segments separated by dots.
# User tokens and MFA tokens are also rejected if they appear as literals.
DISCORD_BOT_TOKEN_RE = re.compile(
    r"\b[MN][A-Za-z0-9_-]{23,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"
)
DISCORD_MFA_TOKEN_RE = re.compile(r"\bmfa\.[A-Za-z0-9_-]{80,}\b")
PLACEHOLDER_SECRETS = {
    "",
    "your_bot_token_here",
    "changeme",
    "placeholder",
    "xxx",
    "token",
}
SECRET_ASSIGN_NAMES = {
    "TOKEN",
    "BOT_TOKEN",
    "DISCORD_BOT_TOKEN",
    "DISCORD_TOKEN",
    "CLIENT_SECRET",
    "DISCORD_CLIENT_SECRET",
}


class CheckResult:
    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []

    def ok(self, message: str) -> None:
        self.passed.append(message)

    def fail(self, message: str) -> None:
        self.failed.append(message)

    @property
    def success(self) -> bool:
        return not self.failed


def _const_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_name(node: ast.Call) -> Optional[str]:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def check_syntax(path: Path, source: str, result: CheckResult) -> Optional[ast.AST]:
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        result.fail(f"syntax: invalid Python ({exc.msg} at line {exc.lineno})")
        return None
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        result.fail(f"syntax: py_compile failed ({exc.msg})")
        return None
    result.ok("syntax: valid Python (ast.parse and py_compile)")
    return tree


def _looks_like_secret_literal(value: str) -> bool:
    stripped = value.strip()
    if stripped.lower() in PLACEHOLDER_SECRETS:
        return False
    if DISCORD_BOT_TOKEN_RE.search(stripped) or DISCORD_MFA_TOKEN_RE.search(stripped):
        return True
    # Long opaque literals assigned to token-like names are treated as secrets.
    if len(stripped) >= 50 and re.fullmatch(r"[A-Za-z0-9._-]+", stripped):
        return True
    return False


def check_secrets(source: str, tree: ast.AST, result: CheckResult) -> None:
    problems: list[str] = []

    for match in DISCORD_BOT_TOKEN_RE.finditer(source):
        problems.append(f"Discord bot token pattern at character {match.start()}")
    for match in DISCORD_MFA_TOKEN_RE.finditer(source):
        problems.append(f"Discord MFA token pattern at character {match.start()}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = _const_str(node.value)
            if value is None:
                continue
            for name in names:
                if name in SECRET_ASSIGN_NAMES and _looks_like_secret_literal(value):
                    problems.append(f"hardcoded secret assigned to {name}")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            value = _const_str(node.value)
            if (
                value is not None
                and node.target.id in SECRET_ASSIGN_NAMES
                and _looks_like_secret_literal(value)
            ):
                problems.append(f"hardcoded secret assigned to {node.target.id}")
        elif isinstance(node, ast.Call):
            # os.environ.get("DISCORD_BOT_TOKEN", "<literal>")
            if _call_name(node) == "get" and len(node.args) >= 2:
                key = _const_str(node.args[0])
                default = _const_str(node.args[1])
                if key in SECRET_ASSIGN_NAMES and default and _looks_like_secret_literal(default):
                    problems.append(f"hardcoded default secret for {key}")

    if problems:
        for problem in problems:
            result.fail(f"secrets: {problem}")
    else:
        result.ok("secrets: no hardcoded Discord tokens or raw secret literals")


def check_file(path: Path) -> CheckResult:
    result = CheckResult()
    if not path.is_file():
        result.fail(f"file: {path} does not exist")
        return result

    source = path.read_text(encoding="utf-8")
    tree = check_syntax(path, source, result)
    if tree is None:
        return result
    check_secrets(source, tree, result)
    return result


def print_summary(path: Path, result: CheckResult) -> None:
    print(f"Checking {path}")
    for message in result.passed:
        print(f"  PASS  {message}")
    for message in result.failed:
        print(f"  FAIL  {message}")
    if result.success:
        print("OVERALL: PASS")
    else:
        print(f"OVERALL: FAIL ({len(result.failed)} check(s) failed)")


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in {"-h", "--help"}:
        print(__doc__.strip())
        return 0
    target = Path(args[0]) if args else Path("./bot.py")
    result = check_file(target)
    print_summary(target, result)
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())
