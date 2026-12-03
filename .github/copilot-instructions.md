# Contribute to the browser-sourced API client generator

Apply these rules to source, generated clients, tests, command help, documentation, reviews and PR descriptions. Read `PLAN.md` for stage contracts, `ARCHITECTURE.md` for design and `tests/README.md` for tests.

## Make code easy to follow

- Put the main operation first. Place private helpers below their first caller. Keep definitions earlier when Python needs them at import time, as with decorators and defaults.
- Use guard clauses. Return, raise or continue when the outcome is known. Keep the main path flat. Use deeper nesting only when it expresses a real dependency, such as cleanup inside a context manager.
- Split multi-step processing into named stages. Save intermediate values when they explain what a step produces or give an assertion a clear subject. Name functions and variables for their role. Use generator expressions, comprehensions or `filter` where they clarify a stage. Consume a generator once. Use a list when you need two passes. Keep an explicit loop for side effects, ordered actions or distinct failure handling.
- Give each function one job. Name inputs, results and limits for their purpose. Include units in size and time limits. Use blank lines between logical steps and standard Python spacing between definitions. Break long expressions into readable blocks.
- Pass constants such as limits, timeouts and header policies as named parameters. Use the constant as the default and refer to the parameter inside the function or method.
- Annotate every caller-supplied parameter and the return type of each added or changed Python function and method. Apply this to templates, generated methods, tests and fixture helpers. Use the available input and response types. Use `Any` only where the available contract cannot describe the value.
- Give every function, method and test a docstring. Describe each caller-supplied parameter in an `Args:` section. Explain return values, side effects and failures that callers need to know. For tests, state the scenario and observable result.
- Keep comments that explain a constraint, a required order or a decision the code cannot express.

## Preserve the public contract

- Reuse the component that owns the behavior. Delegate request builders and response models to the upstream SDK generator. Edit structured configuration through its parser and preserve unrelated fields.
- Validate external input at the boundary. Use dataclasses for shared records and check their constraints at construction. Preserve HTTP field names when mapping them to Python arguments and CLI flags. Produce the same names and order for equivalent inputs.
- Keep HTML, JavaScript and generated Python in files or templates. Keep credentials and private data out of packages, logs and fixtures. Preserve the login client when discovery finds zero operations. Require confirmation for writes and never retry a write with an unknown result.

## Prove the change

1. Define the stage contract, implementation steps and completion checks in `PLAN.md` before changing behavior. Keep the plan focused on the target workflows, boundaries and decisions that affect implementation. Record trial results and test counts in the review or handoff. Follow the independent assignments in `tests/README.md`. Reproduce a reported defect before changing the implementation.
2. Separate setup, action and assertions. Name expected and observed values. For generated reads, install the wheel, change server data and check each Python and CLI result against the actual request and current record.
3. Review the current PR diff against its base, including changed production code, templates, fixtures and tests. Check names, intermediate values, spacing, comments, annotations and parameter descriptions by reading the diff. For changes to a generated interface, build its wheel and inspect the installed signatures, parameter help and typing marker in a clean environment. Follow the generated README and compare its commands with installed help.
4. Keep commits focused. Run the affected tests and the standards checker against the PR base before committing. Run the full relevant suite before pushing. Use `.github/pull_request_template.md` for the PR. Report the tested commit, checks and limits.

## Write for the reader

- Start with the action or fact the reader needs. Address the reader as “you”. Use active voice, present tense, everyday words and common verbs. Define project terms on first use. Omit filler, hype, needless apologies and em dashes.
- Keep one idea per sentence and paragraphs to three or four lines. Use task-oriented headings, numbered steps for procedures and bullets for options or prerequisites. Start steps with imperative verbs.
- Use inline code for commands, identifiers, paths, keys and endpoints. Tag fenced code blocks with their language. Use **bold** for UI elements and `<angle_brackets>` for placeholders. Give prerequisites, input sources, expected results and recovery steps. Say which commands change data.
- Verify facts and examples against the source. Never invent flags, endpoints, parameters or behavior. Mark missing or unclear information with `[TBD]`.
