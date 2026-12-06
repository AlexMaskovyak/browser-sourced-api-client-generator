"""Check contributor rules on the Python changes between a base revision and your checkout."""

import argparse
import ast
import os
import subprocess
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path


def main() -> int:
    """Print contributor-rule violations and return zero when all checks pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?", default="origin/main")
    args = parser.parse_args()
    root = git("rev-parse", "--show-toplevel").decode().strip()
    os.chdir(root)
    base = git("merge-base", args.base, "HEAD").decode().strip()

    failures = instruction_errors()
    changes = changed_python_files(base)
    for path, has_baseline in changes.items():
        previous = git("show", f"{base}:{path}") if has_baseline else b""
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


def git(*arguments: str) -> bytes:
    """Run Git and return stdout without decoding paths or file contents.

    Args:
        *arguments: Git subcommand and arguments.

    Raises:
        subprocess.CalledProcessError: Git returned a nonzero exit status.
    """
    return subprocess.check_output(["git", *arguments])


def instruction_errors() -> list[str]:
    """Return one error per instruction copy that differs, is missing or is a symlink."""
    canonical = Path("AGENTS.md").read_bytes()
    copies = [Path(".github/copilot-instructions.md"), Path("CLAUDE.md")]
    return [
        f"{copy}: copy AGENTS.md here to keep the contributor instructions in sync."
        for copy in copies
        if copy.is_symlink() or not copy.is_file() or copy.read_bytes() != canonical
    ]


def changed_python_files(base: str) -> dict[Path, bool]:
    """List edited and untracked Python files, excluding symlinks.

    Args:
        base: Merge-base commit to compare with the current checkout.

    Returns:
        Paths relative to the checkout root with True for files Git reports as
        modified and False for added, untracked or type-changed files.
    """
    changes: dict[Path, bool] = {}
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


def docstring_errors(path: Path, previous: bytes) -> Iterator[str]:
    """Yield one diagnostic per new or edited function with no docstring.

    Args:
        path: Python file to check, relative to the checkout root.
        previous: File bytes at the merge base, or empty bytes for a new file.
    """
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


def undocumented_functions(
    node: ast.AST,
    lines: Sequence[bytes],
    scope: tuple[str, ...] = (),
) -> Iterator[tuple[tuple[str, tuple[bytes, ...]], int]]:
    """Yield each undocumented definition's comparison key and line number.

    Args:
        node: Python syntax node whose children remain to be checked.
        lines: Source lines, with syntax positions starting at line 1.
        scope: Names of enclosing functions and classes, outermost first.

    Returns:
        An iterator of pairs. The key combines the dotted name with source lines
        so the caller can match unchanged definitions. The value is the 1-based
        line number of the function or method in this source.
    """
    for child in ast.iter_child_nodes(node):
        child_scope = scope
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            child_scope = (*scope, child.name)
            if not isinstance(child, ast.ClassDef) and not (ast.get_docstring(child) or "").strip():
                definition = function_source(child, lines)
                yield (".".join(child_scope), definition), child.lineno
        yield from undocumented_functions(child, lines, child_scope)


def function_source(function: ast.FunctionDef | ast.AsyncFunctionDef, lines: Sequence[bytes]) -> tuple[bytes, ...]:
    """Return the source lines that belong to a function or method.

    Args:
        function: Python function node with source positions.
        lines: Lines of the source used to parse the node.
    """
    start = function.decorator_list[0].lineno if function.decorator_list else function.lineno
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
