# The CI gates in your project

failclosed ships two checks for a project's own CI. Both are console scripts installed
with the package, read their settings from the project's `pyproject.toml`, and follow
the same exit-code contract: 0 passes, 1 is a finding, and 2 means the check could not
run or decide, which must fail the build too.

## Mutation gate

`failclosed-mutation-gate` fails a change whose guards the tests do not pin. It checks every line the change adds under `src_paths`. On each line it breaks a comparison or a guard, one mutant at a time, and runs the test files that execute that line. If those tests still pass, the gate is red.

### Install

Install it into the environment your tests run in. The gate runs your test command under its own interpreter, so that interpreter needs your project, its test dependencies and `coverage` (the `gate` extra). It needs Python 3.12 or newer.

```bash
pip install "failclosed[gate] @ git+https://github.com/mohamadtarabulsi/failclosed"
```

### Configure

Settings live in `[tool.failclosed.mutation]` in `pyproject.toml`, read from the commit under test. The values below are examples:

```toml
[tool.failclosed.mutation]
src_paths = ["src/yourpkg"]                 # required
test_paths = ["tests"]                      # required
test_command = ["python", "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]  # required
mutant_timeout_s = 120                      # required: limit for each run, in seconds
test_globs = ["test_*.py", "*_test.py"]     # the default
exclude_tests = ["tests/slow/*"]            # optional
# import_roots = ["src"]                    # default: the directory above each src_path's top-level package
# runner_image = "yourproject-test:local"   # optional: run every command in docker run
```

| Key | Meaning |
| --- | --- |
| `src_paths` | Directories in the repository. Only lines added under them are mutated. |
| `test_paths` | Directories searched for files that match `test_globs`. |
| `test_command` | `["python", "-m", "<module>", ...]`. `python3` and `pythonX.Y` are accepted and mean the gate's own interpreter. A bare `pytest` means `python -m pytest`. A shell, a launcher or a path to another interpreter is refused: run the gate itself inside the project's environment. |
| `mutant_timeout_s` | Limit for every run the gate starts. A run that hits it is undecidable. |
| `test_globs` | Test file names. The default matches pytest's. |
| `exclude_tests` | Repository-relative globs of test files that are never run. Use it for tests that need infrastructure the gate's job lacks, or that never execute `src_paths`. |
| `import_roots` | Directories put first on `PYTHONPATH`, so that the tests import the scratch copy rather than an installed copy of the package. The default (`src` for `src/yourpkg`, `.` for a top-level package) fits most layouts. |
| `runner_image` | Empty: run on the host. An image name: run every command in `docker run --network host` as the gate's user. The scratch copy is mounted at `/work` and every `FAILCLOSED_*` variable is passed through by name. The image needs `python` on its `PATH`, with the project's test dependencies and `coverage`. Host networking needs Docker Engine on Linux. |

The gate refuses these with exit 2, and the message names the key:

- an unknown key, a wrong type or an empty list;
- a path that is not a directory in the commit (names are case-sensitive);
- a `test_command` of another shape.

### Run

From the repository's top level:

```bash
failclosed-mutation-gate --base origin/main             # checks HEAD; --base defaults to $MUTATION_BASE, then origin/main
failclosed-mutation-gate --base main --head feature     # any commit; it need not be checked out
```

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Green. Every mutant was killed: the covering tests failed on it twice, and passed again on the unmutated source afterwards. |
| 1 | Red. A mutant survived (the covering tests still pass on it), or no test executes a changed guard (UNTESTED). |
| 2 | Undecidable. Never treat 2 as a pass. See the causes below. |

Causes of exit 2:

- the settings or the diff cannot be read;
- the unmutated tests fail;
- coverage recorded nothing under `src_paths`;
- a run errors (for example, a mutant that breaks import) or times out;
- a kill did not repeat (the second run on the mutant passed, or the clean re-run failed);
- a mutant cannot be written into the source exactly;
- the gate itself failed.

A CI step fails on any nonzero exit, so 2 fails the job.

### Requirements

- **Full history.** The gate diffs `--head` against its merge base with `--base`. In CI, check out with `fetch-depth: 0`. Without a merge base the result is undecidable.
- **`coverage` in the interpreter that runs the tests** (the `gate` extra). Each test file runs once under `python -m coverage run`.
- **Commit first.** The gate checks the commit `--head`, never the working tree. It runs your tests in a scratch copy of that commit, and the copy holds tracked files only: no generated, git-ignored or submodule files.
  - If your package imports a file generated at build time (a version file, for example), the import must tolerate its absence, or the file must be committed. Otherwise the unmutated tests fail and the gate exits 2; the message says why.
- **Tests that pass on the commit and give the same result every run.**
  - Each test file first runs on its own under coverage. Then each mutant runs against the test files that executed its line. A mutant those files fail on runs a second time. Finally, each set of test files that killed a mutant runs once more on the clean source.
  - A test that leaves state behind makes the kill undecidable.
  - A test that fails now and then can still make a surviving mutant look killed. That takes a failure on both runs of the same mutant and a pass on the clean re-run. Quarantine flaky tests with `exclude_tests`.
- **pytest plugins.** The gate runs `pytest --help` once with your test command and configuration, then adds `--no-cov` if pytest-cov is loaded and `-n 0` if pytest-xdist is loaded, so that its own coverage measurement sees every test.
  - Code that runs only in subprocesses your tests start is not measured. Lines run only there are reported UNTESTED (red). If nothing under `src_paths` is measured at all, the gate exits 2.
- **Run it on the repository's top level.** `--repo` (default: the current directory) must be the top level. A subproject of a monorepo with its own `pyproject.toml` is not supported.
- **Linux or macOS.** Each run leads its own process group, which is killed when the run ends or times out. A process that leaves the group (`setsid`, `start_new_session=True`, a daemon) is not stopped: tests must stop such helpers themselves.

### What it mutates, and what it does not

These are mutated, on lines the change adds under `src_paths` only:

- comparisons flipped: `<` to `>=`, `<=` to `>`, `==` to `!=`, `in` to `not in`, `is` to `is not`, and back;
- boundaries shifted: `<` to `<=`, `>` to `>=`, and back;
- integer literals in a comparison moved by one in each direction;
- guard branches deleted: an `if` or `elif` with no `else` whose body ends in `raise` or `return` is replaced by `pass`.

A mutant changes only the text of that operator, literal or guard. Comments, formatting and line numbers stay as they are, so a test that reads the source cannot tell a mutant by its layout.

These are not checked:

- caps written as `min(...)` or `max(...)`;
- `and`, `or` and `not`;
- arithmetic and assignments;
- an `if` that clamps a value without `raise` or `return`, and an `if` with an `else`;
- limits that are not integer literals, such as `Decimal("100")`, floats or named constants (only the operator next to them is flipped);
- deleted lines, and lines that a rename only moves;
- files outside `src_paths`, such as SQL migrations, scripts and configuration.

A guard at module level whose mutant breaks import makes pytest exit 2, so it is undecidable. Mark such a line, or a line whose mutant is equivalent, with `# mutation: skip <reason>`. The pragma skips every mutant on that line.

### Cost

Every run is a fresh interpreter, limited by `mutant_timeout_s`:

1. one `pytest --help` run;
2. the baseline: every test file once under coverage, whatever the diff touches;
3. one run per mutant, of only the test files that executed its line, and a second run for each mutant those files fail on;
4. one re-run on the clean source per distinct set of test files that killed a mutant.

A comparison operator gives 2 mutants, each integer literal in it 2 more, and a guard 1. For example, `if amount > cap: raise ...` gives 3. The baseline dominates small changes. On this repository, the self-test (one changed guard, 3 mutants, a baseline of 33 test files, the gate's own tests among them) takes a few minutes. Use `exclude_tests` for test files that can never execute `src_paths`.

### GitHub Actions

```yaml
  mutation-gate:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0            # the gate needs the merge base with the target branch
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e '.[dev]' "failclosed[gate] @ git+https://github.com/mohamadtarabulsi/failclosed"
      - run: failclosed-mutation-gate --base "origin/${{ github.base_ref }}"
```

If the tests need services such as Postgres or Redis, add them to the job as `services:`, as this repository's own CI does.
