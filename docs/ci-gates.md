# The CI gates in your project

agentfuse ships two checks for a project's own CI. Both are console scripts installed
with the package, read their settings from the project's `pyproject.toml`, and follow
the same exit-code contract: 0 passes, 1 is a finding, and 2 means the check could not
run or decide, which must fail the build too.

## Mutation gate

`agentfuse-mutation-gate` fails a change whose guards the tests do not pin. It checks every line the change adds under `src_paths`. On each line it breaks a comparison, a guard or a `raise`, one mutant at a time, and runs the test files that execute that line. If those tests still pass, the gate is red.

### Install

Install it into the environment your tests run in. The gate runs your test command under its own interpreter, so that interpreter needs your project, its test dependencies and `coverage`. It needs Python 3.12 or newer.

The gate itself imports only the standard library and `coverage`. Install the package without its dependencies, so that the library's runtime dependencies (such as `pydantic>=2.12` and `mcp>=2.3`) stay out of your test environment and cannot conflict with your own pins:

```bash
pip install "coverage[toml]>=7.5"
pip install --no-deps "agentfuse @ git+https://github.com/mohamadtarabulsi/agentfuse"
```

This takes the newest commit of the default branch. In CI, pin the commit you adopted by appending `@` and its full id to the URL (`.../agentfuse@<commit id>`): the gate then changes only when you move the pin. A newer gate may mutate more, and turn red a change that an older one passed. `pip check` then reports agentfuse's dependencies as missing, or as conflicting with the versions your project pins (`pydantic`, say), which is expected for this install. If your project already uses agentfuse as a library, the gate is installed with it: add `coverage[toml]>=7.5` (the dependency the `gate` extra names) to your test dependencies instead. agentfuse is not published on PyPI, so always install from the URL or from a wheel you build: `pip install 'agentfuse[gate]'` without the URL finds nothing, or whatever project takes that name later.

### Configure

Settings live in `[tool.agentfuse.mutation]` in `pyproject.toml`, read from the commit under test. The values below are examples:

```toml
[tool.agentfuse.mutation]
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
| `exclude_tests` | Repository-relative globs of test files that are never run; may be empty. Use it for tests that need infrastructure the gate's job lacks, or that never execute `src_paths`. The gate passes each test file to the test command by name, which bypasses pytest's `collect_ignore`, `norecursedirs` and `testpaths`: list here any file under `test_paths` that matches `test_globs` but that your own pytest run never collects, such as sample inputs named like tests. |
| `import_roots` | Directories put first on `PYTHONPATH`, so that the tests import the scratch copy rather than an installed copy of the package. The default is the directory above the top-level package of each `src_paths` entry, found by its `__init__.py`: `src` for `src/yourpkg`, `.` for a top-level package. A namespace package has no `__init__.py`, so for `src/acme/bank` imported as `acme.bank` the default is `src/acme`, which is wrong: set `import_roots = ["src"]`, or `pythonpath = ["src"]` in your pytest settings. |
| `runner_image` | Empty: run on the host. An image name: run every command in `docker run --network host` as the gate's user. The scratch copy is mounted at `/work` and every `AGENTFUSE_*` variable is passed through by name. The image needs `python` on its `PATH`, with the project's test dependencies and `coverage`. Host networking needs Docker Engine on Linux. |

The gate refuses these with exit 2, and the message names the key:

- an unknown key, a wrong type or an empty list (`exclude_tests` may be empty);
- a path that is not a directory in the commit (names are case-sensitive);
- a `test_command` of another shape.

### Run

From the repository's top level:

```bash
agentfuse-mutation-gate --base origin/main             # checks HEAD; --base defaults to $MUTATION_BASE, then origin/main
agentfuse-mutation-gate --base main --head feature     # any commit; it need not be checked out
```

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Green. Every mutant was killed: the covering tests failed on it twice, and passed again on the unmutated source afterwards. A change that adds nothing the gate mutates is green too, with 0 mutants. When it adds Python lines under `src_paths` that hold nothing to mutate (only docstrings, arithmetic or logging, say), the gate prints a note that nothing was checked. |
| 1 | Red. A mutant survived (the covering tests still pass on it), or no test executes the line of a mutant, such as a changed guard or an added `raise` (UNTESTED). |
| 2 | Undecidable. Never treat 2 as a pass. See the causes below. |

Causes of exit 2:

- the settings or the diff cannot be read;
- the unmutated tests fail;
- coverage recorded nothing under `src_paths`;
- a run errors (for example, a mutant that breaks import) or times out (see below);
- a kill did not repeat (the second run on the mutant passed, or the clean re-run failed);
- a mutant cannot be written into the source exactly;
- the gate received SIGTERM (it kills the running tests and removes its scratch copy first);
- the report cannot be written to standard output (a reader such as `| head` went away);
- the gate itself failed.

A CI step fails on any nonzero exit, so 2 fails the job.

A mutant that makes the code loop forever, such as `raise` replaced by `pass` in the only exit of a `while True:` loop, runs until `mutant_timeout_s` and is undecidable. Give the test command a per-test timeout well below `mutant_timeout_s`, so that the test fails instead and the mutant counts as killed: with the pytest-timeout plugin, add `"--timeout=10"` (an example value) to `test_command`. Or mark the line with the pragma (see below).

### Requirements

- **Full history.** The gate diffs `--head` against its merge base with `--base`. In CI, check out with `fetch-depth: 0`. Without a merge base the result is undecidable.
- **`coverage` in the interpreter that runs the tests** (see [Install](#install)). Each test file runs once under `python -m coverage run`.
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
- **Stopping it.** On SIGTERM (what `timeout`, `docker stop` and a cancelled CI job send) or Ctrl-C, the gate kills the running tests' process group (under `runner_image`, it also stops the container with `docker kill`) and removes its scratch copy before it exits. SIGTERM or Ctrl-C that lands while the copy is being removed does not stop the removal; if the copy cannot be removed, the gate prints its path. After SIGTERM the exit code is 2.

### What it mutates, and what it does not

These are mutated, on lines the change adds under `src_paths` only:

- comparisons flipped: `<` to `>=`, `<=` to `>`, `==` to `!=`, `in` to `not in`, `is` to `is not`, and back;
- boundaries shifted: `<` to `<=`, `>` to `>=`, and back;
- integer literals in a comparison moved by one in each direction;
- guard branches deleted: an `if` or `elif` with no `else` whose body ends in `raise` or `return` is replaced by `pass`;
- an added `raise` replaced by `pass`: in an `else` or `except` branch, a `match` case, or anywhere else. The `raise` that ends a guard is covered by deleting the guard. `raise NotImplementedError` (a stub), `raise StopIteration` and `raise StopAsyncIteration` (the end of an iteration, whose mutant would loop forever) are left alone.

An `if` also counts as changed when the change adds the `raise` that ends one of its branches, or the `return` that ends a guard, even if the condition's own line is untouched. Turning `log.warning("overdraft")` into `raise LimitError("overdraft")` under an existing `if amount > balance:` therefore mutates that condition and deletes the guard. The same holds when the new `raise` or `return` ends a block nested at the end of the branch: an inner `if` branch, a `with` block, a `try` handler, `else` or `finally` (or the body of a `try` without `except`), or a `match` case. Every `if` condition on the way counts as changed, and so does the `if` guard of that `match` case: under `if amount > balance:` then `if strict:`, both conditions are mutated, and a new `else: raise` at the end of an `elif` chain makes every condition of the chain count. A loop or a nested function ends the way up.

Any edit to that `raise` or `return` counts as adding it, a new message or a renamed exception included. Rewording a refusal therefore re-checks the condition above it, and turns the gate red if the tests never pinned its boundary, although the change did not touch the condition.

A mutant changes only the text of that operator, literal or statement. Comments, formatting and line numbers stay as they are, so a test that reads the source cannot tell a mutant by its layout.

These are not checked:

- caps written as `min(...)` or `max(...)`;
- `and`, `or` and `not`;
- arithmetic and assignments;
- an `if` that clamps a value without `raise` or `return`, and an `if` with an `else` unless the change adds the `raise` that ends one of its branches;
- the condition of a branch that refuses by calling a function (`reject(...)`, `abort(...)`) or skips with `continue` or `break`, when the change edits only the branch: only an added `raise`, or a `return` that ends a guard, makes the condition count as changed. Test its boundary yourself, or write the refusal as a `raise` in the branch;
- a `return` other than the one that ends a guard;
- limits that are not integer literals, such as `Decimal("100")`, floats or named constants (only the operator next to them is flipped);
- the script entry check `if __name__ == "__main__":` itself, which the tests import rather than run. The code under it is mutated like any other, and since no test runs it, its mutants are UNTESTED (red): keep that code in a function the tests call (`raise SystemExit(main())`), or mark its lines with the pragma;
- comparisons inside a self-documenting f-string field (`f"{amount > cap=}"`, also parenthesised: `f"{(amount > cap)=}"`) and inside any t-string field (`t"{amount > cap}"`, Python 3.14), whose text Python also copies into a string;
- deleted lines, and lines that a rename only moves;
- files outside `src_paths`, such as SQL migrations, scripts and configuration.

A guard at module level whose mutant breaks import makes pytest exit 2, so it is undecidable. A `raise` no test can reach, such as the default case of a `match` that covers every value, is reported UNTESTED. Mark such a line, or a line whose mutant is equivalent, with `# mutation: skip <reason>`. The pragma skips every mutant on that line: put it on the `raise` line itself (not on its `case _:` or `else:` line). A guard's deletion belongs to its `if` line.

### Cost

Every run is a fresh interpreter, limited by `mutant_timeout_s`:

1. one `pytest --help` run;
2. the baseline: every test file once under coverage, whatever the diff touches;
3. one run per mutant, of only the test files that executed its line, and a second run for each mutant those files fail on;
4. one re-run on the clean source per distinct set of test files that killed a mutant.

`<`, `<=`, `>` and `>=` give 2 mutants each (a flip and a boundary shift); `==`, `!=`, `in`, `not in`, `is` and `is not` give 1 (a flip). Each integer literal in a comparison gives 2 more, a guard 1 and an added `raise` outside a guard 1. For example, `if amount > cap: raise ...` gives 3, and `if currency == "EUR": raise ...` gives 2. The baseline dominates small changes. On this repository, the self-test (one changed guard, 3 mutants, a baseline that runs every test file under `tests/`, the gate's own tests among them) takes a few minutes. Use `exclude_tests` for test files that can never execute `src_paths`.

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
      # Placeholder: install your project and its test dependencies (pytest included) your usual way.
      - run: pip install -e '.[dev]'
      # The gate without agentfuse's runtime dependencies, which could clash with your pins.
      - run: |
          pip install "coverage[toml]>=7.5"
          pip install --no-deps "agentfuse @ git+https://github.com/mohamadtarabulsi/agentfuse@${GATE_REF}"
        env:
          GATE_REF: main            # replace with a commit id, so that the gate changes only when you move it
      - run: agentfuse-mutation-gate --base "origin/${{ github.base_ref }}"
```

If the tests need services such as Postgres or Redis, add them to the job as `services:`, as this repository's own CI does.

## Point-in-time scan

`agentfuse-pit-check` is a lint that fails the build when code reads a point-in-time (bitemporal) table without bounding both of its time axes. It reads SQL in Python strings and in `.sql` files, needs no database, and uses only the standard library. It is for projects that train models or run backtests on history; it has nothing to check in an agent's own code.

### Install and run

The scan imports only the standard library. Install the package without its dependencies, so that the library's runtime dependencies (such as `pydantic>=2.12` and `mcp>=2.3`) stay out of your environment and cannot conflict with your own pins:

```bash
pip install --no-deps "agentfuse @ git+https://github.com/mohamadtarabulsi/agentfuse"
agentfuse-pit-check                      # scan the configured paths, from the repository root
agentfuse-pit-check src/reports          # scan these paths instead of the configured ones
agentfuse-pit-check --repo path/to/repo
```

`pip check` then reports those dependencies as missing, which is expected for this install. If your project already uses agentfuse as a library, the scan is installed with it.

Each finding goes to standard output as `path:line: message`; a summary goes to standard error.

| Code | Meaning |
| --- | --- |
| 0 | Clean. |
| 1 | Findings: an unbounded read, a Python string with too many combinations of conditional parts to check, or an exemption marker that has no reason or no statement to attach to. |
| 2 | The scan could not run: the section is missing, a key is unknown or malformed, a configured path does not exist or is a file that is neither `.py` nor `.sql`, there is nothing at all to scan, a directory cannot be listed, or a file cannot be read, parsed or checked (for example, it is nested too deeply). Never treat 2 as a pass. |

### Configure

Settings live in `[tool.agentfuse.pit]` in `pyproject.toml`. The values below are examples:

```toml
[tool.agentfuse.pit]
tables = ["pit_observations", "prices_bt"]  # required: the point-in-time tables
paths = ["src", "sql"]                      # required: files or directories to scan (.py and .sql)
exclude = ["src/legacy/*"]                  # optional: globs on repository-relative paths
event_column = "event_time"                 # optional: the default event-time column (this is the default)
knowledge_column = "knowledge_time"         # optional: the default knowledge-time column (this is the default)

[tool.agentfuse.pit.columns]                # optional: other column names for one table
prices_bt = ["valid_from", "recorded_at"]   # [event column, knowledge column]
```

| Key | Meaning |
| --- | --- |
| `tables` | Table names without a schema. A read matches on the last part of its name, so `public.prices_bt` and `"prices_bt"` are both `prices_bt`. Names are case-insensitive. |
| `paths` | Files or directories, relative to the repository root. |
| `exclude` | `fnmatch` globs against repository-relative paths; `*` also matches `/`. A pattern that matches a directory skips everything below it. A leading `./` and a trailing `/` are ignored, so `src/legacy/` and `src/legacy` are the same; an absolute pattern is refused. |
| `event_column`, `knowledge_column` | The time columns every table in `tables` has unless `columns` says otherwise. They must differ. |
| `columns` | Per-table pairs `[event column, knowledge column]`. Each table named here must be in `tables`. |

Below a configured path, `.git`, `.venv`, `site-packages`, `node_modules`, `__pycache__` and any directory that holds a `pyvenv.cfg` are always skipped, and so are `venv`, `build` and `dist` unless they hold an `__init__.py` (a package with one of those names is scanned). Symlinked directories are followed, and each real directory is scanned once. Suffixes match in any case, so `LEGACY.SQL` is scanned. Python files are read the way Python reads them (a UTF-8 BOM or a coding declaration is honoured); `.sql` files must be UTF-8, with or without a BOM. Unknown keys are refused, so a typo fails the build instead of being ignored.

### What it checks

A query block reads a table through `FROM`, `JOIN`, a comma in the `FROM` list, `FROM ONLY`, `USING` in `DELETE` or `MERGE`, `TABLE name` where a query can start (at the start of a statement, after `AS`, after an `INSERT INTO` target or a CTE list, in `DECLARE ... CURSOR FOR`, and in PL/pgSQL `FOR ... IN`, `OPEN ... FOR` and `RETURN QUERY`), or `COPY name TO` (psql's `\copy` too). Every block that reads a configured table must bound both of that table's time columns with conditions joined by `AND` in its `WHERE` or `ON` clause. An `OR` at the top of a condition voids the bounds in it.

- Accepted bounds: `col <= x`, `col < x`, `x >= col`, `x > col` and `col BETWEEN a AND b`, also in parentheses. A conjunct with `NOT` or `IS` outside parentheses is not a bound (`NOT $1 >= col`, `col <= $1 IS NOT TRUE`).
- When the table has an alias, the bound must use that alias. An unqualified column counts only when the block reads a single source and has no `JOIN`.
- A `WHERE` bound counts for every table its statement read before it. An `ON` bound counts only for the tables that condition filters: both sides of an inner join, the joined side of `LEFT JOIN`, the preceding side of `RIGHT JOIN`, neither side of `FULL JOIN`, and never the `USING` source of `MERGE`. The `WHERE` of `ON CONFLICT ... DO UPDATE` filters the update, not the rows read.
- A comparison in the `SELECT` list, inside `CASE`, or on an interpolated qualifier (`{alias}.knowledge_time`) is not a bound. `IS [NOT] DISTINCT FROM` is read as a comparison, not as a `FROM` clause, and `CREATE STATISTICS ... FROM name` is not a read.
- Statements are told apart by `;`, and also without one: a `SELECT` after a `WHERE`, an `INSERT`, `UPDATE`, `DELETE` or `MERGE` after a `FROM` list or `WHERE` (except `DO UPDATE`, `THEN UPDATE` and `FOR UPDATE`), and the body after the `LOOP` of a PL/pgSQL loop header start a new statement. So a named-query file without semicolons and a `FOR r IN SELECT ... LOOP UPDATE ... WHERE ...` body are checked statement by statement. For the same reason `loop` is not read as a table alias.
- In a script, the rows that follow `COPY ... FROM stdin;` or psql's `\copy ... from stdin` are data, as psql reads them: they are skipped up to the `\.` line that ends them, so a quote or `/*` in a row does not hide the statements after it. If no `\.` line follows, the text after the statement is checked as SQL. A `--` comment ends at a line feed or a carriage return.

It catches:

- a table name that is interpolated: `{...}`, `{{ ... }}` (templated SQL), `${...}`, `%s` and `%(name)s`, also when quoted (`"{table}"`, `"{schema}"."{table}"`) or written against other text (`pit_{kind}`, `{prefix}_observations`). It is treated as a point-in-time table, so it must be bounded with one of the configured column pairs. A module-level string constant that is bound nowhere else in its module is substituted, so `f"... FROM {TABLE} ..."` and `"... FROM {} ...".format(TABLE)` are checked against the real table. A constant that the module binds again (an assignment, a parameter, an import, a function or class, `except ... as` or a match capture of the same name) is treated as unknown;
- a table name that other code supplies, which is treated the same way: a psql variable (`FROM :tbl`), a `string.Template` name (`FROM $table`), and a `FROM` or `JOIN` at the end of a string that starts with `SELECT`, `WITH` or a write word, such as `sql.SQL("SELECT * FROM ") + sql.Identifier(name)`. A module constant that ends in `FROM` and that every use folds into a longer string is checked in those strings instead (a string with too many combinations of conditional parts to check, below, does not count as such a use);
- quoted and schema-qualified names, `FROM ONLY` and comma joins;
- a bound that is commented out: `--` and `/* */` comments, nested ones included, are removed first;
- a bound on another table's alias, or one that appears only in the `SELECT` list;
- a bound in the `ON` clause of an outer join that does not filter the table, as above;
- an unbounded read in any part of a query: each `UNION`, `INTERSECT` or `EXCEPT` branch, each statement, each subquery, each CTE body (data-modifying ones such as `WITH moved AS (INSERT ... SELECT ...)` included) and each dollar-quoted function or `DO` body is checked on its own;
- reads inside `INSERT ... SELECT`, `CREATE VIEW ... AS SELECT`, `CREATE TABLE ... AS SELECT` or `AS TABLE`, `UPDATE ... FROM`, `DELETE ... USING`, `MERGE ... USING` and `COPY ... TO`.

In Python, a string is checked as SQL when, with comments removed, it:

- starts with `SELECT`, `(`, `INSERT INTO`, `DELETE FROM`, `MERGE INTO`, `TABLE name`, `COPY name [(columns)] TO`, `COPY (`, `DO` followed by a quoted or dollar-quoted body, or `DECLARE name [...] CURSOR [WITH HOLD] FOR`;
- starts like a statement: `UPDATE name [AS alias] SET`, `CREATE [OR REPLACE] [TEMP | TEMPORARY | UNLOGGED | MATERIALIZED ...] VIEW | TABLE | FUNCTION | PROCEDURE | RULE | TRIGGER`, or `WITH [RECURSIVE] name [(columns)] AS (`;
- is a fragment: starts with `FROM` or a `JOIN` (`LEFT JOIN`, `CROSS JOIN` and so on), or starts with an interpolation and contains `FROM`, `JOIN` or `USING`;
- or has `SELECT` before `FROM` anywhere.

Docstrings are skipped. `bytes` literals that are valid UTF-8 are read like strings. Strings built in these ways are read as one string:

- implicit and `+` concatenation, and f-strings;
- `"...".format(...)` and `"..." % ...` on a literal or a module constant: an argument the scan can read as text (a literal, a module constant, or a conditional of those) is filled in; any other argument, and any field with a format spec or a conversion other than `s` (`{!r}`, `{:>10}`, `%d`), becomes a placeholder;
- `"sep".join([...])` of a literal list (inline, or through a name bound once in the same function);
- `sql = "..."` followed directly by `sql += "..."` statements.

A conditional part (`"FROM a" if c else "FROM b"`) is read with each of its branches, in every combination with the string's other conditional parts, so a branch that adds the table is checked with the filters the rest of the string adds. A string with more than 256 such combinations (eight optional `" AND ..." if x else ""` filters beside a two-way table choice, for example) is itself a finding, because not every combination is checked; the scan still checks a sample of them and reports what it finds there. Split such a query, for example by collecting the optional filters in a list that the code appends to and joins (the scan reads that join as a placeholder), or exempt it.

Any other part that is not literal (a call, a variable, a dictionary lookup) becomes a placeholder, and the strings inside it, such as a helper's argument, are checked on their own. Such a string is checked only if it looks like SQL by itself (the list above): a fragment such as `"FROM pit_observations o"` is checked, and flagged when the bounds come from another part of the query, while `", pit_observations o"` or `"count(*) FROM pit_observations o"` held in a variable is not read as SQL, so the table it adds is not seen. Put the bounds in the fragment that names the table, or exempt it.

A module constant that holds the head of a query (`_BASE = "SELECT o.sid, o.value FROM pit_observations o"`) is checked on its own as well as in each string that uses it, so it is flagged even when every use adds the bounds. Exempting the constant on its own line (`# pit: exempt each use adds the bounds`) is safe within the module: each string there that uses it is still checked with its text, so an unbounded use is still flagged. A use in another module is not seen.

### Exemptions

A read that must see every stored version can be exempted. An exemption needs a reason; a marker without one is itself a finding.

```sql
-- pit: exempt audit counts every stored version
SELECT count(*) FROM pit_observations;
```

- In SQL, a comment that starts with `pit: exempt <reason>` (`--` or `/* ... */`). At the end of a line it attaches to the token before it; on a line of its own, to the token after it. Parentheses, `;` and set operators are passed over. It exempts the statement or subquery that token belongs to, with that statement's own subqueries. A marker with nothing to attach to (for example, after the last statement) is reported.
- In Python, a comment that starts with `# pit: exempt <reason>`, or that segment after another one, as in `# noqa: S608 # pit: exempt <reason>`. It exempts every string that has a line on that physical line, and every statement in those strings. A pragma on a line with no SQL string is reported, so a stale one does not linger. Text such as `# TODO remove pit: exempt` is not a pragma.

### Limits

The scan is a lint, not a SQL parser, and it does not prove a query correct.

- It sees SQL only inside one string expression or one `.sql` file. It does not check queries assembled across functions or modules, built by a query builder (SQLAlchemy Core or ORM, for example), run as dynamic SQL in `EXECUTE format(...)`, or written as single-quoted function or `DO` bodies (`DO 'BEGIN ... END'`). A constant imported from another module is treated as unknown.
- Text that is added only on some paths is read as if it were always there: a bound inside a template block such as `{% if %} ... {% endif %}` counts as a bound.
- It does not recognise a bound placed outside the block that names the table, such as in the query that wraps a CTE or a derived table. Equality, `IN`, row comparisons, arithmetic on the column (`col - interval '1 day' <= x`), a cast on the column (`col::date <= x`, which also widens the bound to the whole day) and a column inside a function call are not bounds either. Such reads are flagged and need a rewrite or an exemption.
- It does not check that the bound value is the decision instant: `event_time <= now()` passes.
- An interpolated name followed by parentheses (`FROM {fn}($1)`) is read as a function call, not as a table.
- Prose that starts like SQL (`Select rows from pit_observations to continue`, `From pit_observations, ...`, or the mailbox line `b"From " + sender`, read as a table supplied by other code) and an f-string that starts with an interpolation and mentions `FROM` (`f"{n} rows from {table}"`) are checked as SQL. Prose that starts with `Select` and ends in `from` (`Select the account to transfer from`) reads as a query whose table is appended elsewhere. Exempt such a line, or reword it.
- A file nested too deeply to check (about a thousand levels of parentheses in SQL, or Python that the interpreter itself cannot parse, such as a `+` chain of about ten thousand operands) exits 2; exclude it with `exclude`.
- A large `.sql` file is costly: on one test machine a 20 MB file of `INSERT` statements took about 15 seconds and 1 GB of memory (roughly 50 times the file's size). The data rows of `COPY ... FROM stdin` are skipped and cost little. Exclude data dumps and large seed files with `exclude`.

The runtime guards (`require_asof`, `PitStore`) and tests that read restated data as of earlier instants are the real check. Keep both.

### GitHub Actions

```yaml
  pit-check:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install --no-deps "agentfuse @ git+https://github.com/mohamadtarabulsi/agentfuse"
      - run: agentfuse-pit-check
```
