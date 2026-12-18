"""Add observation/expiry columns without presenting legacy data as fresh.

Existing rows deliberately keep NULL; their old updated_at may reflect an alias
edit instead of a real observation. Normal crawling fills observed_at again.
"""

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from app.migrations.backfill_v1_9_0 import _add_column_if_missing


def migrate_trend_freshness(engine: Engine) -> None:
    tables = set(inspect(engine).get_table_names())
    with engine.begin() as conn:
        for table, column in (
            ("ai_discovered_foods", "baidu_observed_at"),
            ("food_trends", "observed_at"),
            ("food_trend_snapshots", "observed_at"),
            ("food_digests", "valid_until"),
        ):
            if table in tables:
                _add_column_if_missing(conn, table, column, "DATETIME")
