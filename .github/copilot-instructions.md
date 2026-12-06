# Contribute to the browser-sourced API client generator

Apply these rules to source, generated clients, tests, command help, documentation, reviews and PR descriptions. Read `PLAN.md` for stage contracts, `ARCHITECTURE.md` for design and `tests/README.md` for tests.

## Make code easy to follow

- Put the main operation first. Place private helpers below their first caller. Keep definitions earlier when Python needs them at import time, as with decorators and defaults.
- Use guard clauses. Return, raise or continue when the outcome is known. Keep the main path flat. Use deeper nesting only when it expresses a real dependency, such as cleanup inside a context manager.
- Split multi-step processing into named stages. Save intermediate values when they explain what a step produces or give an assertion a clear subject. Name functions and variables for their role. Use generator expressions, comprehensions or `filter` where they clarify a stage. Consume a generator once. Use a list when you need two passes. Keep an explicit loop for side effects, ordered actions or distinct failure handling.
- Give each function one job. Keep the main steps at a consistent level of detail. Extract a focused helper, even for one caller, when its name explains a step and makes the caller easier to read. Use blank lines between logical steps and standard Python spacing between definitions. Break long expressions into readable blocks.
- Name inputs, results and limits for their purpose. Use unit suffixes such as `_seconds` and `_bytes` for time and size values. Reuse the existing constant when it represents the same limit.
- When a function or method uses a module constant, give it a descriptive keyword-only parameter with the constant as its default. Use the parameter inside the body. For example, declare `*, path_parameter_pattern: re.Pattern[str] = PATH_PARAMETER` and call `path_parameter_pattern.sub(...)` in the body.
- Annotate every caller-supplied parameter and the return type of each added or changed Python function and method. Apply this to templates, generated methods, tests and fixture helpers. Use the available input and response types. Use `Any` only where the available contract cannot describe the value.
- Give every function, method and test a docstring. Describe each caller-supplied parameter in an `Args:` section. Describe the result and what its parts mean, such as the keys and values in a mapping. Explain when an empty result or `None` is returned and describe side effects and failures that callers need to know. For tests, state the scenario and observable result.
- Keep comments that explain a constraint, a required order or a decision the code cannot express.

## Preserve the public contract

- Reuse the component that owns the behavior. Delegate request builders and response models to the upstream SDK generator. Edit structured configuration through its parser and preserve unrelated fields.
- Trace existing callers before changing inputs, defaults, or execution paths. Use the main README as the acceptance target for generated Python, CLI, and package instructions. Keep protocol-specific behavior with the component that owns it. Verify each affected entry point and explain intentional compatibility changes in the PR.
- Validate external input at the boundary. Use dataclasses for shared records and check their constraints at construction. Preserve HTTP field names when mapping them to Python arguments and CLI flags. Produce the same names and order for equivalent inputs.
- Keep HTML, JavaScript and generated Python in files or templates. Keep credentials and private data out of packages, logs and fixtures. Preserve the login client when discovery finds zero operations. Require confirmation for writes and never retry a write with an unknown result.
- Add Python dependencies through Poetry and commit the declaration and lockfile together. Explain any separately bundled dependency in the PR.

## Prove the change

1. Define the stage contract, implementation steps and completion checks in `PLAN.md` before changing behavior. Keep the plan focused on workflows, boundaries and implementation decisions. Follow the independent assignments in `tests/README.md`. Reproduce a reported defect before changing the implementation.
2. Group tests by capability and name files and tests for the behavior they cover. Separate setup, action and assertions. Name expected and observed values, and make a failure identify the broken expectation. For generated reads, install the wheel, change server data and check each Python and CLI result against the actual request and current record.
3. Follow “Review the change independently” in `tests/README.md`. Have the reviewer read the full proposed diff against its base, including production code, templates, fixtures and tests. Check names, intermediate values, spacing, comments, annotations, parameter descriptions and test diagnostics separately from automated results. Inspect the changed scope for other instances of recurring review findings. For a generated interface change, follow the generated README in a clean installation and compare its commands with installed help. Inspect the installed signatures, parameter help and typing marker.
4. Keep commits focused. Run the affected tests and the standards checker against the PR base before committing. Run the full relevant suite before pushing. Include the tested commit hash in test evidence and PR Verification, along with the checks, observed results and limits. Keep one-off results and verification logs out of committed docs.

## Write for the reader

- Start with the action or fact the reader needs. Address the reader as “you”. Use active voice, present tense, everyday words and common verbs. Define project terms on first use. Omit filler, hype, needless apologies and em dashes.
- Keep one idea per sentence and paragraphs to three or four lines. Use task-oriented headings, numbered steps for procedures and bullets for options or prerequisites. Start steps with imperative verbs.
- Use inline code for commands, identifiers, paths, keys and endpoints. Tag fenced code blocks with their language. Use **bold** for UI elements and `<angle_brackets>` for placeholders. Give prerequisites, input sources, expected results and recovery steps. Say which commands change data.
- Verify facts and examples against the source. Never invent flags, endpoints, parameters or behavior. Mark missing or unclear information with `[TBD]`.
