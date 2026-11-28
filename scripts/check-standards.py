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
        if copy.is_symlink() or not copy.is_file() or copy.read_bytes() != canonical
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
    try:
        baseline_tree = ast.parse(previous)
    except SyntaxError:
        # A change that fixes invalid Python has no usable baseline definitions.
        baseline_tree = ast.Module(body=[], type_ignores=[])
    baseline_definitions = undocumented_functions(baseline_tree, previous.splitlines())
    baseline = Counter(key for key, _ in baseline_definitions)

    source = path.read_bytes()
    current = ast.parse(source, filename=str(path))
    for key, line in undocumented_functions(current, source.splitlines()):
        if baseline[key]:
            baseline[key] -= 1
            continue
        qualified_name, _ = key
        yield f"{path}:{line}: add a docstring to {qualified_name}."


def undocumented_functions(node, lines, scope=()):
    """Yield each undocumented function's qualified name, source text and line number."""
    for child in ast.iter_child_nodes(node):
        child_scope = scope
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            child_scope = (*scope, child.name)
            if (
                not isinstance(child, ast.ClassDef)
                and not (ast.get_docstring(child) or "").strip()
            ):
                definition = function_source(child, lines)
                yield (".".join(child_scope), definition), child.lineno
        yield from undocumented_functions(child, lines, child_scope)


def function_source(function, lines):
    """Include decorators and trailing body comments when comparing function edits."""
    start = (
        function.decorator_list[0].lineno
        if function.decorator_list
        else function.lineno
    )
    end = function.end_lineno
    header = lines[function.lineno - 1].expandtabs()
    header_indent = len(header) - len(header.lstrip())

    # The AST ends at the final statement. Indented comments can still belong to it.
    for index in range(end, len(lines)):
        line = lines[index].expandtabs()
        content = line.lstrip()
        if not content:
            continue
        if not content.startswith(b"#") or len(line) - len(content) <= header_indent:
            break
        end = index + 1
    return tuple(lines[start - 1 : end])


if __name__ == "__main__":
    raise SystemExit(main())
