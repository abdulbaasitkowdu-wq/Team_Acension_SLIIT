"""Build the shared SQLite database from the cleaned TRACE-X Parquet tables."""

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import mkstemp

import pyarrow as pa
import pyarrow.parquet as pq

from .database import CLEANED_DATA_DIR, DEFAULT_DB_PATH


PRIMARY_KEYS = {
    "entities": ("entity_id",),
    "medicines": ("medicine_id",),
    "batches": ("batch_id",),
    "transactions": ("batch_id", "leg", "event_type"),
    "fraud_events": ("batch_id",),
}
REFERENCES = {
    "batches": {"medicine_id": "medicines", "manufacturer_id": "entities"},
    "transactions": {"batch_id": "batches"},
    "fraud_events": {"batch_id": "batches"},
}


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_type(arrow_type: pa.DataType) -> str:
    if pa.types.is_boolean(arrow_type) or pa.types.is_integer(arrow_type):
        return "INTEGER"
    if pa.types.is_floating(arrow_type):
        return "REAL"
    if (
        pa.types.is_string(arrow_type)
        or pa.types.is_large_string(arrow_type)
        or pa.types.is_date(arrow_type)
        or pa.types.is_timestamp(arrow_type)
    ):
        return "TEXT"
    raise ValueError(f"Unsupported Parquet field type {arrow_type}.")


def _sql_row(row: dict) -> tuple:
    return tuple(value.isoformat() if isinstance(value, date) else value for value in row.values())


def _import_table(database: sqlite3.Connection, directory: Path, table: str) -> int:
    key = PRIMARY_KEYS[table]
    references = REFERENCES.get(table, {})
    with pq.ParquetFile(directory / f"{table}.parquet") as parquet:
        schema = parquet.schema_arrow
        required = set(key) | set(references)
        missing = required - set(schema.names)
        if missing:
            raise ValueError(f"{table}.parquet is missing key columns {sorted(missing)}.")

        definitions = [
            f"{_identifier(field.name)} {_sqlite_type(field.type)}"
            + (" NOT NULL" if field.name in required or not field.nullable else "")
            for field in schema
        ]
        definitions.append(f"PRIMARY KEY ({', '.join(map(_identifier, key))})")
        for column, parent in references.items():
            parent_key, = PRIMARY_KEYS[parent]
            definitions.append(
                f"FOREIGN KEY ({_identifier(column)}) REFERENCES {_identifier(parent)} ({_identifier(parent_key)})"
            )
        database.execute(f"CREATE TABLE {_identifier(table)} ({', '.join(definitions)}) STRICT")

        columns = ", ".join(map(_identifier, schema.names))
        placeholders = ", ".join("?" for _ in schema)
        insert = f"INSERT INTO {_identifier(table)} ({columns}) VALUES ({placeholders})"
        for batch in parquet.iter_batches(batch_size=20_000):
            database.executemany(insert, map(_sql_row, batch.to_pylist()))

        count = database.execute(f"SELECT COUNT(*) FROM {_identifier(table)}").fetchone()[0]
        if count != parquet.metadata.num_rows:
            raise ValueError(f"{table} row count mismatch: {count} SQLite, {parquet.metadata.num_rows} Parquet.")
        return count


def import_cleaned_data(data_dir: Path, db_path: Path, *, replace: bool = False) -> dict[str, int]:
    """Build and validate the database before publishing it at the requested path."""
    db_path = db_path.absolute()
    if db_path.exists() and not replace:
        raise FileExistsError(f"{db_path} already exists. Use --replace to rebuild it.")
    for table in PRIMARY_KEYS:
        source = data_dir / f"{table}.parquet"
        if not source.is_file():
            raise FileNotFoundError(f"Cleaned Parquet file not found: {source}.")
        if db_path.exists() and db_path.samefile(source):
            raise ValueError("The SQLite destination must differ from the cleaned Parquet inputs.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Stage beside the destination so the file inherits the folder's permissions on Windows.
    descriptor, staging_name = mkstemp(dir=db_path.parent, prefix=".phantom-import-", suffix=".sqlite3")
    staged = Path(staging_name)
    try:
        os.close(descriptor)
        with closing(sqlite3.connect(staged)) as database:
            database.execute("PRAGMA foreign_keys = ON")
            with database:
                database.execute("BEGIN")
                counts = {table: _import_table(database, data_dir, table) for table in PRIMARY_KEYS}
                database.execute(
                    "CREATE INDEX transactions_batch_timeline ON transactions (batch_id, timestamp, leg, event_type)"
                )
                database.execute("CREATE INDEX batches_serial_lookup ON batches (serial_number, production_date)")
        if replace:
            staged.replace(db_path)
        else:
            # Publish only if the destination is still free, including during a concurrent import.
            os.link(staged, db_path)
    finally:
        staged.unlink(missing_ok=True)
        staged.with_name(staged.name + "-journal").unlink(missing_ok=True)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=CLEANED_DATA_DIR)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--replace", action="store_true", help="Rebuild an existing SQLite database.")
    args = parser.parse_args()

    try:
        counts = import_cleaned_data(args.data_dir, args.db_path, replace=args.replace)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")

    print(f"Built {args.db_path}")
    for table, count in counts.items():
        print(f"{table}: {count:,} rows")


if __name__ == "__main__":
    main()
