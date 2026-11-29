"""
PHANTOM Tests — Anomaly Detection
Tests all deterministic anomaly detectors.
"""
from __future__ import annotations

import pytest
import pandas as pd
from datetime import datetime, timezone


@pytest.fixture(scope="session")
def data_dir():
    from pathlib import Path
    base = Path(__file__).parent.parent.parent / "Data"
    if not base.exists():
        pytest.skip(f"Data directory not found: {base}")
    return str(base)


@pytest.fixture(scope="session")
def loaded_store(data_dir):
    from app.data_processing.dataset_loader import DatasetStore
    store = DatasetStore()
    store.load(data_dir)
    return store


@pytest.fixture(scope="session")
def detector(loaded_store):
    from app.detection.anomaly_detector import AnomalyDetector
    return AnomalyDetector(
        batches=loaded_store.batches,
        transactions=loaded_store.transactions,
    )


def test_duplicate_serial_detector_runs(detector):
    cases = detector.detect_duplicate_serials()
    assert isinstance(cases, list)


def test_duplicate_serial_cases_have_correct_category(detector):
    from app.models.case import AnomalyCategory
    cases = detector.detect_duplicate_serials()
    for case in cases[:5]:
        assert case.anomaly_category == AnomalyCategory.DUPLICATE_IDENTIFIER


def test_screening_ignores_label_and_simulator_flags():
    from app.detection.anomaly_detector import AnomalyDetector

    batches = pd.DataFrame([
        {"batch_id": "FLAGS", "medicine_id": "MED", "manufacturer_id": "MFR"},
        {"batch_id": "SCANS", "medicine_id": "MED", "manufacturer_id": "MFR"},
    ])
    event = {"event_type": "shipment", "batch_tx_index": 1}
    transactions = pd.DataFrame([
        {**event, "batch_id": "FLAGS", "rfid_scanned": True, "is_fraud_detected": True,
         "is_fraud_ground_truth": True, "fraud_type": "hidden_label", "is_masked": True,
         "duplicate_serial": True, "rolling_excursion_rate": 1.0,
         "qr_verified": False, "seal_intact": False},
        {**event, "batch_id": "SCANS", "rfid_scanned": False},
    ])
    cases = AnomalyDetector(batches, transactions).run_all_detectors()
    assert [case.batch_ids for case in cases] == [["SCANS"]]
    assert cases[0].detection_rule == "rfid_scan_gap_rate"


def test_duplicate_serial_uses_registry_as_of_last_event():
    from app.detection.anomaly_detector import AnomalyDetector

    batches = pd.DataFrame([
        {"batch_id": batch_id, "production_date": date, "serial_number": serial,
         "medicine_id": "MED", "manufacturer_id": "MFR"}
        for batch_id, date, serial in [
            ("CURRENT", "2025-01-01", "S1"), ("OTHER", "2025-01-02", "S1"),
            ("FUTURE", "2025-01-04", "S1"), ("DISTINCT", "2025-01-01", "S2"),
        ]
    ])
    transactions = pd.DataFrame([
        {"batch_id": "CURRENT", "timestamp": pd.Timestamp("2025-01-03"), "duplicate_serial": False},
        {"batch_id": "DISTINCT", "timestamp": pd.Timestamp("2025-01-03"), "duplicate_serial": True},
    ])
    cases = AnomalyDetector(batches, transactions).detect_duplicate_serials()
    assert [case.batch_ids for case in cases] == [["CURRENT"]]
    assert cases[0].evidence_references == ["batches:CURRENT", "batches:OTHER"]


def test_all_cases_have_required_fields(detector):
    cases = detector.run_all_detectors(limit_per_rule=5)
    for case in cases:
        assert case.case_id is not None
        assert case.anomaly_category is not None
        assert case.severity is not None
        assert case.detection_rule is not None
        assert len(case.batch_ids) > 0 or len(case.transaction_ids) > 0


def test_screened_cases_do_not_carry_ground_truth(detector):
    cases = detector.run_all_detectors(limit_per_rule=10)
    assert cases
    for case in cases:
        assert case.ground_truth_label is None
        assert case.ground_truth_fraud_type is None


def test_case_prioritization_filters_severity():
    """Case prioritization must respect min_severity filter."""
    from app.detection.case_creator import prioritize_cases
    from app.models.case import AnomalyCategory, InvestigationCase, SeverityLevel

    cases = [
        InvestigationCase(
            anomaly_category=AnomalyCategory.DUPLICATE_IDENTIFIER,
            severity=SeverityLevel.LOW,
            description="Low severity case",
            batch_ids=["BATCH_LOW"],
            detection_rule="test",
            detection_explanation="test",
        ),
        InvestigationCase(
            anomaly_category=AnomalyCategory.COUNTERFEIT_INDICATOR,
            severity=SeverityLevel.HIGH,
            description="High severity case",
            batch_ids=["BATCH_HIGH"],
            detection_rule="test",
            detection_explanation="test",
        ),
    ]

    result = prioritize_cases(cases, max_cases=50, min_severity=SeverityLevel.MEDIUM)
    assert all(c.severity != SeverityLevel.LOW for c in result)
    assert len(result) == 1  # only high severity


def test_legitimate_batch_not_always_flagged(loaded_store):
    """
    At least some batches should NOT be flagged by all detectors.
    The system must not flag everything as suspicious.
    """
    from app.detection.anomaly_detector import AnomalyDetector

    # Take legit batches (ground truth = False)
    legit_batch_ids = set(
        loaded_store.fraud_events[
            loaded_store.fraud_events["is_fraud_ground_truth"] == False
        ]["batch_id"].head(100)
    )

    det = AnomalyDetector(
        batches=loaded_store.batches[loaded_store.batches["batch_id"].isin(legit_batch_ids)],
        transactions=loaded_store.transactions[
            loaded_store.transactions["batch_id"].isin(legit_batch_ids)
        ],
    )
    cases = det.detect_duplicate_serials()
    # Not all legit batches should have duplicate serials
    flagged_batches = {bid for c in cases for bid in c.batch_ids}
    unflagged = legit_batch_ids - flagged_batches
    assert len(unflagged) > 0, "All legitimate batches were flagged — false positive rate too high"
