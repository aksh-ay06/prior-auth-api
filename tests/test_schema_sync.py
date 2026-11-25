"""The schema is written twice on purpose: as SQL in the migrations (where constraints and
triggers are easiest to read) and as ORM mappings. This test catches the two drifting apart."""

from sqlalchemy import inspect

from app.db import engine
from app.models import Base


def test_every_mapped_column_exists_in_the_migrated_database_with_the_same_nullability():
    inspector = inspect(engine)
    mismatches = []
    for table in Base.metadata.sorted_tables:
        actual = {column["name"]: column for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name not in actual:
                mismatches.append(f"{table.name}.{column.name} is mapped but not in the database")
            elif actual[column.name]["nullable"] != column.nullable:
                mismatches.append(f"{table.name}.{column.name} nullability differs")
        for name in actual.keys() - {column.name for column in table.columns}:
            mismatches.append(f"{table.name}.{name} is in the database but not mapped")
    assert mismatches == []
