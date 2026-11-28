# Contribute to the browser-sourced API client generator

Apply these rules to source, generated clients, tests, command help, documentation, reviews and PR descriptions. Read `PLAN.md` for stage contracts, `ARCHITECTURE.md` for design and `tests/README.md` for tests.

## Make code easy to follow

- Put the main operation first. Place private helpers below their first caller. Keep definitions earlier when Python needs them at import time, as with decorators and defaults.
- Use guard clauses. Return, raise or continue when the outcome is known. Keep the main path flat. Use deeper nesting only when it expresses a real dependency, such as cleanup inside a context manager.
- Split multi-step data processing into named stages. Use generator expressions, comprehensions or `filter` where they clarify each stage. Save intermediate generators in descriptive variables. Consume each once. Use a list when you need two passes. Keep an explicit loop for side effects, ordered actions or distinct failure handling.
- Give each function one job. Name inputs, results and limits for their purpose. Include units in size and time limits. Use blank lines between logical steps and standard Python spacing between definitions. Break long expressions into readable blocks.
- Write a docstring for every function, method and test, including generated public methods. Describe what the caller gets or what the test proves. If a line needs a comment to explain what it does, try a clearer name or a smaller function first. Keep comments that explain a constraint, a required order or a decision that still needs explanation.

## Preserve the public contract

- Reuse the component that owns the behavior. Delegate request builders and response models to the upstream SDK generator. Edit structured configuration through its parser and preserve unrelated fields.
- Validate external input at the boundary. Use dataclasses for shared records and check their constraints at construction. Preserve HTTP field names when mapping them to Python arguments and CLI flags. Produce the same names and order for equivalent inputs.
- Keep HTML, JavaScript and generated Python in files or templates. Keep credentials and private data out of packages, logs and fixtures. Preserve the login client when discovery finds zero operations. Require confirmation for writes and never retry a write with an unknown result.

## Prove the change

1. Define the stage contract. Follow the independent agent assignments in `tests/README.md`. Use a fresh acceptance-test author before implementation and a separate user for the generated client. Reproduce defects before fixing them.
2. Separate setup, action and assertions. Name expected and observed values. For generated reads, install the wheel, change server data and check each Python and CLI result against the actual request and current record.
3. Keep commits focused. Run the affected tests before committing and the full relevant suite before pushing. In the PR, describe the resulting behavior, usage, verification and limits. Identify the tested commit.

## Write for the reader

- Start with the action or fact the reader needs. Address the reader as “you”. Use active voice, present tense, everyday words and common verbs. Define project terms on first use. Omit filler, hype, needless apologies and em dashes.
- Keep one idea per sentence and paragraphs to three or four lines. Use task-oriented headings, numbered steps for procedures and bullets for options or prerequisites. Start steps with imperative verbs.
- Use inline code for commands, identifiers, paths, keys and endpoints. Tag fenced code blocks with their language. Use **bold** for UI elements and `<angle_brackets>` for placeholders. Give prerequisites, input sources, expected results and recovery steps. Say which commands change data.
- Verify facts and examples against the source. Never invent flags, endpoints, parameters or behavior. Mark missing or unclear information with `[TBD]`.
