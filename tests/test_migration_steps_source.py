"""recipes.steps_source 列迁移：老库补列，幂等可重跑。"""
from sqlalchemy import inspect, text


def _create_legacy_table(engine):
    """建一个没有 steps_source 列的老版 recipes 表。"""
    with engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE recipes ("
            "id INTEGER PRIMARY KEY, name VARCHAR(200), "
            "source_url VARCHAR(500), steps_json TEXT)"
        ))
        conn.commit()


def test_migration_adds_steps_source_column(migration_engine):
    from app.migrations.add_steps_source import migrate_steps_source

    _create_legacy_table(migration_engine)
    migrate_steps_source(migration_engine)
    columns = {c["name"] for c in inspect(migration_engine).get_columns("recipes")}
    assert "steps_source" in columns


def test_migration_is_idempotent(migration_engine):
    from app.migrations.add_steps_source import migrate_steps_source

    _create_legacy_table(migration_engine)
    migrate_steps_source(migration_engine)
    migrate_steps_source(migration_engine)  # 二次执行不得报错
    columns = {c["name"] for c in inspect(migration_engine).get_columns("recipes")}
    assert "steps_source" in columns


def test_migration_skips_when_table_missing(migration_engine):
    from app.migrations.add_steps_source import migrate_steps_source

    migrate_steps_source(migration_engine)  # 无 recipes 表时静默跳过，不抛异常
