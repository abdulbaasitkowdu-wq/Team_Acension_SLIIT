"""Location and read-only access for the generated TRACE-X database."""

import logging
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator


PROCESSED_DIR = Path(__file__).resolve().parents[2] / "pharma-fraud-detection" / "processed"
CLEANED_DATA_DIR = PROCESSED_DIR / "cleaned"
DEFAULT_DB_PATH = PROCESSED_DIR / "phantom.sqlite3"
logger = logging.getLogger(__name__)


def open_database(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path = db_path.resolve()
    if not db_path.is_file():
        raise FileNotFoundError(
            f"SQLite database not found at {db_path}. Run python -m project.infrastructure.import_data first."
        )
    # The workflow can run nodes on worker threads. Each run owns its connection.
    try:
        database = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorname", None)
        detail = f"{code}: {error}" if code else str(error)
        raise sqlite3.OperationalError(f"Could not open the TRACE-X database at {db_path} ({detail}).") from error
    database.row_factory = sqlite3.Row
    return database


def _has_journal_files(path: Path) -> bool:
    return any(path.with_name(path.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm"))


def _copy_generated_database(source: Path, destination: Path) -> None:
    # The importer publishes a complete database atomically. Only copy a database
    # that has no active journal files and does not change during the copy.
    if _has_journal_files(source):
        raise OSError("The source database has SQLite journal files. Close its writer before retrying.")
    with source.open("rb") as original, destination.open("wb") as copy:
        before = os.fstat(original.fileno())
        shutil.copyfileobj(original, copy, length=1024 * 1024)
        after = os.fstat(original.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or _has_journal_files(source):
        raise OSError("The source database changed during the local copy.")


def _prepare_local_database(source: Path, destination: Path) -> None:
    try:
        _copy_generated_database(source, destination)
    except PermissionError as error:
        if error.filename is not None and Path(error.filename) != source:
            raise
        from .import_data import import_cleaned_data

        logger.warning("Read access to the SQLite file was denied. Rebuilding locally from %s.", CLEANED_DATA_DIR)
        import_cleaned_data(CLEANED_DATA_DIR, destination, replace=True)


@contextmanager
def read_database(db_path: Path = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Open the evidence database, staging the generated file locally if SQLite cannot open it."""
    db_path = db_path.resolve()
    with ExitStack() as stack:
        try:
            connection = open_database(db_path)
        except sqlite3.OperationalError as error:
            code = getattr(error.__cause__, "sqlite_errorcode", 0)
            if db_path != DEFAULT_DB_PATH.resolve() or (code & 0xFF) != sqlite3.SQLITE_CANTOPEN:
                raise
            logger.warning("SQLite could not open %s. Trying a temporary local copy.", db_path)
            try:
                folder = Path(stack.enter_context(TemporaryDirectory(prefix="phantom-trace-x-")))
                local_path = folder / db_path.name
                _prepare_local_database(db_path, local_path)
            except (OSError, ValueError, sqlite3.Error) as recovery_error:
                raise sqlite3.OperationalError(
                    f"{error} Could not prepare the local database: {recovery_error}"
                ) from recovery_error
            connection = open_database(local_path)
        yield stack.enter_context(closing(connection))
