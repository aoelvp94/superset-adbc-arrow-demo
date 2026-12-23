"""
Time each step of building a DataFrame, on the row path and the Arrow path.

Runs inside a Superset container from apache/superset#46353, like
superset_flag_demo.py, and prints one line per step:

- DuckDB, Database.get_df with ARROW_NATIVE_RESULT_SET off and on. Steps come
  from get_df's own timing metrics (database.execute, database.fetch,
  database.dataframe), with to_pandas_df() timed separately inside the last.
- Postgres, psycopg2 + fetch_data + SupersetResultSet against ADBC
  fetch_arrow_table + SupersetResultSet.from_arrow, timed by hand.

Query and fetch are reported together: psycopg2 transfers every row during
execute(), ADBC during the fetch, so splitting them would compare different
work. Each step is the median over DEMO_ROUNDS runs. Both paths' DataFrames
are compared before timing.

Environment: DEMO_DATABASE (default "DuckDB (Arrow test)"), DEMO_ROUNDS
(default 3), DEMO_PG_URI (default: the container's metadata Postgres).
"""

import contextlib
import logging
import os
import statistics
import time
from collections import defaultdict
from typing import Any, Callable, Iterator
from unittest import mock

logging.disable(logging.WARNING)

from superset.app import create_app  # noqa: E402

DATABASE = os.environ.get("DEMO_DATABASE", "DuckDB (Arrow test)")
ROUNDS = int(os.environ.get("DEMO_ROUNDS", "3"))
SIZES = (100_000, 1_000_000)
STEPS = ("query + fetch", "build result set", "to DataFrame", "other")

DUCKDB_QUERY = """
SELECT range AS id,
       'customer_' || (range % 5000) AS customer,
       range * 1.5 AS amount,
       (range % 97)::DECIMAL(10, 2) AS price,
       DATE '2024-01-01' + (range % 365)::INTEGER AS day,
       TIMESTAMP '2024-01-01 00:00:00' + INTERVAL (range % 86400) SECOND AS ts,
       CASE WHEN range % 10 = 0 THEN NULL ELSE range % 7 END AS bucket
FROM range({rows})
"""

PG_QUERY = """
SELECT g AS id,
       'customer_' || (g % 5000) AS customer,
       g * 1.5 AS amount,
       (g % 97)::numeric(10, 2) AS price,
       DATE '2024-01-01' + (g % 365) AS day,
       TIMESTAMP '2024-01-01' + (g % 86400) * INTERVAL '1 second' AS ts,
       CASE WHEN g % 10 = 0 THEN NULL ELSE g % 7 END AS bucket
FROM generate_series(1, {rows}) AS g
"""

app = create_app()

with app.app_context():
    import superset
    from superset.extensions import db
    from superset.models import core as core_module
    from superset.models.core import Database
    from superset.result_set import SupersetResultSet

    database = db.session.query(Database).filter_by(database_name=DATABASE).one()
    real_flag = superset.is_feature_enabled
    real_to_pandas = SupersetResultSet.to_pandas_df

    def run_get_df(rows: int, flag_on: bool) -> tuple[dict[str, float], Any]:
        """Run get_df once and split its time into steps."""
        spans: dict[str, float] = defaultdict(float)

        @contextlib.contextmanager
        def record(name: str, *args: Any, **kwargs: Any) -> Iterator[None]:
            start = time.perf_counter()
            try:
                yield
            finally:
                spans[name.split(".")[1]] += time.perf_counter() - start

        def to_pandas(self: SupersetResultSet) -> Any:
            start = time.perf_counter()
            try:
                return real_to_pandas(self)
            finally:
                spans["to_pandas"] += time.perf_counter() - start

        flag = mock.patch(
            "superset.is_feature_enabled",
            lambda name: flag_on
            if name == "ARROW_NATIVE_RESULT_SET"
            else real_flag(name),
        )
        with (
            flag,
            mock.patch.object(core_module, "timed", record),
            mock.patch.object(SupersetResultSet, "to_pandas_df", to_pandas),
        ):
            start = time.perf_counter()
            df = database.get_df(DUCKDB_QUERY.format(rows=rows))
            total = time.perf_counter() - start
        steps = {
            "query + fetch": spans["execute"] + spans["fetch"],
            "build result set": spans["dataframe"] - spans["to_pandas"],
            "to DataFrame": spans["to_pandas"],
        }
        steps["other"] = total - sum(steps.values())
        return steps, df

    def median_steps(fn: Callable[[], tuple[dict[str, float], Any]]) -> dict[str, float]:
        runs = [fn()[0] for _ in range(ROUNDS)]
        return {step: statistics.median(r[step] for r in runs) for step in runs[0]}

    def report(label: str, rows: int, path: str, steps: dict[str, float]) -> None:
        cells = "".join(f"{steps.get(step, 0.0):>18.3f}" for step in STEPS)
        print(f"{label:9} {rows:>10,} {path:10}{cells}{sum(steps.values()):>10.3f}")

    header = "".join(f"{step:>18}" for step in STEPS)
    print(f"median of {ROUNDS} rounds per step, seconds\n")
    print(f"{'engine':9} {'rows':>10} {'path':10}{header}{'total':>10}")

    for rows in SIZES:
        off_df = run_get_df(rows, False)[1]
        on_df = run_get_df(rows, True)[1]
        assert [str(t) for t in off_df.dtypes] == [str(t) for t in on_df.dtypes]
        assert off_df.to_json(orient="records") == on_df.to_json(orient="records")
        report("DuckDB", rows, "rows", median_steps(lambda: run_get_df(rows, False)))
        report("DuckDB", rows, "Arrow", median_steps(lambda: run_get_df(rows, True)))

    import adbc_driver_postgresql.dbapi as adbc
    import psycopg2

    from superset.db_engine_specs.postgres import PostgresEngineSpec

    pg_uri = os.environ.get("DEMO_PG_URI") or (
        "postgresql://{DATABASE_USER}:{DATABASE_PASSWORD}@{DATABASE_HOST}:"
        "{DATABASE_PORT}/{DATABASE_DB}".format(**os.environ)
    )
    row_conn = psycopg2.connect(pg_uri)
    arrow_conn = adbc.connect(pg_uri)

    def pg_rows(rows: int) -> tuple[dict[str, float], Any]:
        with row_conn.cursor() as cursor:
            start = time.perf_counter()
            cursor.execute(PG_QUERY.format(rows=rows))
            data = PostgresEngineSpec.fetch_data(cursor)
            fetched = time.perf_counter()
            result = SupersetResultSet(data, cursor.description, PostgresEngineSpec)
        built = time.perf_counter()
        df = result.to_pandas_df()
        done = time.perf_counter()
        return {
            "query + fetch": fetched - start,
            "build result set": built - fetched,
            "to DataFrame": done - built,
        }, df

    def pg_arrow(rows: int) -> tuple[dict[str, float], Any]:
        with arrow_conn.cursor() as cursor:
            start = time.perf_counter()
            cursor.execute(PG_QUERY.format(rows=rows))
            table = cursor.fetch_arrow_table()
            fetched = time.perf_counter()
        result = SupersetResultSet.from_arrow(table, PostgresEngineSpec)
        built = time.perf_counter()
        df = result.to_pandas_df()
        done = time.perf_counter()
        return {
            "query + fetch": fetched - start,
            "build result set": built - fetched,
            "to DataFrame": done - built,
        }, df

    for rows in SIZES:
        before, after = pg_rows(rows)[1], pg_arrow(rows)[1]
        assert before.to_json(orient="records") == after.to_json(
            orient="records"
        ), "Postgres paths differ"
        report("Postgres", rows, "psycopg2", median_steps(lambda: pg_rows(rows)))
        report("Postgres", rows, "ADBC", median_steps(lambda: pg_arrow(rows)))
