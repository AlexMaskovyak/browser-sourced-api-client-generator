# Contribute to the generator

## Dependency management

Poetry creates an ignored `.venv/` inside this repository. `poetry sync` reads
the committed `poetry.lock`; it installs the locked dependencies and the command,
and removes packages that are no longer in the selected dependency groups, without
opening a browser. `poetry run` uses that environment without requiring activation.
`poetry build` creates the wheel and source archive in `dist/`. If Poetry reports
that the lock is stale after an intentional dependency edit, run `poetry lock`
and review both `pyproject.toml` and `poetry.lock` before committing. To change
dependencies, use `poetry add PACKAGE` or `poetry add --group dev PACKAGE`.

## Contribute a change

Read the [contributor standards](AGENTS.md) before writing or reviewing a change. The [Python example](ARCHITECTURE.md#rules-for-readable-code-and-tests) shows how to split filtering into named steps. The [test guide](tests/README.md) identifies which stage each suite proves.

When you change the standards, edit `AGENTS.md` first. From the repository root, copy it to the two assistant instruction files. These commands replace the copies with your edits.

```sh
cp AGENTS.md .github/copilot-instructions.md
cp AGENTS.md CLAUDE.md
```

Verify the copies before committing. These checks read the files and produce no output on success. If either reports a difference, review the edits and repeat the copy step.

```sh
cmp AGENTS.md .github/copilot-instructions.md
cmp AGENTS.md CLAUDE.md
```

### Run the contributor standards check

From the repository root, use Python 3.12, Poetry 2.5.1 and a Git checkout with an `origin` remote.
These commands install the locked development tools in your project environment and fetch the latest base branch.

```sh
poetry env use python3.12
poetry sync --with dev
git fetch origin main
```

Run the same read-only check that GitHub runs on a PR to `main`:

```sh
poetry run python scripts/check-standards.py origin/main
```

Exit status zero means the check passed. Darker runs Black, isort and Flake8 against edited Python code.
Black and isort wrap at a target of 160 columns. Flake8 allows long lines such as URLs.
The script also checks new and changed Python functions for a nonempty docstring, including methods,
private functions and async functions. It checks the three contributor instruction files on every run.
Fix the reported file and line, then rerun the command. Use another base ref as the argument when reviewing a stacked change.

An independent reviewer reads the diff for names, early exits, justified nesting, helper placement,
comments and scope. Review generated methods in the rendered package when templates change.
Approval belongs to a reviewer other than the PR author. A new code push requires fresh review.

### Write a pull request description

Use the [PR template](.github/pull_request_template.md) in GitHub or when drafting a description locally. Give the PR a title that says what changes. Write for a reviewer who knows the project and has never seen the issue or chat.

Fill in **Summary** and **Verification**. Keep **Usage**, **Tests**, **Impact** and **New names** when they apply. Delete any unused sections before requesting review.

1. **Describe the result.** Name the caller, their problem and the behavior they can expect. For example, [PR #18](https://github.com/AlexMaskovyak/browser-sourced-api-client-generator/pull/18) explains that a client generated from a dashboard with zero links can still run `login-client login`.
2. **Explain how to use or review it.** Include a public call and its result when the interface changes. Link a dependent PR and give the merge order when another change must land first. For a bug fix, describe the case that reproduces it and what the regression test checks.
3. **Report what you verified.** Give the tested commit, command or manual procedure, and observed result. For the login example, the evidence is that the installed command completed sign-in and the fixture saw a protected dashboard visit. Include outstanding checks or limitations. Update the description when the diff or verification changes.

## Tests

```sh
poetry check
poetry run pytest -q
poetry build
sh scripts/test-docker.sh
```

Docker is needed only for the last command. It builds and installs the Python
wheel using Poetry and tests a real terminal and headed Chromium against a local HTTPS login
and verification-code fixture. The container has no host mounts or external
network during execution. Playwright's bundled Node driver runs inside the
container. No production credentials are used.
These tests do not establish production service compatibility.
