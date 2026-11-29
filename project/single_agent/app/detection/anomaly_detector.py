"""Screen batches using recorded serials and RFID observations."""

from __future__ import annotations

import logging
from typing import List, Optional

import pandas as pd

from app.config.settings import settings
from app.data_processing.dataset_loader import serial_registry_records
from app.models.case import AnomalyCategory, InvestigationCase, SeverityLevel

logger = logging.getLogger(__name__)


class AnomalyDetector:
    def __init__(self, batches: pd.DataFrame, transactions: pd.DataFrame) -> None:
        self.batches = batches
        self.transactions = transactions
        self._batches_by_id = batches.set_index("batch_id")

    def detect_duplicate_serials(self, limit: Optional[int] = None) -> List[InvestigationCase]:
        """Find a serial recorded for multiple batches by the case's last event."""
        if not {"serial_number", "production_date"} <= set(self.batches):
            return []

        serials = self.batches["serial_number"]
        duplicates = self.batches[serials.notna() & serials.ne("") & serials.duplicated(keep=False)]
        if duplicates.empty:
            return []

        case_ids = duplicates["batch_id"]
        cutoff_by_batch = (
            self.transactions.loc[self.transactions["batch_id"].isin(case_ids)]
            .groupby("batch_id")["timestamp"].max()
        )
        cases = []
        for serial, group in duplicates.groupby("serial_number", sort=False):
            for batch in group.itertuples(index=False):
                registry = serial_registry_records(group, serial, cutoff_by_batch.get(batch.batch_id))
                if len(registry) < 2 or batch.batch_id not in registry["batch_id"].values:
                    continue
                cases.append(InvestigationCase(
                    anomaly_category=AnomalyCategory.DUPLICATE_IDENTIFIER,
                    severity=SeverityLevel.HIGH,
                    description=f"Serial {serial} appears on multiple batch records.",
                    batch_ids=[batch.batch_id],
                    medicine_ids=[batch.medicine_id],
                    entity_ids=[batch.manufacturer_id],
                    detection_rule="serial_registry_conflict",
                    detection_explanation=(
                        f"{len(registry)} batches share the serial by the last event recorded for {batch.batch_id}."
                    ),
                    evidence_references=[f"batches:{batch_id}" for batch_id in registry["batch_id"]],
                ))
                if limit and len(cases) >= limit:
                    return cases
        return cases

    def detect_authentication_failures(self, limit: Optional[int] = None) -> List[InvestigationCase]:
        """Flag batches with repeated records of missing RFID scans."""
        if "rfid_scanned" not in self.transactions:
            return []

        observed = self.transactions[self.transactions["rfid_scanned"].notna()]
        batch_counts = observed.groupby("batch_id", sort=False).size()
        missed = observed[observed["rfid_scanned"].eq(False)]
        cases = []
        for batch_id, records in missed.groupby("batch_id", sort=False):
            total = batch_counts[batch_id]
            if len(records) / total < 0.5 or batch_id not in self._batches_by_id.index:
                continue
            batch = self._batches_by_id.loc[batch_id]
            tx_refs = [
                f"{batch_id}|{event_type}|{index}"
                for event_type, index in zip(records["event_type"].head(10), records["batch_tx_index"].head(10))
            ]
            cases.append(InvestigationCase(
                anomaly_category=AnomalyCategory.AUTHENTICATION_FAILURE,
                severity=SeverityLevel.HIGH,
                description=f"Batch {batch_id} has recorded RFID scan gaps across {len(records)} of {total} events.",
                transaction_ids=tx_refs,
                batch_ids=[batch_id],
                medicine_ids=[batch["medicine_id"]],
                entity_ids=[batch["manufacturer_id"]],
                detection_rule="rfid_scan_gap_rate",
                detection_explanation=f"An RFID scan was recorded as absent for {len(records)} of {total} checked events.",
                evidence_references=[f"transactions:{ref}" for ref in tx_refs],
            ))
            if limit and len(cases) >= limit:
                break
        return cases

    def run_all_detectors(self, limit_per_rule: int = 25) -> List[InvestigationCase]:
        """Queue cases based on observed records."""
        cases = self.detect_duplicate_serials(limit_per_rule) if settings.duplicate_serial_flag else []
        cases.extend(self.detect_authentication_failures(limit_per_rule))
        logger.info("Total anomaly cases detected: %d", len(cases))
        return cases
