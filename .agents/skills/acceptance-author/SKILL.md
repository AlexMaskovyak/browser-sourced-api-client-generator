---
name: acceptance-author
description: Write acceptance tests from an agreed public contract before another contributor changes the generator or generated client.
---

# Write the acceptance test first

Use a fresh agent assignment. Start from the supplied base revision, the stage contract, the public test fixture and the repository's test conventions. If you already worked on the implementation or saw its proposed patch, return the assignment for a new agent.

1. Identify the input, the action a caller takes and the observable result. Choose an independent source for the expected value. For an installed read, use the disposable backend's current record and request log. Keep its answer out of the input to the generator.
2. Write the smallest test that distinguishes success from the reported failure. Place it with the stage it proves. Use synthetic data. Type the test and fixture helpers, document their parameters and expected result, and separate preparation, the call under test and assertions. Leave production code to the implementer.
3. Run the test against the base revision. Record the exact command, directory, revision and first failed assertion. If setup fails, fix the test setup and rerun. If the behavior already passes, report that result and which case it covers. Claim a reproduced defect only after observing that defect.
4. Hand the coordinator the test diff or commit and the sanitized result. Keep the expectation fixed while the implementer works. If the contract is ambiguous, identify the decision the author of the contract needs to make.
