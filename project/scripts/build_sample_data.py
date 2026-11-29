"""Build a tiny TRACE-X sample for organizer smoke tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
CLEANED = ROOT / "pharma-fraud-detection" / "processed" / "cleaned"
OUT_DIR = ROOT / "project" / "sample_data" / "cleaned"
OUT_DB = ROOT / "project" / "sample_data" / "phantom_sample.sqlite3"
SAMPLE_BATCHES = 8


def _table(name: str) -> pa.Table:
    return pq.read_table(CLEANED / f"{name}.parquet")


def main() -> None:
    if not CLEANED.is_dir():
        raise SystemExit(f"Missing cleaned data at {CLEANED}")

    fraud = _table("fraud_events")
    label_col = "is_fraud" if "is_fraud" in fraud.column_names else fraud.column_names[-1]
    fraud_ids = fraud.filter(pc.field(label_col) == True).column("batch_id").to_pylist()[: SAMPLE_BATCHES // 2]
    clean_ids = fraud.filter(pc.field(label_col) == False).column("batch_id").to_pylist()[: SAMPLE_BATCHES // 2]
    batch_ids = list(dict.fromkeys([*fraud_ids, *clean_ids]))
    if len(batch_ids) < 2:
        raise SystemExit("Could not select sample batches from fraud_events.")

    id_set = pa.array(batch_ids)
    batches = _table("batches").filter(pc.is_in(pc.field("batch_id"), value_set=id_set))
    fraud_events = fraud.filter(pc.is_in(pc.field("batch_id"), value_set=id_set))
    transactions = _table("transactions").filter(pc.is_in(pc.field("batch_id"), value_set=id_set))

    medicine_ids = batches.column("medicine_id").unique()
    manufacturer_ids = batches.column("manufacturer_id").unique()
    medicines = _table("medicines").filter(pc.is_in(pc.field("medicine_id"), value_set=medicine_ids))
    entities = _table("entities").filter(pc.is_in(pc.field("entity_id"), value_set=manufacturer_ids))

    # Keep transaction counterparties if present.
    for col in ("from_entity_id", "to_entity_id", "entity_id"):
        if col in transactions.column_names:
            extra = transactions.column(col).drop_null().unique()
            more = _table("entities").filter(pc.is_in(pc.field("entity_id"), value_set=extra))
            entities = pa.concat_tables([entities, more]).combine_chunks()
            # de-dupe by entity_id
            seen = set()
            keep = []
            for i, eid in enumerate(entities.column("entity_id").to_pylist()):
                if eid not in seen:
                    seen.add(eid)
                    keep.append(i)
            entities = entities.take(keep)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, table in {
        "entities": entities,
        "medicines": medicines,
        "batches": batches,
        "transactions": transactions,
        "fraud_events": fraud_events,
    }.items():
        pq.write_table(table, OUT_DIR / f"{name}.parquet")

    from project.infrastructure.import_data import import_cleaned_data

    counts = import_cleaned_data(OUT_DIR, OUT_DB, replace=True)
    manifest = OUT_DIR.parent / "README.md"
    manifest.write_text(
        "\n".join(
            [
                "# PHANTOM sample data",
                "",
                "Tiny TRACE-X subset for organizer smoke tests.",
                "",
                f"- Batches: {', '.join(batch_ids)}",
                f"- SQLite: `phantom_sample.sqlite3`",
                f"- Parquet tables: `cleaned/`",
                "",
                "Row counts after import:",
                *[f"- {table}: {count}" for table, count in counts.items()],
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(f"Wrote {OUT_DB} ({OUT_DB.stat().st_size} bytes)")
    print(f"Sample batches: {batch_ids}")
    for table, count in counts.items():
        print(f"{table}: {count}")


if __name__ == "__main__":
    main()
