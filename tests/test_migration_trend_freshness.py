from sqlalchemy import inspect, text

from app.migrations.add_trend_freshness import migrate_trend_freshness


def test_migration_preserves_legacy_rows_without_renewing_them(migration_engine):
    columns = {
        "food_trends": "observed_at",
        "food_trend_snapshots": "observed_at",
        "food_digests": "valid_until",
    }
    with migration_engine.begin() as conn:
        for table in columns:
            conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, updated_at DATETIME)"))
            conn.execute(text(f"INSERT INTO {table} VALUES (1, '2026-08-31 12:00:00')"))
    migrate_trend_freshness(migration_engine)
    migrate_trend_freshness(migration_engine)
    with migration_engine.connect() as conn:
        for table, column in columns.items():
            row = conn.execute(text(f"SELECT id, updated_at, {column} FROM {table}")).one()
            assert row == (1, "2026-08-31 12:00:00", None)


def test_freshness_migration_handles_empty_database(migration_engine):
    migrate_trend_freshness(migration_engine)
    assert inspect(migration_engine).get_table_names() == []
