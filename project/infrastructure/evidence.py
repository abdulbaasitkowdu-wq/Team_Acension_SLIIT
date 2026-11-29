"""Read allowlisted TRACE-X evidence from SQLite or final engineered events."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Protocol

from ..contracts import EvidenceRecord, Scope


BATCH_FIELDS = (
    "batch_id", "medicine_id", "manufacturer_id", "country_of_origin", "production_date",
    "expiry_date", "quantity", "serial_number", "lot_number",
)
MEDICINE_FIELDS = ("medicine_id", "drug_type", "storage_min", "storage_max", "is_cold_chain")
MANUFACTURER_FIELDS = ("entity_id", "entity_type", "country")
TRANSACTION_KEY = ("batch_id", "leg", "event_type")
TIMELINE_FIELDS = (*TRANSACTION_KEY, "timestamp", "country")
OBSERVATION_FIELDS = ("rfid_scanned",)
IDENTITY_FIELDS = ("duplicate_serial",)
INTEGRITY_FIELDS = ("seal_intact",)
VERIFICATION_FIELDS = ("qr_verified",)
SENSOR_FIELDS = ("sensor_id", "temperature", "humidity", "weight", "door_open", "battery_level")
SERIAL_FIELDS = ("batch_id", "medicine_id", "manufacturer_id", "production_date", "serial_number")
BOOLEAN_FIELDS = frozenset((
    *OBSERVATION_FIELDS, *IDENTITY_FIELDS, *INTEGRITY_FIELDS, *VERIFICATION_FIELDS,
    "door_open", "is_cold_chain",
))
TIMELINE_ORDER = "timestamp, leg, event_type"
PREPARED_SENSOR_FIELDS = (
    "humidity", "weight", "door_open", "battery_level", "is_cold_chain",
    "storage_range_width", "prior_event_count", "seconds_since_prior_event",
    "seconds_since_first_prior_event", "prior_mean_humidity", "prior_mean_weight",
    "prior_rfid_scan_rate", "prior_door_open_rate",
)
PREPARED_EVENT_FIELDS = (
    *TRANSACTION_KEY, "timestamp", *OBSERVATION_FIELDS, *PREPARED_SENSOR_FIELDS,
)


class CaseEvidence(Protocol):
    @property
    def transactions(self) -> list[dict]: ...

    @property
    def available_views(self) -> tuple[Scope, ...]: ...

    @property
    def observed_through(self) -> datetime: ...

    def overview(self) -> list[EvidenceRecord]: ...

    def retrieve(self, scope: Scope) -> list[EvidenceRecord]: ...


class EvidenceError(ValueError):
    """The cleaned data cannot provide an unambiguous batch investigation."""


class BatchNotFoundError(EvidenceError):
    """The requested batch does not exist in the cleaned data."""


def _read_rows(database, table, fields, where, params, *, order_by=None):
    # Query structure comes from the projections below. Lookup values are bound.
    query = f"SELECT {', '.join(fields)} FROM {table} WHERE {where}"
    if order_by is not None:
        query += f" ORDER BY {order_by}"
    return [dict(row) for row in database.execute(query, params)]


def _find_one(database, table, fields, key, value):
    rows = _read_rows(database, table, fields, f"{key} = ?", (value,))
    if not rows and table == "batches":
        raise BatchNotFoundError(f"Batch {value!r} was not found.")
    if len(rows) != 1:
        raise EvidenceError(f"Expected one {table} record for {key} {value!r}, found {len(rows)}.")
    return rows[0]


def _record(table, key, row, fields):
    values = {field: row[field] for field in fields}
    return EvidenceRecord(
        evidence_id=f"{table}:{key}",
        source=table,
        values={
            field: bool(value) if field in BOOLEAN_FIELDS and value is not None else value
            for field, value in values.items()
        },
    )


def _transaction(row, view, fields, *, source="transactions"):
    key = f"{row['batch_id']}:{row['leg']}:{row['event_type']}:{view}"
    return _record(source, key, row, (*TRANSACTION_KEY, *fields))


@dataclass(frozen=True)
class CleanedCase:
    batch: dict
    medicine: dict
    manufacturer: dict
    transactions: list[dict]
    database: sqlite3.Connection
    available_views: ClassVar[tuple[Scope, ...]] = (
        "sensor_readings", "serial_registry", "identity_flags", "integrity_flags", "verification_flags",
    )

    @classmethod
    def load(cls, database: sqlite3.Connection, batch_id: str) -> "CleanedCase":
        batch = _find_one(database, "batches", BATCH_FIELDS, "batch_id", batch_id)
        medicine = _find_one(database, "medicines", MEDICINE_FIELDS, "medicine_id", batch["medicine_id"])
        manufacturer = _find_one(
            database, "entities", MANUFACTURER_FIELDS, "entity_id", batch["manufacturer_id"]
        )
        if manufacturer["entity_type"] != "manufacturer":
            raise EvidenceError(f"Entity {manufacturer['entity_id']!r} has an unexpected role.")
        transactions = _read_rows(
            database,
            "transactions",
            (*TIMELINE_FIELDS, *OBSERVATION_FIELDS),
            "batch_id = ?",
            (batch_id,),
            order_by=TIMELINE_ORDER,
        )
        if not transactions:
            raise EvidenceError(f"Batch {batch_id!r} has no transaction history.")
        keys = {(row["leg"], row["event_type"]) for row in transactions}
        if len(keys) != len(transactions):
            raise EvidenceError(f"Batch {batch_id!r} has duplicate transaction keys.")
        return cls(batch, medicine, manufacturer, transactions, database)

    @property
    def observed_through(self) -> datetime:
        return datetime.fromisoformat(self.transactions[-1]["timestamp"])

    def overview(self) -> list[EvidenceRecord]:
        return [
            _record("batches", self.batch["batch_id"], self.batch, BATCH_FIELDS),
            _record("medicines", self.medicine["medicine_id"], self.medicine, MEDICINE_FIELDS),
            _record("entities", self.manufacturer["entity_id"], self.manufacturer, MANUFACTURER_FIELDS),
            *[
                _transaction(row, "overview", ("timestamp", "country", *OBSERVATION_FIELDS))
                for row in self.transactions
            ],
        ]

    def retrieve(self, scope: Scope) -> list[EvidenceRecord]:
        if scope == "sensor_readings":
            rows = _read_rows(
                self.database,
                "transactions",
                (*TIMELINE_FIELDS, *SENSOR_FIELDS),
                "batch_id = ?",
                (self.batch["batch_id"],),
                order_by=TIMELINE_ORDER,
            )
            return [_transaction(row, scope, ("timestamp", *SENSOR_FIELDS)) for row in rows]

        if scope == "serial_registry":
            rows = _read_rows(
                self.database,
                "batches",
                SERIAL_FIELDS,
                "serial_number = ? AND production_date <= ?",
                (self.batch["serial_number"], self.observed_through.date().isoformat()),
                order_by="batch_id",
            )
            return [_record("batches", f"{row['batch_id']}:{scope}", row, SERIAL_FIELDS) for row in rows]

        if scope == "identity_flags":
            # Release identity flag; provenance is unresolved and may include look-ahead.
            rows = _read_rows(
                self.database,
                "transactions",
                (*TIMELINE_FIELDS, *IDENTITY_FIELDS),
                "batch_id = ?",
                (self.batch["batch_id"],),
                order_by=TIMELINE_ORDER,
            )
            return [_transaction(row, scope, ("timestamp", *IDENTITY_FIELDS)) for row in rows]

        if scope == "integrity_flags":
            # Generator-written seal observation; TRACE-X only breaks seals on some fraud rows.
            rows = _read_rows(
                self.database,
                "transactions",
                (*TIMELINE_FIELDS, *INTEGRITY_FIELDS),
                "batch_id = ?",
                (self.batch["batch_id"],),
                order_by=TIMELINE_ORDER,
            )
            return [_transaction(row, scope, ("timestamp", *INTEGRITY_FIELDS)) for row in rows]

        if scope == "verification_flags":
            # TRACE-X QR outcomes are simulator-linked; treated as an explicit high-fail-rate basis.
            rows = _read_rows(
                self.database,
                "transactions",
                (*TIMELINE_FIELDS, *VERIFICATION_FIELDS),
                "batch_id = ?",
                (self.batch["batch_id"],),
                order_by=TIMELINE_ORDER,
            )
            return [_transaction(row, scope, ("timestamp", *VERIFICATION_FIELDS)) for row in rows]

        raise EvidenceError(f"Unknown evidence view {scope!r}.")


@dataclass(frozen=True)
class ViewLimitedCase:
    """Restrict which optional evidence views a case may advertise or retrieve."""

    case: CleanedCase
    available_views: tuple[Scope, ...]

    @property
    def transactions(self) -> list[dict]:
        return self.case.transactions

    @property
    def observed_through(self) -> datetime:
        return self.case.observed_through

    def overview(self) -> list[EvidenceRecord]:
        return self.case.overview()

    def retrieve(self, scope: Scope) -> list[EvidenceRecord]:
        if scope not in self.available_views:
            raise EvidenceError(f"Evidence view {scope!r} is disabled for this evaluation.")
        return self.case.retrieve(scope)


@dataclass(frozen=True)
class PreparedCase:
    transactions: list[dict]
    available_views: ClassVar[tuple[Scope, ...]] = ("sensor_readings",)

    @property
    def observed_through(self) -> datetime:
        return max(datetime.fromisoformat(row["timestamp"]) for row in self.transactions)

    def overview(self) -> list[EvidenceRecord]:
        return [
            _transaction(row, "overview", ("timestamp", *OBSERVATION_FIELDS), source="test_engineered")
            for row in self.transactions
        ]

    def retrieve(self, scope: Scope) -> list[EvidenceRecord]:
        if scope == "sensor_readings":
            return [
                _transaction(row, scope, ("timestamp", *PREPARED_SENSOR_FIELDS), source="test_engineered")
                for row in self.transactions
            ]
        raise EvidenceError(f"The final engineered file does not provide {scope!r}.")
