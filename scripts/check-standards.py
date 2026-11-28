"""Check contributor rules on the Python changes between a base revision and your checkout."""

import argparse
import ast
import os
import subprocess
from collections import Counter
from pathlib import Path


def main():
    """Compare instructions and check edited Python code, returning a failing status on errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?", default="origin/main")
    args = parser.parse_args()
    root = git("rev-parse", "--show-toplevel").decode().strip()
    os.chdir(root)
    base = git("merge-base", args.base, "HEAD").decode().strip()

    failures = instruction_errors()
    changes = changed_python_files(base)
    for path, existed_at_base in changes.items():
        previous = git("show", f"{base}:{path}") if existed_at_base else b""
        failures.extend(docstring_errors(path, previous))

    for failure in failures:
        print(failure, flush=True)
    if changes:
        result = subprocess.run(
            [
                "darker",
                "--check",
                "--diff",
                "--isort",
                "--lint",
                "flake8",
                "--revision",
                base,
                "--",
                *sorted(changes),
            ]
        )
        if result.returncode:
            return result.returncode
    return int(bool(failures))


def git(*arguments):
    """Return Git output as bytes so NUL-delimited paths retain their spelling."""
    return subprocess.check_output(["git", *arguments])


def instruction_errors():
    """Report missing or different assistant copies of the contributor rules."""
    canonical = Path("AGENTS.md").read_bytes()
    copies = [Path(".github/copilot-instructions.md"), Path("CLAUDE.md")]
    return [
        f"{copy}: copy AGENTS.md here to keep the contributor instructions in sync."
        for copy in copies
        if not copy.is_file() or copy.read_bytes() != canonical
    ]


def changed_python_files(base):
    """Map each edited Python path to whether it has comparable source at the base."""
    changes = {}
    records = git(
        "diff",
        "--no-renames",
        "--name-status",
        "--diff-filter=AMT",
        "-z",
        base,
        "--",
        "*.py",
    ).split(b"\0")
    for status, raw_path in zip(records[::2], records[1::2]):
        path = Path(os.fsdecode(raw_path))
        changes[path] = status == b"M"

    untracked = git("ls-files", "--others", "--exclude-standard", "-z", "--", "*.py")
    for raw_path in untracked.split(b"\0"):
        if raw_path:
            changes[Path(os.fsdecode(raw_path))] = False
    return {path: existed for path, existed in changes.items() if not path.is_symlink()}


def docstring_errors(path, previous):
    """Report missing docstrings on new or edited definitions, including body-only edits."""
    baseline = Counter(key for key, _ in undocumented_functions(ast.parse(previous)))
    current = ast.parse(path.read_bytes(), filename=str(path))
    for key, line in undocumented_functions(current):
        if baseline[key]:
            baseline[key] -= 1
            continue
        qualified_name, _ = key
        yield f"{path}:{line}: add a docstring to {qualified_name}."


def undocumented_functions(node, scope=()):
    """Yield each undocumented function's qualified name, syntax and source line."""
    for child in ast.iter_child_nodes(node):
        child_scope = scope
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            child_scope = (*scope, child.name)
            if (
                not isinstance(child, ast.ClassDef)
                and not (ast.get_docstring(child) or "").strip()
            ):
                yield (".".join(child_scope), ast.dump(child)), child.lineno
        yield from undocumented_functions(child, child_scope)


if __name__ == "__main__":
    raise SystemExit(main())
