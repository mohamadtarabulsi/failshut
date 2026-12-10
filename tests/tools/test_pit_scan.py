"""The point-in-time scanner flags reads that do not bound both time axes.

Every test runs the command on a throwaway tree and reads its ``path:line: message``
output, so each one pins behaviour a user sees.
"""

from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from failclosed.tools import pit_scan as pit
from tests.conftest import ROOT

CONFIG = '[tool.failclosed.pit]\ntables = ["pit_observations"]\npaths = ["src"]\n'
BOTH = "event_time <= $1 AND knowledge_time <= $1"
READ = "SELECT value FROM pit_observations"
NO_EVENT = "reads pit_observations without event_time <= asof"
NO_KNOWLEDGE = "reads pit_observations without knowledge_time <= asof"
NO_BOUNDS = "reads pit_observations without event_time <= asof and knowledge_time <= asof"


def aliased(alias: str, *columns: str) -> str:
    """The message for a read through ``alias`` that misses ``columns``."""
    missing = " and ".join(
        f"{alias}.{column} <= asof" for column in columns or ("event_time", "knowledge_time")
    )
    return f"reads pit_observations as {alias} without {missing}"


Scan = Callable[..., tuple[int, list[str]]]
Files = dict[str, str] | str


@pytest.fixture
def scan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Scan:
    """Write files (``src/reader.py`` for a bare string) and run the check on them."""

    def run(files: dict[str, str] | str, config: str = CONFIG) -> tuple[int, list[str]]:
        tree = {"src/reader.py": files} if isinstance(files, str) else files
        (tmp_path / "pyproject.toml").write_text(config)
        for name, body in tree.items():
            target = tmp_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(body))
        capsys.readouterr()
        code = pit.main(["--repo", str(tmp_path)])
        return code, capsys.readouterr().out.splitlines()

    return run


# --------------------------------------------------------------------------- the basics


def test_both_bounds_pass(scan: Scan) -> None:
    assert scan(f'SQL = "SELECT value FROM pit_observations WHERE {BOTH}"\n') == (0, [])


def test_missing_knowledge_bound_is_flagged(scan: Scan) -> None:
    code = """
    def read(conn, asof):
        return conn.fetch(
            "SELECT value FROM pit_observations o "
            "WHERE o.event_time <= $1 ORDER BY o.event_time DESC",
            asof,
        )
    """
    assert scan(code) == (
        1,
        [f"src/reader.py:4: {aliased('o', 'knowledge_time')}"],
    )


def test_joins_fstrings_and_concatenation_are_scanned(scan: Scan) -> None:
    code = """
    COLUMNS = "value"
    A = f"SELECT {COLUMNS} FROM series s JOIN pit_observations p ON p.series_id = s.id"
    B = "SELECT value FROM " + "pit_observations WHERE knowledge_time <= $1"
    """
    assert scan(code) == (
        1,
        [
            f"src/reader.py:3: {aliased('p')}",
            f"src/reader.py:4: {NO_EVENT}",
        ],
    )


def test_writes_and_exemptions_are_not_reads(scan: Scan) -> None:
    code = """
    W = "INSERT INTO pit_observations (series_id) VALUES ($1)"
    D = "DELETE FROM pit_observations WHERE series_id = $1"
    U = "UPDATE pit_observations SET value = $2 WHERE series_id = $1"
    X = "SELECT count(*) FROM pit_observations -- pit: exempt audit of every version"
    O = "SELECT value FROM other_table"
    """
    assert scan(code) == (0, [])


def test_bad_config_or_unparsable_source_exits_2(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.failclosed.pit]\ntables = []\n")
    assert pit.main(["--repo", str(tmp_path)]) == 2
    (tmp_path / "pyproject.toml").write_text(CONFIG)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "broken.py").write_text("def (:\n")
    assert pit.main(["--repo", str(tmp_path)]) == 2


def test_violations_exit_1(scan: Scan) -> None:
    assert scan('Q = "SELECT * FROM pit_observations"\n') == (1, [f"src/reader.py:1: {NO_BOUNDS}"])


def test_this_repository_is_clean() -> None:
    assert pit.main(["--repo", str(ROOT)]) == 0


# --------------------------------------------------------------------------- reads missed before

BYPASSES = {
    "table name in an f-string": (
        'def read(table):\n    return f"SELECT * FROM {table} WHERE event_time <= $1"\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name concatenated": (
        'def read(table):\n    return "SELECT * FROM " + table + " WHERE event_time <= $1"\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name from .format": (
        'def read(table):\n    return "SELECT * FROM {} WHERE event_time <= $1".format(table)\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name from % formatting": (
        'def read(table):\n    return "SELECT * FROM %s WHERE event_time <= $1" % table\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name from a module constant": (
        'TABLE = "pit_observations"\nQ = f"SELECT * FROM {TABLE} WHERE event_time <= $1"\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    "quoted table": (
        "Q = 'SELECT * FROM \"pit_observations\" WHERE event_time <= $1'\n",
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "quoted schema": (
        "Q = 'SELECT * FROM \"public\".pit_observations WHERE event_time <= $1'\n",
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "schema and quoted table": (
        "Q = 'SELECT * FROM public.\"pit_observations\" WHERE event_time <= $1'\n",
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "FROM ONLY": (
        'Q = "SELECT * FROM ONLY pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "comma join": (
        'Q = "SELECT * FROM symbols s, pit_observations o WHERE s.id = o.symbol_id AND o.event_time <= $1"\n',
        f"src/reader.py:1: {aliased('o', 'knowledge_time')}",
    ),
    "bound commented out with --": (
        'Q = """SELECT * FROM pit_observations WHERE event_time <= $1\n  -- AND knowledge_time <= $2\n"""\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "bound commented out with /* */": (
        'Q = "SELECT * FROM pit_observations WHERE event_time <= $1 /* AND knowledge_time <= $1 */"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "bounds on another table's alias": (
        'Q = "SELECT o.value FROM pit_observations o JOIN fills f ON f.sym = o.sym '
        'WHERE f.event_time <= $1 AND f.knowledge_time <= $2"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "unqualified bounds with two tables": (
        f'Q = "SELECT * FROM pit_observations o JOIN symbols s ON s.id = o.symbol_id WHERE {BOTH}"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "unbounded second UNION branch": (
        f'Q = """{READ} WHERE {BOTH}\nUNION ALL {READ}"""',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    "unbounded INTERSECT branch": (
        f'Q = """{READ} WHERE {BOTH}\nINTERSECT {READ}"""',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    "unbounded EXCEPT branch": (
        f'Q = """{READ} WHERE {BOTH}\nEXCEPT {READ}"""',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    "unbounded second statement": (
        f'Q = """{READ} WHERE {BOTH};\n{READ}"""',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    "bound in the SELECT list": (
        'Q = "SELECT knowledge_time <= $2 AS known, value FROM pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "bounds joined by OR": (
        'Q = "SELECT * FROM pit_observations WHERE event_time <= $1 OR knowledge_time <= $1"\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
    "query after a comment": (
        'Q = """-- update the dashboard cache\nSELECT * FROM pit_observations WHERE event_time <= $1"""\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    "INSERT ... SELECT": (
        'Q = "INSERT INTO snapshot SELECT * FROM pit_observations"\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
    "CREATE VIEW ... AS SELECT": (
        'Q = "CREATE VIEW latest_obs AS SELECT * FROM pit_observations"\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
    "CREATE TABLE ... AS SELECT": (
        'Q = "CREATE TABLE frozen AS SELECT * FROM pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "UPDATE ... FROM": (
        'Q = "UPDATE signals s SET v = p.value FROM pit_observations p WHERE p.series_id = s.id"\n',
        f"src/reader.py:1: {aliased('p')}",
    ),
    "DELETE ... USING": (
        'Q = "DELETE FROM signals s USING pit_observations p WHERE p.series_id = s.id"\n',
        f"src/reader.py:1: {aliased('p')}",
    ),
    "exemption on one statement only": (
        'Q = """SELECT count(*) FROM pit_observations -- pit: exempt audit;\n'
        'SELECT * FROM pit_observations WHERE event_time <= $1"""\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    # Interpolated names that are quoted or written against literal text.
    "quoted interpolated table": (
        "def read(table):\n    return f'SELECT * FROM \"{table}\" WHERE event_time <= $1'\n",
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "quoted interpolated schema and table": (
        "def read(schema, table):\n"
        '    return f\'SELECT * FROM "{schema}"."{table}" WHERE event_time <= $1\'\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name with an interpolated suffix": (
        'def read(kind):\n    return f"SELECT * FROM pit_{kind} WHERE event_time <= $1"\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name with an interpolated prefix": (
        'def read(prefix):\n    return f"SELECT * FROM {prefix}_observations WHERE event_time <= $1"\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "table name with %s inside": (
        'def read(kind):\n    return "SELECT * FROM pit_%s WHERE event_time <= $1" % kind\n',
        "src/reader.py:2: reads an interpolated table without knowledge_time <= asof",
    ),
    "shell-style template": (
        'Q = "SELECT * FROM ${table} WHERE event_time <= $1"\n',
        "src/reader.py:1: reads an interpolated table without knowledge_time <= asof",
    ),
    "templated .sql file": (
        {
            "src/model.sql": "SELECT * FROM {{ ref('pit_observations') }}\nWHERE event_time <= now()\n",
            "src/reader.py": "X = 1\n",
        },
        "src/model.sql:1: reads an interpolated table without knowledge_time <= asof",
    ),
    "interpolated schema, literal table": (
        'def read(schema):\n    return f"SELECT * FROM {schema}.pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    "bound behind an interpolated qualifier": (
        "def read(alias):\n"
        '    return f"SELECT * FROM pit_observations o '
        'WHERE o.event_time <= $1 AND {alias}.knowledge_time <= $1"\n',
        f"src/reader.py:2: {aliased('o', 'knowledge_time')}",
    ),
    # Fragments of a query.
    "fragment that starts with an interpolation": (
        'def read(columns):\n    return f"{columns} FROM pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    "fragment that starts with FROM": (
        'FROM_CLAUSE = "FROM pit_observations o WHERE o.event_time <= $1"\n',
        f"src/reader.py:1: {aliased('o', 'knowledge_time')}",
    ),
    "fragment that starts with LEFT JOIN": (
        'JOIN_CLAUSE = " LEFT JOIN pit_observations o ON o.series_id = s.id"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "fragment joined from a list": (
        'def read(columns, where):\n    return " ".join([columns(), "FROM pit_observations", where])\n',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    "fragment JOIN with unqualified bounds": (
        f'JOIN_CLAUSE = "JOIN pit_observations ON {BOTH}"\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
    # Outer joins and MERGE: an ON condition does not filter the preserved side.
    "ON bounds on the preserved side of LEFT JOIN": (
        'Q = "SELECT * FROM pit_observations o LEFT JOIN symbols s ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "ON bounds on the preserved side of RIGHT JOIN": (
        'Q = "SELECT * FROM symbols s RIGHT JOIN pit_observations o ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "ON bounds in FULL JOIN": (
        'Q = "SELECT * FROM pit_observations o FULL JOIN symbols s ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    "ON bounds in MERGE": (
        'Q = "MERGE INTO snapshot t USING pit_observations o ON t.series_id = o.series_id '
        "AND o.event_time <= $1 AND o.knowledge_time <= $1 "
        'WHEN NOT MATCHED THEN INSERT (series_id) VALUES (o.series_id)"\n',
        f"src/reader.py:1: {aliased('o')}",
    ),
    # Other shapes.
    "TABLE in a Python string": ('Q = "TABLE pit_observations"\n', f"src/reader.py:1: {NO_BOUNDS}"),
    "bound inside a nested comment": (
        'Q = "SELECT * FROM pit_observations WHERE event_time <= $1 '
        '/* a /* b */ AND knowledge_time <= $1 */"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "unterminated dollar quote": (
        'Q = "CREATE FUNCTION f() RETURNS SETOF pit_observations LANGUAGE sql AS $$ '
        'SELECT * FROM pit_observations WHERE event_time <= $1"\n',
        f"src/reader.py:1: {NO_KNOWLEDGE}",
    ),
    "constant with a conversion": (
        'BOUND = "knowledge_time <= $1"\n'
        'Q = f"SELECT * FROM pit_observations WHERE event_time <= $1 AND {BOUND!r}"\n',
        f"src/reader.py:2: {NO_KNOWLEDGE}",
    ),
    "constants concatenated": (
        'HEAD = "SELECT * FROM "\nTABLE = "pit_observations"\nQ = HEAD + TABLE\n',
        f"src/reader.py:3: {NO_BOUNDS}",
    ),
    "join with a separator that is not a literal": (
        "def read(separator):\n"
        '    return separator.join(["SELECT * FROM pit_observations", "WHERE event_time <= $1"])\n',
        f"src/reader.py:2: {NO_BOUNDS}",
    ),
    # Exemption markers must start their comment.
    "Python pragma inside prose": (
        'Q = "SELECT * FROM pit_observations"  # TODO remove pit: exempt once fixed\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
    "SQL marker inside prose": (
        'Q = "SELECT * FROM pit_observations -- see the pit: exempt docs"\n',
        f"src/reader.py:1: {NO_BOUNDS}",
    ),
}


@pytest.mark.parametrize(("files", "expected"), list(BYPASSES.values()), ids=list(BYPASSES))
def test_unbounded_read_is_flagged(scan: Scan, files: Files, expected: str) -> None:
    assert scan(files) == (1, [expected])


CORRECT = {
    "ON bounds on the joined side of LEFT JOIN": (
        'Q = "SELECT * FROM symbols s LEFT JOIN pit_observations o ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n'
    ),
    "ON bounds on the left side of RIGHT JOIN": (
        'Q = "SELECT * FROM pit_observations o RIGHT JOIN symbols s ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n'
    ),
    "ON bounds of an inner join": (
        'Q = "SELECT * FROM pit_observations o JOIN symbols s ON s.id = o.series_id '
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n'
    ),
    "ON bounds of LEFT OUTER JOIN after an inner join": (
        'Q = "SELECT * FROM symbols s JOIN fills f ON f.symbol_id = s.id '
        "LEFT OUTER JOIN pit_observations o ON o.series_id = s.id "
        'AND o.event_time <= $1 AND o.knowledge_time <= $1"\n'
    ),
    "IS NOT DISTINCT FROM": (
        'Q = "SELECT * FROM pit_observations o WHERE o.event_time <= $1 '
        'AND o.series_id IS NOT DISTINCT FROM $2 AND o.knowledge_time <= $1"\n'
    ),
    "IS DISTINCT FROM with unqualified bounds": (
        'Q = "SELECT * FROM pit_observations WHERE event_time <= $1 '
        'AND series_id IS DISTINCT FROM $2 AND knowledge_time <= $1"\n'
    ),
    "parenthesised bounds": (
        'Q = "SELECT * FROM pit_observations WHERE (event_time <= $1) AND (knowledge_time <= $1)"\n'
    ),
    "a comment between the bounds": (
        'Q = "SELECT * FROM pit_observations '
        'WHERE event_time <= $1 /* both axes */ AND knowledge_time <= $1"\n'
    ),
    "OR inside CASE": (
        'Q = "SELECT * FROM pit_observations WHERE CASE WHEN value > 0 OR value < 0 THEN true END '
        f'AND {BOTH}"\n'
    ),
    "a boolean column as a conjunct": f'Q = "SELECT * FROM pit_observations WHERE active AND {BOTH}"\n',
    "a bound written against an interpolation": (
        "def read(asof):\n"
        '    return f"SELECT * FROM pit_observations WHERE event_time <={asof} AND knowledge_time <={asof}"\n'
    ),
    "a set-returning function in FROM": (
        'def read(function):\n    return f"SELECT * FROM {function}($1) AS r"\n'
    ),
    "annotated assignment extended with +=": (
        'def read():\n    sql: str = "SELECT * FROM pit_observations"\n'
        f'    sql += " WHERE {BOTH}"\n    return sql\n'
    ),
    "a pragma after noqa": (
        'Q = "SELECT * FROM pit_observations"  # noqa: S608 # pit: exempt audit counts every version\n'
    ),
    "a marker at the start of the text": (
        'Q = """-- pit: exempt audit counts every version\nSELECT count(*) FROM pit_observations"""\n'
    ),
}


@pytest.mark.parametrize("code", list(CORRECT.values()), ids=list(CORRECT))
def test_bounded_or_exempt_read_passes(scan: Scan, code: str) -> None:
    assert scan(code) == (0, [])


SHADOWS = {
    "a parameter": "def read(BOUND):\n    return BOUND\n",
    "an import alias": "from json import dumps as BOUND\n",
    "a function": "def BOUND():\n    return ''\n",
    "a class": "class BOUND:\n    pass\n",
    "an except clause": "try:\n    pass\nexcept ValueError as BOUND:\n    pass\n",
    "a match capture": "match 1:\n    case BOUND:\n        pass\n",
    "a match rest": "match {}:\n    case {**BOUND}:\n        pass\n",
    "an assignment in a function": "def reset():\n    global BOUND\n    BOUND = ''\n",
}
USES_BOUND = 'Q = f"SELECT * FROM pit_observations WHERE event_time <= $1 {BOUND}"\n'


def test_a_module_constant_is_substituted(scan: Scan) -> None:
    assert scan('BOUND = "AND knowledge_time <= $1"\n' + USES_BOUND) == (0, [])


@pytest.mark.parametrize("shadow", list(SHADOWS.values()), ids=list(SHADOWS))
def test_a_constant_bound_again_is_an_interpolation(scan: Scan, shadow: str) -> None:
    code = 'BOUND = "AND knowledge_time <= $1"\n' + shadow + USES_BOUND
    assert scan(code) == (1, [f"src/reader.py:{code.count(chr(10))}: {NO_KNOWLEDGE}"])


def test_the_repository_read_path_is_checked_not_exempted(scan: Scan) -> None:
    # asof_latest_sql interpolates a validated table name. The scan must see that
    # read: green as shipped, red as soon as either bound is removed.
    source = (ROOT / "src" / "failclosed" / "pit" / "asof.py").read_text()
    line = next(
        n for n, text in enumerate(source.splitlines(), 1) if "FROM {plain_identifier(table)}" in text
    )
    assert scan({"src/asof.py": source}) == (0, [])

    without_knowledge = source.replace(" AND knowledge_time <= $2 ", " ", 1)
    assert without_knowledge != source
    assert scan({"src/asof.py": without_knowledge}) == (
        1,
        [f"src/asof.py:{line}: reads an interpolated table without knowledge_time <= asof"],
    )
    without_event = source.replace(" AND event_time <= $2 ", " ", 1)
    assert without_event != source
    assert scan({"src/asof.py": without_event}) == (
        1,
        [f"src/asof.py:{line}: reads an interpolated table without event_time <= asof"],
    )


def test_an_exemption_marker_needs_a_reason(scan: Scan) -> None:
    assert scan('Q = "SELECT * FROM pit_observations -- pit: exempt"\n') == (
        1,
        [f"src/reader.py:1: {NO_BOUNDS}", "src/reader.py:1: pit: exempt needs a reason"],
    )


def test_an_exemption_covers_its_own_statement(scan: Scan) -> None:
    trailing = """
    Q = '''SELECT count(*) FROM pit_observations; -- pit: exempt audit counts every version
    SELECT * FROM pit_observations'''
    """
    own_line = f"""
    Q = '''SELECT value FROM pit_observations WHERE {BOTH};
    -- pit: exempt the export below copies every version
    SELECT * FROM pit_observations;
    SELECT * FROM pit_observations'''
    """
    subquery = """
    Q = '''SELECT * FROM pit_observations o WHERE o.value > (
      SELECT avg(value) FROM pit_observations -- pit: exempt baseline over every version
    )'''
    """
    assert scan(trailing) == (1, [f"src/reader.py:3: {NO_BOUNDS}"])
    assert scan(own_line) == (1, [f"src/reader.py:5: {NO_BOUNDS}"])
    assert scan(subquery) == (
        1,
        [f"src/reader.py:2: {aliased('o')}"],
    )


def test_a_marker_next_to_a_parenthesis_exempts_only_the_subquery(scan: Scan) -> None:
    before = """\
    SELECT * FROM pit_observations o WHERE o.value > ALL
    -- pit: exempt baseline over every version
    (SELECT value FROM pit_observations);
    """
    after = (
        "SELECT * FROM pit_observations o WHERE o.value > "
        "(SELECT avg(value) FROM pit_observations) -- pit: exempt baseline\n"
    )
    for sql in (before, after):
        assert scan({"src/q.sql": sql, "src/reader.py": "X = 1\n"}) == (1, [f"src/q.sql:1: {aliased('o')}"])


def test_a_marker_with_no_statement_is_reported(scan: Scan) -> None:
    last = "SELECT * FROM pit_observations;\n-- pit: exempt nothing follows\n"
    assert scan({"src/q.sql": last, "src/reader.py": "X = 1\n"}) == (
        1,
        [f"src/q.sql:1: {NO_BOUNDS}", "src/q.sql:2: pit: exempt applies to no statement"],
    )
    after_separator = "; -- pit: exempt audit\nSELECT * FROM pit_observations;\n"
    assert scan({"src/q.sql": after_separator, "src/reader.py": "X = 1\n"}) == (
        1,
        ["src/q.sql:1: pit: exempt applies to no statement", f"src/q.sql:2: {NO_BOUNDS}"],
    )


# --------------------------------------------------------------------------- strings wrongly flagged before


@pytest.mark.parametrize(
    "prose",
    [
        "Load rows from pit_observations for the backtest.",
        "update failed: could not set from pit_observations",
        "Create a report from pit_observations data",
        "With this flag, rows from pit_observations are loaded",
        "Table pit_observations holds every version",
        "Insert rows from pit_observations into the cache",
    ],
)
def test_prose_mentioning_the_table_is_not_sql(scan: Scan, prose: str) -> None:
    assert scan(f'MESSAGE = "{prose}"\n') == (0, [])


def test_log_messages_are_not_sql(scan: Scan) -> None:
    assert scan('def warn(log):\n    log.warning("reading from pit_observations failed, retrying")\n') == (
        0,
        [],
    )


def test_docstrings_are_not_sql(scan: Scan) -> None:
    code = '''
    def load(conn):
        """Load the latest rows from pit_observations."""
        return conn


    def example(conn):
        """Never write SELECT * FROM pit_observations without both bounds."""
        return conn
    '''
    assert scan(code) == (0, [])


def test_between_is_a_bound(scan: Scan) -> None:
    code = (
        'Q = "SELECT * FROM pit_observations WHERE event_time BETWEEN $0 AND $1 '
        'AND knowledge_time BETWEEN $0 AND $2"\n'
    )
    assert scan(code) == (0, [])


def test_reversed_comparisons_are_bounds(scan: Scan) -> None:
    code = """
    A = "SELECT * FROM pit_observations WHERE $1 >= event_time AND $2 >= knowledge_time"
    B = "SELECT * FROM pit_observations o WHERE $1 > o.event_time AND $2 >= o.knowledge_time"
    """
    assert scan(code) == (0, [])


def test_sql_extended_with_plus_equals_is_read_whole(scan: Scan) -> None:
    code = f"""
    def built(asof):
        sql = "SELECT * FROM pit_observations"
        sql += " WHERE {BOTH}"
        return sql
    """
    assert scan(code) == (0, [])


def test_sql_joined_from_a_list_is_read_whole(scan: Scan) -> None:
    code = """
    def built(asof):
        parts = ["SELECT * FROM pit_observations", "WHERE event_time <= $1", "AND knowledge_time <= $2"]
        return " ".join(parts)


    INLINE = "\\n".join(("SELECT * FROM pit_observations", "WHERE event_time <= $1 AND knowledge_time <= $2"))
    """
    assert scan(code) == (0, [])


def test_python_pragma_exempts_the_string_on_its_line(scan: Scan) -> None:
    code = """
    AUDIT = "SELECT count(*) FROM pit_observations"  # pit: exempt audit counts every version
    LEAK = "SELECT * FROM pit_observations"
    """
    assert scan(code) == (1, [f"src/reader.py:3: {NO_BOUNDS}"])


def test_python_pragma_needs_a_reason(scan: Scan) -> None:
    code = 'AUDIT = "SELECT count(*) FROM pit_observations"  # pit: exempt\n'
    assert scan(code) == (1, ["src/reader.py:1: pit: exempt needs a reason", f"src/reader.py:1: {NO_BOUNDS}"])


def test_excluded_and_environment_directories_are_skipped(scan: Scan) -> None:
    leak = 'Q = "SELECT * FROM pit_observations"\n'
    config = (
        '[tool.failclosed.pit]\ntables = ["pit_observations"]\n'
        'paths = [".", "build/checked"]\nexclude = ["src/legacy/*"]\n'
    )
    files = {
        "src/reader.py": f'Q = "SELECT * FROM pit_observations WHERE {BOTH}"\n',
        "src/legacy/stub.py": leak,
        ".venv/lib/python3.12/site-packages/vendor/q.py": leak,
        "venv/q.py": leak,
        "env/pyvenv.cfg": "home = /usr/bin\n",
        "env/q.py": leak,
        "node_modules/q.py": leak,
        "dist/q.py": leak,
        "build/lib/q.py": leak,
        "build/checked/q.py": leak,
        # Packages that happen to be called build or dist are source code.
        "src/pkg/__init__.py": "",
        "src/pkg/build/__init__.py": "",
        "src/pkg/build/portfolio.py": leak,
        "src/pkg/dist/__init__.py": "",
        "src/pkg/dist/fit.py": leak,
    }
    assert scan(files, config) == (
        1,
        [
            f"build/checked/q.py:1: {NO_BOUNDS}",
            f"src/pkg/build/portfolio.py:1: {NO_BOUNDS}",
            f"src/pkg/dist/fit.py:1: {NO_BOUNDS}",
        ],
    )


# --------------------------------------------------------------------------- column names


def test_default_column_names_are_configurable(scan: Scan) -> None:
    config = CONFIG + 'event_column = "valid_from"\nknowledge_column = "recorded_at"\n'
    code = """
    GOOD = "SELECT * FROM pit_observations WHERE valid_from <= $1 AND recorded_at <= $1"
    BAD = "SELECT * FROM pit_observations WHERE event_time <= $1 AND knowledge_time <= $1"
    """
    assert scan(code, config) == (
        1,
        ["src/reader.py:3: reads pit_observations without valid_from <= asof and recorded_at <= asof"],
    )


def test_columns_can_be_set_per_table(scan: Scan) -> None:
    config = (
        '[tool.failclosed.pit]\ntables = ["pit_observations", "prices_bt"]\npaths = ["src"]\n'
        '[tool.failclosed.pit.columns]\nprices_bt = ["valid_from", "recorded_at"]\n'
    )
    code = f"""
    PRICES = "SELECT * FROM prices_bt WHERE valid_from <= $1 AND recorded_at <= $1"
    OBSERVED = "SELECT * FROM pit_observations WHERE {BOTH}"
    WRONG = "SELECT * FROM prices_bt WHERE {BOTH}"


    def any_table(table):
        good = f"SELECT * FROM {{table}} WHERE valid_from <= $1 AND recorded_at <= $1"
        bad = f"SELECT * FROM {{table}} WHERE valid_from <= $1"
        return good, bad
    """
    assert scan(code, config) == (
        1,
        [
            "src/reader.py:4: reads prices_bt without valid_from <= asof and recorded_at <= asof",
            "src/reader.py:9: reads an interpolated table without recorded_at <= asof",
        ],
    )


@pytest.mark.parametrize(
    "extra",
    [
        'event_colum = "valid_from"\n',
        'event_column = "valid from"\n',
        'event_column = "knowledge_time"\n',
        "exclude = [1]\n",
        '[tool.failclosed.pit.columns]\nprices_bt = ["valid_from", "recorded_at"]\n',
        '[tool.failclosed.pit.columns]\npit_observations = ["valid_from"]\n',
        '[tool.failclosed.pit.columns]\npit_observations = ["valid_from", "VALID_FROM"]\n',
    ],
    ids=[
        "unknown key",
        "column is not an identifier",
        "same column twice",
        "exclude is not strings",
        "override for an unknown table",
        "override is not a pair",
        "override names one column twice",
    ],
)
def test_malformed_settings_exit_2(scan: Scan, extra: str) -> None:
    assert scan(f'Q = "SELECT * FROM pit_observations WHERE {BOTH}"\n', CONFIG + extra) == (2, [])


@pytest.mark.parametrize(
    "config",
    [
        '[tool.failclosed.pit]\ntables = []\npaths = ["src"]\n',
        '[tool.failclosed.pit]\ntables = ["pit_observations"]\npaths = []\n',
        CONFIG + 'columns = ["pit_observations"]\n',
    ],
    ids=["no tables", "no paths", "columns is not a table"],
)
def test_empty_or_misshapen_settings_exit_2(scan: Scan, config: str) -> None:
    assert scan(f'Q = "SELECT * FROM pit_observations WHERE {BOTH}"\n', config) == (2, [])


def test_a_pyproject_without_the_section_exits_2(scan: Scan) -> None:
    assert scan("X = 1\n", 'tool = "not a table"\n') == (2, [])
    assert scan("X = 1\n", "[tool.other]\nkey = 1\n") == (2, [])


# --------------------------------------------------------------------------- .sql files


def test_sql_files_are_scanned_with_the_same_rules(scan: Scan) -> None:
    sql = f"""\
    -- Views over the point-in-time table.
    CREATE VIEW known AS
      SELECT * FROM pit_observations WHERE {BOTH};
    CREATE VIEW leaky AS
      SELECT * FROM pit_observations WHERE event_time <= now();
    -- pit: exempt maintenance view: counts every stored version
    CREATE VIEW version_count AS SELECT count(*) FROM pit_observations;
    CREATE FUNCTION latest_value(text) RETURNS numeric LANGUAGE sql AS $$
      SELECT value FROM pit_observations WHERE series_id = $1 ORDER BY knowledge_time DESC LIMIT 1
    $$;
    TABLE pit_observations;
    """
    assert scan({"src/views.sql": sql, "src/reader.py": "X = 1\n"}) == (
        1,
        [
            f"src/views.sql:5: {NO_KNOWLEDGE}",
            f"src/views.sql:9: {NO_BOUNDS}",
            f"src/views.sql:11: {NO_BOUNDS}",
        ],
    )


def test_configured_files_must_be_python_or_sql(scan: Scan) -> None:
    config = '[tool.failclosed.pit]\ntables = ["pit_observations"]\npaths = ["notes.txt"]\n'
    assert scan({"notes.txt": "x = 1\n"}, config) == (2, [])


def test_nothing_to_scan_exits_2(scan: Scan) -> None:
    assert scan({"src/README": "nothing here\n"}) == (2, [])


def test_too_deeply_nested_input_exits_2(scan: Scan) -> None:
    deep_sql = "SELECT " + "(" * 2000 + "1" + ")" * 2000 + " FROM pit_observations;\n"
    assert scan({"src/deep.sql": deep_sql, "src/reader.py": "X = 1\n"}) == (2, [])
    long_sum = "Q = " + " + ".join(['"SELECT 1"'] * 5000) + "\n"
    assert scan({"src/reader.py": long_sum}) == (2, [])
