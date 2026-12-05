"""Triage a daemon update against what each layer touches (prototype, 2026-12-05).

For every function or class a layer wraps or relies on, compare its source
between two daemon versions (git tags of a pollen-robotics/reachy_mini clone):

  unchanged        same code (formatting and comments ignored)
  moved            same code, now in another file
  changed          code differs: a person must read the change
  missing          no longer found anywhere: the layer will break

Attributes a layer reads (``attr:Class._name``) are checked for presence in
the class's file, and every function using them is listed when it changed.

    python3 triage.py <reachy_mini clone> <old tag> <new tag> <declarations.json>
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from functools import lru_cache

ROOT = "src/reachy_mini/"


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


@lru_cache(maxsize=None)
def python_files(repo: str, tag: str) -> tuple[str, ...]:
    out = git(repo, "ls-tree", "-r", "--name-only", tag, "--", ROOT)
    return tuple(p for p in out.splitlines() if p.endswith(".py"))


@lru_cache(maxsize=None)
def parsed(repo: str, tag: str, path: str) -> ast.Module | None:
    try:
        return ast.parse(git(repo, "show", f"{tag}:{path}"))
    except (subprocess.CalledProcessError, SyntaxError):
        return None


def strip_docstrings(node: ast.AST) -> ast.AST:
    for n in ast.walk(node):
        body = getattr(n, "body", None)
        if (isinstance(body, list) and body and isinstance(body[0], ast.Expr)
                and isinstance(getattr(body[0], "value", None), ast.Constant)
                and isinstance(body[0].value.value, str)):
            n.body = body[1:] or [ast.Pass()]
    return node


def find(tree: ast.Module, qualname: str) -> ast.AST | None:
    scope: list[ast.stmt] = tree.body
    node = None
    for part in qualname.split("."):
        node = next((n for n in scope if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == part), None)
        if node is None:
            return None
        scope = node.body
    return node


def fingerprint(node: ast.AST) -> str:
    import copy
    return ast.dump(strip_docstrings(copy.deepcopy(node)), annotate_fields=False, include_attributes=False)


def locate(repo: str, tag: str, path: str, qualname: str) -> tuple[str, ast.AST] | None:
    tree = parsed(repo, tag, path)
    if tree is not None and (node := find(tree, qualname)) is not None:
        return path, node
    for other in python_files(repo, tag):  # moved?
        tree = parsed(repo, tag, other)
        if tree is not None and (node := find(tree, qualname)) is not None:
            return other, node
    return None


def check_symbol(repo: str, old: str, new: str, path: str, qualname: str) -> dict:
    a = locate(repo, old, path, qualname)
    b = locate(repo, new, a[0] if a else path, qualname)
    if a is None:
        return {"status": "not found in the old version (check the declaration)"}
    if b is None:
        return {"status": "missing"}
    same = fingerprint(a[1]) == fingerprint(b[1])
    moved = a[0] != b[0]
    status = ("moved" if moved else "unchanged") if same else ("moved and changed" if moved else "changed")
    return {"status": status, "old": a[0], "new": b[0]}


def check_attribute(repo: str, old: str, new: str, path: str, qualname: str) -> dict:
    cls, attr = qualname.rsplit(".", 1)
    users = {}
    for tag in (old, new):
        hit = locate(repo, tag, path, cls)
        files = python_files(repo, tag)
        found = []
        for f in files:
            tree = parsed(repo, tag, f)
            if tree is None:
                continue
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                        isinstance(x, ast.Attribute) and x.attr == attr for x in ast.walk(n)):
                    found.append((f, n.name, fingerprint(n)))
        users[tag] = found if hit else []
    if not users[new]:
        return {"status": "missing"}
    old_fp = {(f, n): fp for f, n, fp in users[old]}
    new_fp = {(f, n): fp for f, n, fp in users[new]}
    old_bodies = set(old_fp.values())
    changed = sorted({n for (f, n), fp in new_fp.items() if fp not in old_bodies}
                     | {n for (f, n), fp in old_fp.items() if fp not in set(new_fp.values())})
    return {"status": "unchanged" if not changed else "users changed", "changed_users": changed}


RANK = {"unchanged": 0, "moved": 1, "users changed": 2, "changed": 2, "moved and changed": 2, "missing": 3}
VERDICT = {0: "low risk: nothing it touches changed",
           1: "low risk: code moved but unchanged (an import path may need updating)",
           2: "needs a check: something it touches changed",
           3: "will break: something it touches is gone"}


def main() -> None:
    repo, old, new, decl_path = sys.argv[1:5]
    decls = json.load(open(decl_path))
    for layer, items in decls.items():
        worst = 0
        lines = []
        for item in items:
            kind, _, ref = item.partition(":") if item.startswith("attr:") else ("code", "", item)
            path, _, qualname = ref.partition("::")
            path = ROOT + path
            r = (check_attribute if kind == "attr" else check_symbol)(repo, old, new, path, qualname)
            worst = max(worst, RANK.get(r["status"], 2))
            extra = ""
            if r.get("new") and r.get("old") != r.get("new"):
                extra = f" -> {r['new'].removeprefix(ROOT)}"
            if r.get("changed_users"):
                extra = " (" + ", ".join(r["changed_users"][:6]) + ("…" if len(r["changed_users"]) > 6 else "") + ")"
            lines.append(f"    {r['status']:18} {qualname}{extra}")
        print(f"{layer}: {VERDICT[worst]}")
        print("\n".join(lines))


if __name__ == "__main__":
    main()
