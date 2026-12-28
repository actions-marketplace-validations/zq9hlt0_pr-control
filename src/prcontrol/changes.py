"""Which of the tests that ran did this change add or edit?

A changed test file usually holds many tests the change never touched. Those
pass on both sides as a matter of course; an added or edited test that does so
is the one worth a look. This compares each test function's syntax tree between
the merge base and head. It reads Git objects, never the test worktrees.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

ADDED, EDITED, UNCHANGED, UNKNOWN = "added", "edited", "unchanged", "unknown"
_ORDER = {ADDED: 0, EDITED: 1, UNKNOWN: 2, UNCHANGED: 3}


def _git(repo: Path, *args: str) -> bytes | None:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def _renames(repo: Path, old: str, new: str) -> dict[str, str]:
    """Map head path to earlier path for files Git considers renamed."""
    out = _git(repo, "diff", "--name-status", "-z", "-M", "--diff-filter=R", old, new)
    fields = os.fsdecode(out or b"").split("\0")
    return {fields[i + 2]: fields[i + 1] for i in range(0, len(fields) - 2, 3)}


def _fingerprint(node: ast.AST) -> str:
    """Syntax without positions, comments or the docstring."""
    body = node.body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    parts = [ast.dump(part) for part in (node.args, *node.decorator_list, *body)]
    return type(node).__name__ + "\n".join(parts)


def _bound(node: ast.AST):
    """Names a statement defines, assigns or calls a method on."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name, ast.dump(node)
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        # one entry per alias, so importing something else alongside is not a change
        origin = "." * getattr(node, "level", 0) + (getattr(node, "module", None) or "")
        for alias in node.names:
            yield alias.asname or alias.name.split(".")[0], f"import {origin} {alias.name}"
        return
    targets = []
    if isinstance(node, (ast.Assign, ast.Delete)):
        targets = list(node.targets)
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor)):
        targets = [node.target]
    elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
          and isinstance(node.value.func, ast.Attribute)):
        targets = [node.value.func.value]  # CASES.append(...)
    for target in targets:
        stack = [target]
        while stack:
            item = stack.pop()
            if isinstance(item, ast.Name):
                yield item.id, ast.dump(node)
            elif isinstance(item, (ast.Tuple, ast.List)):
                stack.extend(item.elts)
            elif isinstance(item, (ast.Attribute, ast.Subscript, ast.Starred)):
                stack.append(item.value)
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.stmt, ast.excepthandler)):
            for name, _ in _bound(child):
                yield name, ast.dump(node)  # the condition or loop matters too


def _bindings(body, outer: dict[str, list]) -> dict[str, list]:
    """name -> [(source dump, statement)] for everything bound directly in body."""
    found: dict[str, list] = {}
    imported = set()
    for node in body:
        for name, dump in _bound(node):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imported.add(name)
            elif isinstance(node, ast.Expr) and name in imported:
                continue  # pytest.importorskip(...) does not redefine pytest
            entry = (dump, node)
            if entry not in found.setdefault(name, []):
                found[name].append(entry)
    return {**outer, **found}


def _referenced(decorators, names: dict[str, list]) -> str:
    """Source of the same-file names the decorators use, following their own uses."""
    seen: dict[str, str] = {}
    stack = list(decorators)
    while stack:
        for node in ast.walk(stack.pop()):
            if isinstance(node, ast.Name) and node.id in names and node.id not in seen:
                seen[node.id] = "".join(dump for dump, _ in names[node.id])
                stack.extend(statement for _, statement in names[node.id])
    return "".join(name + "=" + seen[name] for name in sorted(seen))


def _scope(body, classes: dict[str, dict[str, str]], names: dict[str, list]) -> dict[str, str]:
    """Names defined by these statements. classes holds those usable as bases."""
    found: dict[str, str] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # a later definition of the same name replaces the earlier one
            found[node.name] = _fingerprint(node) + _referenced(node.decorator_list, names)
        elif isinstance(node, ast.ClassDef):
            members: dict[str, str] = {}
            for base in reversed(node.bases):  # only bases defined in this file
                if isinstance(base, ast.Name):
                    members.update(classes.get(base.id, {}))
            members.update(_scope(node.body, dict(classes), _bindings(node.body, names)))
            marks = "".join(ast.dump(d) for d in node.decorator_list)
            marks += _referenced(node.decorator_list, names)
            classes[node.name] = {name: marks + value for name, value in members.items()}
            found.update((f"{node.name}::{name}", value) for name, value in classes[node.name].items())
        else:
            for part in ("body", "orelse", "finalbody", "handlers"):
                found.update(_scope(getattr(node, part, []), classes, names))
    return found


def _functions(source: bytes) -> dict[str, str] | None:
    """Qualified name ("Class::test") to fingerprint, for every function pytest can name."""
    try:
        body = ast.parse(source).body
        return _scope(body, {}, _bindings(body, {}))
    except (SyntaxError, ValueError, RecursionError):
        return None


def classify_tests(repo: Path, base_sha: str, head_sha: str, nodeids) -> dict[str, str]:
    """added / edited / unchanged / unknown for each pytest node ID."""
    merge_base = _git(repo, "merge-base", base_sha, head_sha)
    old_rev = merge_base.decode().strip() if merge_base else base_sha
    renames = _renames(repo, old_rev, head_sha)
    cache: dict[str, tuple] = {}

    def load(path: str) -> tuple:
        if path not in cache:
            new = _git(repo, "cat-file", "blob", f"{head_sha}:{path}")
            old = _git(repo, "cat-file", "blob", f"{old_rev}:{renames.get(path, path)}")
            cache[path] = (
                None if new is None else _functions(new),
                {} if old is None else _functions(old),
            )
        return cache[path]

    result = {}
    for nodeid in nodeids:
        path, _, name = nodeid.partition("::")
        name = name.split("[", 1)[0]  # parameter sets share one function
        new, old = load(path)
        if not name or new is None or old is None or name not in new:
            result[nodeid] = UNKNOWN  # e.g. inherited or generated tests
        elif name not in old:
            result[nodeid] = ADDED
        else:
            result[nodeid] = EDITED if new[name] != old[name] else UNCHANGED
    return result


def annotate(rows: list[dict], changes: dict[str, str]) -> list[dict]:
    """Label verdict rows and put the change's own tests first."""
    for row in rows:
        row["change"] = changes.get(row["test"], UNKNOWN)
    return sorted(rows, key=lambda row: (_ORDER[row["change"]], row["test"]))
