# ci-mutation-af

`ci-mutation-af` breaks the guards in your code on purpose, one at a time, and checks that your tests notice. It is for people who maintain deploy scripts, validation functions and other safety checks, and want CI to fail when one of those checks is untested.

Started Thu 1 Oct 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![The tool breaks a safety check on purpose and no test notices; after one test is added, every break is caught.](docs/demo.svg)

## Requirements

- Linux or macOS with `bash` and `git`
- Python 3.10 or newer
- [uv](https://docs.astral.sh/uv/), needed for `mutmut` targets and for the commands below. The first `mutmut` run downloads `mutmut` and `pytest` from your package index.

## Install

```sh
git clone https://github.com/alex-foster-personal/ci-mutation-af
cd ci-mutation-af
uv sync
uv run ci-mutation-af --help
```

To put the command on your PATH, run `uv tool install .` in the clone. Remove it with `uv tool uninstall ci-mutation-af`.

## Use

Try the example in `examples/demo` from the clone:

```sh
uv run ci-mutation-af --repo examples/demo list
uv run ci-mutation-af --repo examples/demo run booking-guards
uv run ci-mutation-af --repo examples/demo run row-gates
```

In your own repository, add `ci-mutation-af.yaml` at the root ([the example](examples/demo/ci-mutation-af.yaml) shows every key), commit the files it names, then:

```sh
ci-mutation-af list
ci-mutation-af run booking-guards                  # by target name
ci-mutation-af run book.sh                         # or by the file it mutates
ci-mutation-af run booking-guards --results mutation.json
ci-mutation-af changed --base origin/main          # only targets the commits touch
```

`--repo DIR` and `--config FILE` go before the subcommand.

Exit codes:

| code | meaning |
|---|---|
| 0 | every mutant was killed or is listed as equivalent |
| 1 | a mutant survived, or an equivalent entry is stale |
| 2 | usage or configuration error |
| 3 | UNKNOWN: a target could not be measured |

In GitHub Actions, check out enough history for the diff. On a pull request, this runs the targets the request touches and adds the table to the job summary:

```yaml
steps:
  - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
    with:
      fetch-depth: 2
      persist-credentials: false
  - run: pipx install uv
  - run: pipx environment --value PIPX_BIN_DIR >> "$GITHUB_PATH" # for machines without it on PATH
  - run: pipx install git+https://github.com/alex-foster-personal/ci-mutation-af
  - run: ci-mutation-af changed --base HEAD^1
```

## How it works

Only files tracked by git are copied, with their working tree contents, into a temporary directory. There are two kinds of target.

- `hand`: for shell scripts or any text file. Each mutation replaces one exact `find` string, which must occur exactly once. The `test` command first runs on the unmutated copy and must pass, then runs once per mutant. A failing test means the mutant was killed, and so does a run that times out. In `test`, `{repo}` is replaced by the path of your checkout, for example `{repo}/.venv/bin/python -m pytest -q tests`, which borrows the checkout's virtual environment while `python -m` imports from the temporary copy first (flat layouts only, see Known gaps).
- `mutmut`: for Python. [mutmut](https://github.com/boxed/mutmut) runs on a copy of `workdir`, and the mutants whose names match `select` are scored.

Break each guard both ways where that makes sense: removed, and triggering when it should not.

`changed` diffs `HEAD` against its merge base with `--base` and runs the targets whose `watch` globs match. If the configuration file changed, or git cannot produce the diff, every target runs.

A mutant that no test can tell from the original goes under `equivalent` with a one-line reason. If it is later killed, or no longer generated, the entry is reported as stale.

The configuration file runs shell commands, so treat it like any other CI script.

## Test

```sh
uv run pytest -q
```

The tests create throwaway git repositories in the temporary directory. One of them runs `mutmut`, so it needs uv and, the first time, network access.

## Known gaps

- Any failure of the test command counts as a kill, including a mutant that is only a syntax error. Write `replace` strings that leave the file valid.
- A timeout stops the test shell but not processes it started, which can keep running after the run has moved on.
- Tests must use the files in the temporary copy. A test that imports an installed copy of your code (for example an editable install of your checkout) never sees the mutant, which then survives.
- `mutmut` targets run with only `mutmut` and `pytest` installed, so the code and tests in `workdir` cannot import other third-party packages. `workdir` must not have its own `pyproject.toml`.
- mutmut numbers its mutants, so editing a function can change which mutant an `equivalent` entry refers to. Check those entries after edits.
- mutmut's `suspicious` results are counted with timeouts, as killed.
- `changed` looks at commits only, not uncommitted edits. In `watch` globs, `*` also matches `/`.
- Mutants run one at a time for `hand` targets.
- Not tested on Windows.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
