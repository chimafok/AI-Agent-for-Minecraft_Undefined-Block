"""穷举 modules/ 里每一个函数/方法，检查它是否真的被调用。

用法：python -B harness\audit_wiring.py
输出：每个符号的调用次数与调用方；未被调用的标 DEAD。
"""
import ast
import os
import re
from pathlib import Path

MODULES = Path(__file__).resolve().parent / "mcagent" / "modules"
TESTS = Path(__file__).resolve().parent / "tests"
RUNNER = Path(__file__).resolve().parent / "mcagent"

# entry points / protocol methods that are legitimately "called by the framework"
ALLOW = {
    "__init__", "__post_init__", "__call__", "__repr__", "__enter__",
    "__exit__", "__iter__", "__next__", "__len__", "__getitem__", "__bool__",
    "run", "tick", "start", "stop", "handle", "execute", "observe", "act",
    "login", "logout", "ready", "close", "record", "plan", "candidates",
    "as_tuple", "describe", "next_step", "empty", "reset_for_new_position",
    "main",
}


def collect_defs():
    """(file, class_or_None, name) for every def in modules."""
    out = []
    for py in sorted(MODULES.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append((py.name, node.name, node.lineno))
    return out


def source_files():
    files = list(MODULES.glob("*.py"))
    files += list(RUNNER.glob("*.py"))
    files += list(TESTS.glob("*.py")) if TESTS.exists() else []
    return files


def count_uses(name):
    """How many times is `name` referenced outside its own def line?"""
    uses = []
    pat = re.compile(r"\b" + re.escape(name) + r"\b")
    for f in source_files():
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(line) and not re.match(rf"\s*def {re.escape(name)}\b", line):
                uses.append(f"{f.name}:{i}")
    return uses


def main():
    defs = collect_defs()
    dead = []
    print(f"扫描 {len(list(MODULES.glob('*.py')))} 个模块、{len(defs)} 个函数/方法\n")
    for fname, name, lineno in defs:
        if name in ALLOW:
            continue
        if name.startswith("__") and name.endswith("__"):
            continue
        uses = count_uses(name)
        if not uses:
            dead.append((fname, name, lineno))
    if not dead:
        print("✅ 没有死代码")
        return
    print(f"❌ 死代码 {len(dead)} 个：")
    for fname, name, lineno in dead:
        print(f"  {fname}:{lineno}  {name}")


if __name__ == "__main__":
    main()
