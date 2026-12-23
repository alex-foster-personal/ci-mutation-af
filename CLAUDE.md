# Notes for coding agents

- The tool is one module, `ci_mutation_af/mutate.py`. Tests are in `tests/`, a runnable example in `examples/demo/`.
- Test with `uv run pytest -q`.
- A run that cannot measure must end UNKNOWN (exit 3), never as a score or a smaller set of targets.
- The checkout under test is never written; all mutation happens in a temporary copy.
- Keep README claims and "Known gaps" true when behaviour changes.
- Test data is made up (example.com, Example Person).
