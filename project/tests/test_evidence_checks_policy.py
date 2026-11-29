from datetime import datetime, timedelta
import unittest

from project.contracts import EvidenceRecord
from project.multi_agent.contracts import Decision
from project.multi_agent.evidence_checks import (
    LIFECYCLE,
    _complete_timeline,
    apply_policy_verdict,
    check_evidence,
    validate_verdict,
)


def _decision(*, verdict: str, basis: str | None, evidence_ids: list[str]) -> Decision:
    return Decision(
        summary="policy test",
        verdict=verdict,  # type: ignore[arg-type]
        fraud_type="tampering",
        evidence_basis=basis,  # type: ignore[arg-type]
        alternative_explanations=[],
        evidence_ids=evidence_ids,
        requested_evidence=[],
    )


class EvidenceChecksPolicyTests(unittest.TestCase):
    def _base_evidence(self, *, duplicate=False) -> list[EvidenceRecord]:
        start = datetime(2025, 1, 1, 8, 0, 0)
        records: list[EvidenceRecord] = [
            EvidenceRecord(
                evidence_id="batches:BATCH-1",
                source="batches",
                values={"batch_id": "BATCH-1", "serial_number": "SER-1"},
            ),
            EvidenceRecord(
                evidence_id="batches:BATCH-1:serial_registry",
                source="batches",
                values={"batch_id": "BATCH-1", "serial_number": "SER-1"},
            ),
            EvidenceRecord(
                evidence_id="medicines:MED-1",
                source="medicines",
                values={"medicine_id": "MED-1", "storage_min": 2.0, "storage_max": 8.0},
            ),
        ]
        for idx, stage in enumerate(LIFECYCLE):
            ts = (start + timedelta(hours=idx)).isoformat()
            records.append(
                EvidenceRecord(
                    evidence_id=f"transactions:BATCH-1:0:{stage}:overview",
                    source="transactions",
                    values={"batch_id": "BATCH-1", "leg": 0, "event_type": stage, "timestamp": ts},
                )
            )
            records.append(
                EvidenceRecord(
                    evidence_id=f"transactions:BATCH-1:0:{stage}:identity_flags",
                    source="transactions",
                    values={"batch_id": "BATCH-1", "leg": 0, "event_type": stage, "timestamp": ts, "duplicate_serial": duplicate and stage == "manufacturing"},
                )
            )
            records.append(
                EvidenceRecord(
                    evidence_id=f"transactions:BATCH-1:0:{stage}:integrity_flags",
                    source="transactions",
                    values={"batch_id": "BATCH-1", "leg": 0, "event_type": stage, "timestamp": ts, "seal_intact": True},
                )
            )
            records.append(
                EvidenceRecord(
                    evidence_id=f"transactions:BATCH-1:0:{stage}:verification_flags",
                    source="transactions",
                    values={"batch_id": "BATCH-1", "leg": 0, "event_type": stage, "timestamp": ts, "qr_verified": True},
                )
            )
            records.append(
                EvidenceRecord(
                    evidence_id=f"transactions:BATCH-1:0:{stage}:sensor_readings",
                    source="transactions",
                    values={"batch_id": "BATCH-1", "leg": 0, "event_type": stage, "timestamp": ts, "temperature": 5.0},
                )
            )
        return records

    def _checks(self, evidence: list[EvidenceRecord]):
        return check_evidence(
            "BATCH-1",
            evidence,
            available_views=("identity_flags", "integrity_flags", "verification_flags", "sensor_readings", "serial_registry"),
            retrieved_views=("identity_flags", "integrity_flags", "verification_flags", "sensor_readings", "serial_registry"),
        )

    def test_duplicate_serial_correct_basis_keeps_suspected_fraud(self):
        checks = self._checks(self._base_evidence(duplicate=True))
        decision = _decision(
            verdict="suspected_fraud",
            basis="duplicate_serial_flag",
            evidence_ids=["transactions:BATCH-1:0:manufacturing:identity_flags"],
        )
        verdict, _, _, fraud_type = apply_policy_verdict(decision, checks)
        self.assertEqual(verdict, "suspected_fraud")
        self.assertEqual(fraud_type, "duplicate_serial")

    def test_duplicate_serial_wrong_basis_becomes_inconclusive(self):
        checks = self._checks(self._base_evidence(duplicate=True))
        decision = _decision(
            verdict="suspected_fraud",
            basis="serial_registration_conflict",
            evidence_ids=["transactions:BATCH-1:0:manufacturing:identity_flags"],
        )
        verdict, _, evidence_ids, _ = apply_policy_verdict(decision, checks)
        self.assertEqual(verdict, "inconclusive")
        self.assertIn("transactions:BATCH-1:0:manufacturing:identity_flags", evidence_ids)

    def test_duplicate_serial_no_fraud_becomes_inconclusive(self):
        checks = self._checks(self._base_evidence(duplicate=True))
        decision = _decision(verdict="no_fraud_detected", basis=None, evidence_ids=[])
        verdict, _, evidence_ids, _ = apply_policy_verdict(decision, checks)
        self.assertEqual(verdict, "inconclusive")
        self.assertIn("transactions:BATCH-1:0:manufacturing:identity_flags", evidence_ids)

    def test_inconclusive_is_enriched_with_detected_ids(self):
        checks = self._checks(self._base_evidence(duplicate=True))
        decision = _decision(verdict="inconclusive", basis=None, evidence_ids=["custom:id"])
        _, _, evidence_ids, _ = validate_verdict(decision, checks)
        self.assertIn("custom:id", evidence_ids)
        self.assertIn("transactions:BATCH-1:0:manufacturing:identity_flags", evidence_ids)

    def test_canonical_fraud_type_ignores_model_fraud_type(self):
        checks = self._checks(self._base_evidence(duplicate=True))
        decision = _decision(
            verdict="suspected_fraud",
            basis="duplicate_serial_flag",
            evidence_ids=["transactions:BATCH-1:0:manufacturing:identity_flags"],
        )
        verdict, _, _, fraud_type = apply_policy_verdict(decision, checks)
        self.assertEqual(verdict, "suspected_fraud")
        self.assertEqual(fraud_type, "duplicate_serial")

    def test_complete_timeline_valid_sequential_legs(self):
        start = datetime(2025, 1, 1, 8, 0, 0)
        legs = {
            0: {stage: (start + timedelta(hours=i)).isoformat() for i, stage in enumerate(LIFECYCLE)},
            1: {stage: (start + timedelta(hours=i + 24)).isoformat() for i, stage in enumerate(LIFECYCLE)},
        }
        self.assertTrue(_complete_timeline(legs))

    def test_complete_timeline_valid_overlapping_legs(self):
        start = datetime(2025, 1, 1, 8, 0, 0)
        legs = {
            0: {stage: (start + timedelta(hours=i)).isoformat() for i, stage in enumerate(LIFECYCLE)},
            1: {stage: (start + timedelta(hours=i + 2)).isoformat() for i, stage in enumerate(LIFECYCLE)},
        }
        self.assertTrue(_complete_timeline(legs))

    def test_complete_timeline_rejects_out_of_order_within_leg(self):
        start = datetime(2025, 1, 1, 8, 0, 0)
        leg = {stage: (start + timedelta(hours=i)).isoformat() for i, stage in enumerate(LIFECYCLE)}
        leg["sale"], leg["shipment"] = leg["shipment"], leg["sale"]
        self.assertFalse(_complete_timeline({0: leg}))

    def test_complete_timeline_rejects_missing_stage(self):
        start = datetime(2025, 1, 1, 8, 0, 0)
        leg = {stage: (start + timedelta(hours=i)).isoformat() for i, stage in enumerate(LIFECYCLE[:-1])}
        self.assertFalse(_complete_timeline({0: leg}))

    def test_complete_timeline_rejects_invalid_leg_identifiers(self):
        start = datetime(2025, 1, 1, 8, 0, 0)
        leg = {stage: (start + timedelta(hours=i)).isoformat() for i, stage in enumerate(LIFECYCLE)}
        self.assertFalse(_complete_timeline({1: leg}))

    def test_check_evidence_rejects_duplicate_lifecycle_stage(self):
        evidence = self._base_evidence(duplicate=False)
        evidence.append(
            EvidenceRecord(
                evidence_id="transactions:BATCH-1:0:manufacturing:repeat:overview",
                source="transactions",
                values={
                    "batch_id": "BATCH-1",
                    "leg": 0,
                    "event_type": "manufacturing",
                    "timestamp": datetime(2025, 1, 2, 8, 0, 0).isoformat(),
                },
            )
        )
        checks = self._checks(evidence)
        self.assertFalse(checks.complete_timeline)


if __name__ == "__main__":
    unittest.main()

