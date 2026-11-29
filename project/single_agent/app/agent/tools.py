"""
PHANTOM — Evidence Retrieval Tools
Deterministic tools used by the single investigation agent.
All tools retrieve actual dataset records — no fabricated data.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Dict, List

import pandas as pd

from app.data_processing.dataset_loader import DatasetStore, serial_registry_records

if TYPE_CHECKING:
    from app.models.case import InvestigationCase


# Agent-facing projections are explicit. Source tables can also contain evaluation labels.
BATCH_FIELDS = ("batch_id", "medicine_id", "manufacturer_id", "production_date", "quantity", "serial_number")
MEDICINE_FIELDS = ("medicine_id", "drug_type", "storage_min", "storage_max", "is_cold_chain")
ENTITY_FIELDS = ("entity_id", "entity_type")
TRANSACTION_FIELDS = (
    "transaction_id", "batch_id", "leg", "event_type", "timestamp",
    "rfid_scanned", "humidity", "weight", "door_open", "battery_level",
)


class EvidenceTools:
    """
    Deterministic evidence retrieval tools for the investigation agent.
    Returns structured dicts suitable for LLM context (not full DataFrames).
    Max records per call is capped to avoid flooding LLM context.
    """

    MAX_RECORDS = 20  # Maximum records to return per tool call

    def __init__(self, store: DatasetStore) -> None:
        self.store = store

    def _safe_val(self, v: Any) -> Any:
        """Convert pandas NA/NaT/NaN to None for JSON safety."""
        if pd.isna(v) if not isinstance(v, (list, dict)) else False:
            return None
        if hasattr(v, "isoformat"):
            return v.isoformat()
        if hasattr(v, "item"):
            return v.item()
        return v

    def _project(self, row: pd.Series, fields: tuple[str, ...]) -> Dict[str, Any]:
        return {field: self._safe_val(row[field]) for field in fields if field in row}

    # ------------------------------------------------------------------
    # Core retrieval tools
    # ------------------------------------------------------------------

    def get_batch_records(self, batch_id: str) -> Dict[str, Any]:
        """Retrieve batch record for a given batch_id."""
        row = self.store.get_batch(batch_id)
        if row is None:
            return {"found": False, "batch_id": batch_id, "error": "Batch not found"}
        return {
            "found": True,
            "source": "batches",
            "batch_id": batch_id,
            "data": self._project(row, BATCH_FIELDS),
        }

    def get_medicine_records(self, medicine_id: str) -> Dict[str, Any]:
        """Retrieve medicine specifications for a given medicine_id."""
        row = self.store.get_medicine(medicine_id)
        if row is None:
            return {"found": False, "medicine_id": medicine_id, "error": "Medicine not found"}
        return {
            "found": True,
            "source": "medicines",
            "medicine_id": medicine_id,
            "data": self._project(row, MEDICINE_FIELDS),
        }

    def get_entity_records(self, entity_id: str) -> Dict[str, Any]:
        """Retrieve entity records for a given entity_id."""
        row = self.store.get_entity(entity_id)
        if row is None:
            return {"found": False, "entity_id": entity_id, "error": "Entity not found"}
        return {
            "found": True,
            "source": "entities",
            "entity_id": entity_id,
            "data": self._project(row, ENTITY_FIELDS),
        }

    def get_transaction_records(self, transaction_id: str) -> Dict[str, Any]:
        """
        Retrieve a specific transaction record by composite transaction_id
        (format: batch_id|event_type|batch_tx_index).
        """
        parts = transaction_id.split("|")
        if len(parts) != 3:
            return {"found": False, "transaction_id": transaction_id, "error": "Invalid transaction_id format (expected batch_id|event_type|batch_tx_index)"}
        batch_id, event_type, batch_tx_idx = parts

        try:
            batch_txs = self.store.transactions.loc[[batch_id]]
        except KeyError:
            return {"found": False, "transaction_id": transaction_id, "error": f"Batch {batch_id} not found"}

        matches = batch_txs[
            (batch_txs["event_type"] == event_type)
            & (batch_txs["batch_tx_index"].astype(str) == batch_tx_idx)
        ]
        if matches.empty:
            return {"found": False, "transaction_id": transaction_id, "error": "Transaction record not found"}

        row = matches.iloc[0]
        return {
            "found": True,
            "source": "transactions",
            "transaction_id": transaction_id,
            "data": self._project(row, TRANSACTION_FIELDS),
        }

    def get_related_transactions(self, batch_id: str) -> Dict[str, Any]:
        """Return all transactions for a given batch_id (capped at MAX_RECORDS)."""
        txs = self.store.get_batch_transactions(batch_id)
        if txs.empty:
            return {"found": False, "batch_id": batch_id, "count": 0, "records": []}

        records = []
        for _, row in txs.head(self.MAX_RECORDS).iterrows():
            records.append(self._project(row, TRANSACTION_FIELDS))

        return {
            "found": True,
            "source": "transactions",
            "batch_id": batch_id,
            "count": len(txs),
            "returned": len(records),
            "records": records,
        }

    def get_batch_timeline(self, batch_id: str) -> Dict[str, Any]:
        """
        Return ordered timeline events for a batch (manufacturing → sale).
        """
        from app.validation.timeline_validator import TimelineBuilder
        batch_row = self.store.get_batch(batch_id)
        txs = self.store.get_batch_transactions(batch_id)

        builder = TimelineBuilder()
        timeline = builder.build_batch_timeline(batch_id, txs, batch_row)

        events_data = []
        for evt in timeline.events:
            events_data.append({
                "event_type": evt.event_type,
                "timestamp": evt.timestamp.isoformat() if evt.timestamp else None,
                "status": evt.status,
                "source_record_id": evt.source_record_id,
                "rfid_scanned": evt.rfid_scanned,
            })

        return {
            "batch_id": batch_id,
            "medicine_id": timeline.medicine_id,
            "manufacturer_id": timeline.manufacturer_id,
            "timeline_status": timeline.timeline_status,
            "total_events": len(events_data),
            "events": events_data,
            "chronological_inconsistencies": timeline.chronological_inconsistencies,
            "missing_events": timeline.missing_events,
            "duplicate_events": timeline.duplicate_events,
        }

    def validate_batch_relationships(self, batch_id: str) -> Dict[str, Any]:
        """Run relational integrity validation for a batch."""
        from app.validation.relational_validator import RelationalValidator
        validator = RelationalValidator(
            batches=self.store.batches,
            entities=self.store.entities,
            medicines=self.store.medicines,
            transactions=self.store.transactions,
        )
        return validator.validate_batch(batch_id, include_license=False)

    def get_serial_registry(self, batch_id: str) -> list[dict[str, Any]]:
        """Return batch records that share the serial by the last recorded event."""
        batch = self.store.get_batch(batch_id)
        transactions = self.store.get_batch_transactions(batch_id)
        if batch is None or transactions.empty:
            return []
        records = serial_registry_records(self.store.batches, batch["serial_number"], transactions["timestamp"].max())
        return [self._project(row, BATCH_FIELDS) for _, row in records.iterrows()]

    def get_anomaly_evidence(self, case: "InvestigationCase") -> List[Dict[str, Any]]:
        """
        Collect all evidence items for a given investigation case.
        Returns allowlisted evidence for the case's record identifiers.
        """
        evidence_items = []

        for batch_id in case.batch_ids:
            # Batch record
            evidence_items.append({
                "source": "batches",
                "record_id": batch_id,
                "data": self.get_batch_records(batch_id),
            })
            # Serial registry
            evidence_items.append({
                "source": "serial_registry",
                "record_id": batch_id,
                "data": self.get_serial_registry(batch_id),
            })
            # Timeline
            evidence_items.append({
                "source": "batch_timeline",
                "record_id": batch_id,
                "data": self.get_batch_timeline(batch_id),
            })
            # Transactions (summarized)
            evidence_items.append({
                "source": "transactions",
                "record_id": batch_id,
                "data": self.get_related_transactions(batch_id),
            })
            # Relational validation
            evidence_items.append({
                "source": "relational_validation",
                "record_id": batch_id,
                "data": self.validate_batch_relationships(batch_id),
            })

        for med_id in case.medicine_ids:
            evidence_items.append({
                "source": "medicines",
                "record_id": med_id,
                "data": self.get_medicine_records(med_id),
            })

        for entity_id in case.entity_ids:
            evidence_items.append({
                "source": "entities",
                "record_id": entity_id,
                "data": self.get_entity_records(entity_id),
            })

        return evidence_items

    def summarize_evidence_for_llm(
        self, case: "InvestigationCase", max_chars: int = 8000
    ) -> str:
        """
        Return a compact, text-formatted evidence summary for the LLM context.
        Caps total character length to avoid context overflow.
        """
        lines = [f"=== CASE: {case.case_id} ===", ""]

        evidence_items = self.get_anomaly_evidence(case)
        for item in evidence_items:
            header = f"--- SOURCE: {item['source']} | RECORD: {item['record_id']} ---"
            lines.append(header)
            try:
                data_str = json.dumps(item["data"], indent=2, default=str)
                # Truncate long data blocks
                if len(data_str) > 1500:
                    data_str = data_str[:1500] + "\n... [truncated for context length]"
                lines.append(data_str)
            except Exception:
                lines.append(str(item["data"])[:500])
            lines.append("")

        full_text = "\n".join(lines)
        if len(full_text) > max_chars:
            full_text = full_text[:max_chars] + "\n... [evidence truncated — context limit reached]"
        return full_text
