"""
Compare Superset with ARROW_NATIVE_RESULT_SET off (master's code path) and on.

Runs inside a Superset process from the PR branch, against an existing
DuckDB database. For each size it checks that both paths return the same
result, then times them.

    docker cp scripts/superset_flag_demo.py <container>:/tmp/demo.py
    docker exec -w /app <container> /app/.venv/bin/python /tmp/demo.py

Or, with SUPERSET_CONFIG_PATH and a local checkout of the PR:

    python scripts/superset_flag_demo.py

If adbc-driver-postgresql is installed, it also compares Postgres ingest:
psycopg2 with the row path against ADBC with from_arrow, on the same query.
That path is a preview of a follow-up phase; #46353 does not toggle a flag
for Postgres.

Environment: DEMO_DATABASE (default "DuckDB (Arrow test)"), DEMO_ROUNDS
(default 3), DEMO_USER / DEMO_PASSWORD (default admin / admin), DEMO_PG_URI
(default: the container's metadata Postgres from DATABASE_* variables, or
SUPERSET_SQLALCHEMY_DATABASE_URI translated to a libpq URI).
"""

import logging
import os
import statistics
import time
from typing import Any, Callable
from unittest import mock

logging.disable(logging.WARNING)

from superset.app import create_app  # noqa: E402

DATABASE = os.environ.get("DEMO_DATABASE", "DuckDB (Arrow test)")
ROUNDS = int(os.environ.get("DEMO_ROUNDS", "3"))

QUERY = """
SELECT range AS id,
       'customer_' || (range % 5000) AS customer,
       range * 1.5 AS amount,
       (range % 97)::DECIMAL(10, 2) AS price,
       DATE '2024-01-01' + (range % 365)::INTEGER AS day,
       TIMESTAMP '2024-01-01 00:00:00' + INTERVAL (range % 86400) SECOND AS ts,
       CASE WHEN range % 10 = 0 THEN NULL ELSE range % 7 END AS bucket
FROM range({rows})
"""

app = create_app()
app.config["WTF_CSRF_ENABLED"] = False

with app.app_context():
    import pyarrow as pa

    import superset
    from superset.extensions import db
    from superset.models.core import Database
    from superset.utils import json

    database = db.session.query(Database).filter_by(database_name=DATABASE).one()
    real_flag = superset.is_feature_enabled
    client = app.test_client()
    client.post(
        "/login/",
        data={
            "username": os.environ.get("DEMO_USER", "admin"),
            "password": os.environ.get("DEMO_PASSWORD", "admin"),
        },
    )

    def flag(on: bool) -> Any:
        return mock.patch(
            "superset.is_feature_enabled",
            lambda name: on if name == "ARROW_NATIVE_RESULT_SET" else real_flag(name),
        )

    def confirm_arrow_path(rows: int) -> bool:
        """True when the flag-on DuckDB path returns a pyarrow.Table."""
        with flag(True):
            cursor, rows_or_table, _ = database._execute_sql_with_mutation_and_logging(
                QUERY.format(rows=rows),
                catalog=None,
                schema=None,
                fetch_last_result=True,
            )
        used = isinstance(rows_or_table, pa.Table)
        if cursor is not None:
            cursor.close()
        return used

    def sqllab(rows: int) -> Any:
        response = client.post(
            "/api/v1/sqllab/execute/",
            json={
                "database_id": database.id,
                "sql": QUERY.format(rows=rows),
                "runAsync": False,
                "queryLimit": rows,
            },
        )
        assert response.status_code == 200, response.data[:300]
        body = response.json
        return body["columns"], body["data"]

    def get_df_only(rows: int) -> Any:
        """Chart path: Database.get_df only (no JSON serialization)."""
        return database.get_df(QUERY.format(rows=rows))

    def get_df_comparable(rows: int) -> Any:
        df = get_df_only(rows)
        return [str(t) for t in df.dtypes], df.to_json(orient="records")

    def run(
        path: Callable[[int], Any],
        rows: int,
        *,
        compare: Callable[[int], Any] | None = None,
    ) -> tuple[bool, float, float]:
        checker = compare or path
        with flag(False):
            off_result = checker(rows)
        with flag(True):
            on_result = checker(rows)
        same = json.dumps(off_result, default=str) == json.dumps(on_result, default=str)
        timings: dict[bool, list[float]] = {False: [], True: []}
        for _ in range(ROUNDS):
            for on in (False, True):
                with flag(on):
                    start = time.perf_counter()
                    path(rows)
                    timings[on].append(time.perf_counter() - start)
        return same, statistics.median(timings[False]), statistics.median(timings[True])

    arrow_used = confirm_arrow_path(1_000)
    print(
        f"database: {DATABASE}, median of {ROUNDS} rounds, "
        f"Arrow path used with flag on: {'yes' if arrow_used else 'NO'}\n"
    )
    if not arrow_used:
        raise SystemExit("Arrow path was not used; refusing to publish timings")

    print(
        f"{'path':40} {'rows':>9} {'same':>5} {'flag off':>9} {'flag on':>9} {'speedup':>8}"
    )
    for label, path, sizes, compare in (
        ("SQL Lab (API, incl. JSON)", sqllab, (10_000, 100_000), None),
        (
            "Database.get_df (charts, no JSON)",
            get_df_only,
            (10_000, 100_000, 1_000_000),
            get_df_comparable,
        ),
    ):
        for rows in sizes:
            same, off, on = run(path, rows, compare=compare)
            print(
                f"{label:40} {rows:>9,} {'yes' if same else 'NO':>5} "
                f"{off:>8.2f}s {on:>8.2f}s {off / on:>7.1f}x"
            )

    # Optional: show JSON serialization cost separately for charts at 100k.
    json_timings: dict[bool, list[float]] = {False: [], True: []}
    for _ in range(ROUNDS):
        for on in (False, True):
            with flag(on):
                df = get_df_only(100_000)
                start = time.perf_counter()
                df.to_json(orient="records")
                json_timings[on].append(time.perf_counter() - start)
    print(
        "\nNote: chart timings above are Database.get_df only. "
        f"df.to_json at 100k rows was "
        f"{statistics.median(json_timings[False]):.2f}s (flag off) / "
        f"{statistics.median(json_timings[True]):.2f}s (flag on); "
        "not included in the chart path."
    )

    pg_uri = os.environ.get("DEMO_PG_URI")
    if not pg_uri and "DATABASE_HOST" in os.environ:
        pg_uri = (
            "postgresql://{DATABASE_USER}:{DATABASE_PASSWORD}@{DATABASE_HOST}:"
            "{DATABASE_PORT}/{DATABASE_DB}".format(**os.environ)
        )
    if not pg_uri:
        meta = os.environ.get("SUPERSET_SQLALCHEMY_DATABASE_URI", "")
        if meta.startswith("postgresql"):
            # postgresql+psycopg2://... -> postgresql://...
            pg_uri = meta.replace("postgresql+psycopg2://", "postgresql://", 1)
    try:
        import adbc_driver_postgresql.dbapi as adbc
        import psycopg2
    except ImportError:
        pg_uri = None
    if pg_uri is None:
        print("\nPostgres: skipped (needs adbc-driver-postgresql, psycopg2, DEMO_PG_URI)")
    else:
        from typing import Any as AnyType

        from superset.db_engine_specs.postgres import PostgresEngineSpec
        from superset.result_set import SupersetResultSet

        pg_query = """
        SELECT g AS id,
               'customer_' || (g % 5000) AS customer,
               g * 1.5 AS amount,
               (g % 97)::numeric(10, 2) AS price,
               DATE '2024-01-01' + (g % 365) AS day,
               TIMESTAMP '2024-01-01' + (g % 86400) * INTERVAL '1 second' AS ts,
               CASE WHEN g % 10 = 0 THEN NULL ELSE g % 7 END AS bucket
        FROM generate_series(1, {rows}) AS g
        """
        row_conn = psycopg2.connect(pg_uri)
        arrow_conn = adbc.connect(pg_uri)

        def pg_rows(rows: int) -> AnyType:
            with row_conn.cursor() as cursor:
                cursor.execute(pg_query.format(rows=rows))
                data = PostgresEngineSpec.fetch_data(cursor)
                result = SupersetResultSet(data, cursor.description, PostgresEngineSpec)
            return result.to_pandas_df()

        def pg_arrow(rows: int) -> AnyType:
            with arrow_conn.cursor() as cursor:
                cursor.execute(pg_query.format(rows=rows))
                table = cursor.fetch_arrow_table()
            return SupersetResultSet.from_arrow(table, PostgresEngineSpec).to_pandas_df()

        print(
            "\nPostgres ingest preview (follow-up phase; no Superset flag): "
            "psycopg2 + row path vs ADBC + from_arrow"
        )
        print(
            f"{'path':40} {'rows':>9} {'same':>5} {'psycopg2':>9} {'ADBC':>9} {'speedup':>8}"
        )
        for rows in (10_000, 100_000, 1_000_000):
            before, after = pg_rows(rows), pg_arrow(rows)
            same = before.to_json(orient="records") == after.to_json(orient="records")
            timings_pg: dict[str, list[float]] = {"rows": [], "arrow": []}
            for _ in range(ROUNDS):
                for name, fn in (("rows", pg_rows), ("arrow", pg_arrow)):
                    start = time.perf_counter()
                    fn(rows)
                    timings_pg[name].append(time.perf_counter() - start)
            off = statistics.median(timings_pg["rows"])
            on = statistics.median(timings_pg["arrow"])
            print(
                f"{'Result set -> DataFrame':40} {rows:>9,} {'yes' if same else 'NO':>5} "
                f"{off:>8.2f}s {on:>8.2f}s {off / on:>7.1f}x"
            )
