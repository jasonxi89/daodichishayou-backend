"""Extend existing recipe rows in place. New tables are created by Base.create_all."""

from sqlalchemy import Engine, inspect
from app.migrations.backfill_v1_9_0 import _add_column_if_missing


def migrate_recipe_library(engine: Engine) -> None:
    if "recipes" not in inspect(engine).get_table_names():
        return
    with engine.begin() as conn:
        for name, sql_type in (
            ("catalog_state", "VARCHAR(16) NOT NULL DEFAULT 'standard'"),
            ("revision", "INTEGER NOT NULL DEFAULT 0"),
            ("draft_revision", "INTEGER"),
            ("details_json", "TEXT"),
        ):
            _add_column_if_missing(conn, "recipes", name, sql_type)
