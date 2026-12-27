#!/usr/bin/env python3
"""Standalone validator for Overseer Media Bot source.

Usage:
    python3 check_bot.py [path/to/bot.py]

Checks Python syntax, rejects hardcoded Discord tokens/secrets, and confirms
the SFW/NSFW filters and SafeSearch settings are still present. Exits 0 on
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

# Terms that must remain in NSFW_TERMS so the filter cannot be gutted.
REQUIRED_NSFW_TERMS = ("porn", "xxx", "nsfw", "nude", "hentai")

# Search backends and slash-command paths that must keep calling looks_nsfw.
REQUIRED_LOOKS_NSFW_FUNCS = (
    "ddgs_images",
    "commons_search",
    "bing_images",
    "tenor_gifs",
    "search",
)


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


def _enclosing_function(parents: dict[ast.AST, ast.AST], node: ast.AST) -> Optional[str]:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
    return None


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _functions(tree: ast.AST) -> dict[str, ast.AST]:
    found: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
    return found


def _assigned_names(tree: ast.AST) -> dict[str, ast.AST]:
    assigned: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assigned[node.target.id] = node.value
    return assigned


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


def _regex_pattern_from_assign(value: ast.AST) -> Optional[tuple[str, bool]]:
    """Return (pattern, ignore_case) if value is re.compile(...)."""
    if not isinstance(value, ast.Call) or _call_name(value) != "compile" or not value.args:
        return None
    pattern = _const_str(value.args[0])
    if pattern is None:
        return None
    ignore_case = False
    flags_nodes: list[ast.AST] = list(value.args[1:])
    flags_nodes.extend(kw.value for kw in value.keywords if kw.arg in (None, "flags"))
    for flag in flags_nodes:
        if isinstance(flag, ast.Attribute) and flag.attr in {"I", "IGNORECASE"}:
            ignore_case = True
        elif isinstance(flag, ast.Name) and flag.id in {"I", "IGNORECASE"}:
            ignore_case = True
        elif isinstance(flag, ast.Constant) and isinstance(flag.value, int) and flag.value & re.I:
            ignore_case = True
        elif isinstance(flag, ast.BinOp):
            ignore_case = True  # combined flags; presence of a flags expression is enough
    return pattern, ignore_case


def _function_calls_name(func_node: ast.AST, name: str) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call) and _call_name(node) == name:
            return True
    return False


def _function_uses_attr_or_name(func_node: ast.AST, name: str) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Name) and node.id == name:
            return True
        if isinstance(node, ast.Attribute) and node.attr == name:
            return True
    return False


def _keyword_or_arg_equals(call: ast.Call, key: str, expected: str) -> bool:
    for kw in call.keywords:
        if kw.arg == key and _const_str(kw.value) == expected:
            return True
    return False


def _function_has_string(func_node: ast.AST, needle: str) -> bool:
    for node in ast.walk(func_node):
        value = _const_str(node)
        if value is not None and needle in value:
            return True
    return False


def check_sfw_filters(tree: ast.AST, result: CheckResult) -> None:
    functions = _functions(tree)
    assigned = _assigned_names(tree)

    looks = functions.get("looks_nsfw")
    if looks is None:
        result.fail("sfw: looks_nsfw() is missing")
    else:
        uses_terms = _function_uses_attr_or_name(looks, "NSFW_TERMS")
        uses_search = _function_calls_name(looks, "search")
        uses_unquote = _function_calls_name(looks, "unquote")
        if uses_terms and uses_search and uses_unquote:
            result.ok("sfw: looks_nsfw() is present and uses NSFW_TERMS.search(unquote(...))")
        else:
            missing = []
            if not uses_terms:
                missing.append("NSFW_TERMS")
            if not uses_search:
                missing.append("NSFW_TERMS.search")
            if not uses_unquote:
                missing.append("unquote")
            result.fail("sfw: looks_nsfw() is present but no longer applies " + ", ".join(missing))

    nsfw_assign = assigned.get("NSFW_TERMS")
    compiled = _regex_pattern_from_assign(nsfw_assign) if nsfw_assign is not None else None
    if compiled is None:
        result.fail("sfw: NSFW_TERMS is missing or is not a compiled regex")
    else:
        pattern, ignore_case = compiled
        missing_terms = [term for term in REQUIRED_NSFW_TERMS if term not in pattern.lower()]
        if missing_terms:
            result.fail("sfw: NSFW_TERMS is missing required terms: " + ", ".join(missing_terms))
        elif not ignore_case:
            result.fail("sfw: NSFW_TERMS must be compiled with re.I / IGNORECASE")
        else:
            result.ok("sfw: NSFW_TERMS regex is present, case-insensitive, and includes required terms")

    missing_calls = []
    looks_defined = "looks_nsfw" in functions
    for func_name in REQUIRED_LOOKS_NSFW_FUNCS:
        func_node = functions.get(func_name)
        if func_node is None:
            missing_calls.append(f"{func_name}() is missing")
        elif not looks_defined or not _function_calls_name(func_node, "looks_nsfw"):
            missing_calls.append(f"{func_name}() does not call looks_nsfw()")
    if missing_calls:
        for item in missing_calls:
            result.fail(f"sfw: {item}")
    else:
        result.ok(
            "sfw: looks_nsfw() is called from search backends and /search "
            "(ddgs_images, commons_search, bing_images, tenor_gifs, search)"
        )

    ddgs = functions.get("ddgs_images")
    if ddgs is None:
        result.fail("sfw: ddgs_images() is missing, so SafeSearch cannot be verified")
    else:
        safesearch_on = False
        for node in ast.walk(ddgs):
            if isinstance(node, ast.Call) and _keyword_or_arg_equals(node, "safesearch", "on"):
                safesearch_on = True
                break
        if safesearch_on:
            result.ok('sfw: ddgs_images() uses safesearch="on"')
        else:
            result.fail('sfw: ddgs_images() must call images(..., safesearch="on")')

    bing = functions.get("bing_images")
    if bing is None:
        result.fail("sfw: bing_images() is missing, so strict SafeSearch cannot be verified")
    else:
        has_adlt = False
        for node in ast.walk(bing):
            if isinstance(node, ast.Call) and _keyword_or_arg_equals(node, "adlt", "strict"):
                has_adlt = True
                break
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if _const_str(key) == "adlt" and _const_str(value) == "strict":
                        has_adlt = True
        has_cookie = _function_has_string(bing, "ADLT=STRICT")
        if has_adlt and has_cookie:
            result.ok("sfw: bing_images() uses adlt=strict and the ADLT=STRICT cookie")
        else:
            if not has_adlt:
                result.fail("sfw: bing_images() must set adlt=strict")
            if not has_cookie:
                result.fail("sfw: bing_images() must send the ADLT=STRICT SafeSearch cookie")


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
    check_sfw_filters(tree, result)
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
