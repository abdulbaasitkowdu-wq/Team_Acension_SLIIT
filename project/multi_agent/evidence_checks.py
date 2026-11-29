"""Verify TRACE-X decision criteria against the supplied records."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..contracts import EvidenceRecord, Verdict
from .contracts import Decision


LIFECYCLE = (
    "manufacturing", "quality_test", "packaging", "warehouse_in",
    "shipment", "distributor_receipt", "pharmacy_receipt", "sale",
)

DecisionPolicy = Literal["strict", "sensitive", "shared"]

# Primary benchmark policy is shared between single and multi.
SHARED_STORAGE_EXCURSION_MIN_DEPTH = 6.5
SHARED_QR_FAIL_RATE_MIN = 0.6

# Keep old names/aliases for backward compatibility with older artifacts/tests.
STRICT_STORAGE_EXCURSION_MIN_DEPTH = SHARED_STORAGE_EXCURSION_MIN_DEPTH
STRICT_QR_FAIL_RATE_MIN = SHARED_QR_FAIL_RATE_MIN
SENSITIVE_STORAGE_EXCURSION_MIN_DEPTH = SHARED_STORAGE_EXCURSION_MIN_DEPTH
SENSITIVE_QR_FAIL_RATE_MIN = SHARED_QR_FAIL_RATE_MIN
STORAGE_EXCURSION_MIN_DEPTH = SHARED_STORAGE_EXCURSION_MIN_DEPTH
QR_FAIL_RATE_MIN = SHARED_QR_FAIL_RATE_MIN
REQUIRED_CLEARANCE_VIEWS: tuple[str, ...] = (
    "serial_registry",
    "identity_flags",
    "integrity_flags",
    "verification_flags",
    "sensor_readings",
)


def policy_thresholds(policy: DecisionPolicy) -> tuple[float, float]:
    _ = policy
    return SHARED_STORAGE_EXCURSION_MIN_DEPTH, SHARED_QR_FAIL_RATE_MIN


def required_clearance_views() -> tuple[str, ...]:
    return REQUIRED_CLEARANCE_VIEWS


@dataclass(frozen=True)
class EvidenceChecks:
    complete_timeline: bool
    timeline_ids: tuple[str, ...]
    matching_registration: str | None
    conflicting_registrations: tuple[str, ...]
    duplicate_serial_ids: tuple[str, ...]
    broken_seal_ids: tuple[str, ...]
    storage_excursion_ids: tuple[str, ...]
    qr_failure_ids: tuple[str, ...]
    qr_fail_rate: float | None
    sensor_record_count: int
    inspected_identity_flags: bool
    inspected_integrity_flags: bool
    inspected_verification_flags: bool
    inspected_sensor_readings: bool
    inspection_status_by_view: dict[str, str]
    policy: DecisionPolicy = "strict"
    storage_excursion_min_depth: float = STRICT_STORAGE_EXCURSION_MIN_DEPTH
    qr_fail_rate_min: float = STRICT_QR_FAIL_RATE_MIN

    def model_context(self) -> dict:
        return {
            "decision_policy": self.policy,
            "complete_chronological_legs": self.complete_timeline,
            "matching_registration_id": self.matching_registration,
            "conflicting_registration_ids": self.conflicting_registrations,
            "duplicate_serial_flag_ids": self.duplicate_serial_ids,
            "broken_seal_ids": self.broken_seal_ids,
            "storage_excursion_ids": self.storage_excursion_ids,
            "qr_failure_ids": self.qr_failure_ids,
            "qr_fail_rate": self.qr_fail_rate,
            "storage_excursion_min_depth": self.storage_excursion_min_depth,
            "qr_fail_rate_min": self.qr_fail_rate_min,
            "inspected_identity_flags": self.inspected_identity_flags,
            "inspected_integrity_flags": self.inspected_integrity_flags,
            "inspected_verification_flags": self.inspected_verification_flags,
            "inspected_sensor_readings": self.inspected_sensor_readings,
            "inspection_status_by_view": self.inspection_status_by_view,
            "sensor_record_count": self.sensor_record_count,
        }

    @property
    def clearance_checks_complete(self) -> bool:
        """Clearance requires registry match, full timeline, and inspected optional views."""
        return bool(
            self.complete_timeline
            and self.matching_registration
            and self.inspected_identity_flags
            and self.inspected_integrity_flags
            and self.inspected_verification_flags
            and self.inspected_sensor_readings
            and self.sensor_record_count > 0
        )

    @property
    def supported_fraud_basis(self) -> tuple[str, list[str]] | None:
        """Return the highest-priority supported suspected-fraud basis and evidence ids, if any."""
        if self.conflicting_registrations and self.matching_registration:
            return (
                "serial_registration_conflict",
                [self.matching_registration, *self.conflicting_registrations],
            )
        if self.duplicate_serial_ids:
            return "duplicate_serial_flag", list(self.duplicate_serial_ids)
        return None


def _complete_timeline(legs: dict) -> bool:
    # TRACE-X generates one to four normal legs under a single batch ID.
    if not 1 <= len(legs) <= 4 or set(legs) != set(range(len(legs))):
        return False
    try:
        for leg in range(len(legs)):
            events = legs[leg]
            if set(events) != set(LIFECYCLE):
                return False
            ordered = [datetime.fromisoformat(events[stage]) for stage in LIFECYCLE]
            if ordered != sorted(ordered):
                return False
        return True
    except (TypeError, ValueError):
        return False


def _inspection_status(
    *,
    scope: str,
    available_views: tuple[str, ...] | None,
    retrieved_views: tuple[str, ...] | None,
    failed_views: tuple[str, ...] | None,
    records_found: int,
) -> str:
    available = set(available_views or ())
    retrieved = set(retrieved_views or ())
    failed = set(failed_views or ())
    if scope in failed:
        return "failed"
    if scope not in available:
        return "unavailable"
    if scope not in retrieved:
        return "not_requested"
    return "requested_with_records" if records_found > 0 else "requested_empty"


def inspection_completed(status: str) -> bool:
    return status in {"requested_with_records", "requested_empty"}


def check_evidence(
    batch_id: str,
    evidence: list[EvidenceRecord],
    *,
    policy: DecisionPolicy = "strict",
    available_views: tuple[str, ...] | None = None,
    retrieved_views: tuple[str, ...] | None = None,
    failed_views: tuple[str, ...] | None = None,
) -> EvidenceChecks:
    depth, qr_min = policy_thresholds(policy)
    legs = {}
    timeline_ids = []
    registrations = {}
    duplicate_serial_ids = []
    broken_seal_ids = []
    storage_excursion_ids = []
    qr_records = []
    sensor_records = []
    identity_records = 0
    integrity_records = 0
    verification_records = 0
    sensor_records_count = 0
    duplicate_timeline_stage = False
    serial = None
    storage_min = None
    storage_max = None
    for record in evidence:
        values = record.values
        if record.source == "medicines":
            storage_min = values.get("storage_min")
            storage_max = values.get("storage_max")
        if record.source in {"transactions", "test_engineered"} and record.evidence_id.endswith(":overview"):
            leg = legs.setdefault(values["leg"], {})
            stage = values["event_type"]
            if stage in leg:
                duplicate_timeline_stage = True
                continue
            leg[stage] = values["timestamp"]
            timeline_ids.append(record.evidence_id)
        elif record.source == "batches":
            if record.evidence_id == f"batches:{batch_id}":
                serial = values.get("serial_number")
            elif record.evidence_id.endswith(":serial_registry"):
                registrations[values["batch_id"]] = record
        elif record.evidence_id.endswith(":identity_flags"):
            identity_records += 1
            if values.get("duplicate_serial") is True:
                duplicate_serial_ids.append(record.evidence_id)
        elif record.evidence_id.endswith(":integrity_flags"):
            integrity_records += 1
            if values.get("seal_intact") is False:
                broken_seal_ids.append(record.evidence_id)
        elif record.evidence_id.endswith(":verification_flags"):
            verification_records += 1
            qr_records.append(record)
        elif record.evidence_id.endswith(":sensor_readings"):
            sensor_records_count += 1
            sensor_records.append(record)

    if storage_min is not None and storage_max is not None:
        for record in sensor_records:
            temperature = record.values.get("temperature")
            if temperature is not None and (
                temperature <= storage_min - depth
                or temperature >= storage_max + depth
            ):
                storage_excursion_ids.append(record.evidence_id)

    qr_failure_ids = [
        record.evidence_id for record in qr_records if record.values.get("qr_verified") is False
    ]
    qr_fail_rate = (len(qr_failure_ids) / len(qr_records)) if qr_records else None
    if qr_fail_rate is None or qr_fail_rate < qr_min:
        qr_failure_ids = []

    matches = {
        key: record.evidence_id for key, record in registrations.items()
        if serial is not None and record.values["serial_number"] == serial
    }
    matching = matches.pop(batch_id, None)
    inspection_status = {
        "serial_registry": _inspection_status(
            scope="serial_registry",
            available_views=available_views,
            retrieved_views=retrieved_views,
            failed_views=failed_views,
            records_found=len(registrations),
        ),
        "identity_flags": _inspection_status(
            scope="identity_flags",
            available_views=available_views,
            retrieved_views=retrieved_views,
            failed_views=failed_views,
            records_found=identity_records,
        ),
        "integrity_flags": _inspection_status(
            scope="integrity_flags",
            available_views=available_views,
            retrieved_views=retrieved_views,
            failed_views=failed_views,
            records_found=integrity_records,
        ),
        "verification_flags": _inspection_status(
            scope="verification_flags",
            available_views=available_views,
            retrieved_views=retrieved_views,
            failed_views=failed_views,
            records_found=verification_records,
        ),
        "sensor_readings": _inspection_status(
            scope="sensor_readings",
            available_views=available_views,
            retrieved_views=retrieved_views,
            failed_views=failed_views,
            records_found=sensor_records_count,
        ),
    }
    return EvidenceChecks(
        _complete_timeline(legs) and not duplicate_timeline_stage,
        tuple(timeline_ids),
        matching,
        tuple(matches.values()),
        tuple(duplicate_serial_ids),
        tuple(broken_seal_ids),
        tuple(storage_excursion_ids),
        tuple(qr_failure_ids),
        qr_fail_rate,
        sensor_records_count,
        inspection_completed(inspection_status["identity_flags"]),
        inspection_completed(inspection_status["integrity_flags"]),
        inspection_completed(inspection_status["verification_flags"]),
        inspection_completed(inspection_status["sensor_readings"]),
        inspection_status,
        policy,
        depth,
        qr_min,
    )


def _dedupe_ids(ids: list[str]) -> list[str]:
    return list(dict.fromkeys(ids))


def _deterministic_signal_ids(checks: EvidenceChecks) -> list[str]:
    ids: list[str] = []
    ids.extend([item for item in (checks.matching_registration, *checks.conflicting_registrations) if item])
    ids.extend(checks.duplicate_serial_ids)
    ids.extend(checks.broken_seal_ids)
    ids.extend(checks.storage_excursion_ids)
    ids.extend(checks.qr_failure_ids)
    return _dedupe_ids(ids)


def validate_verdict(decision: Decision, checks: EvidenceChecks) -> tuple[Verdict, str, list[str], str | None]:
    """Return the verdict justified by the actual evidence and its supporting IDs."""
    if decision.verdict == "inconclusive":
        enriched = _dedupe_ids([*decision.evidence_ids, *_deterministic_signal_ids(checks)])
        return decision.verdict, decision.summary, enriched, None

    if checks.conflicting_registrations:
        cited = set(decision.evidence_ids)
        if (
            decision.verdict == "suspected_fraud"
            and decision.evidence_basis == "serial_registration_conflict"
            and checks.matching_registration in cited
            and cited.intersection(checks.conflicting_registrations)
        ):
            return decision.verdict, decision.summary, _dedupe_ids(decision.evidence_ids), "serial_registration_conflict"
        supporting = [item for item in (checks.matching_registration, *checks.conflicting_registrations) if item]
        return "inconclusive", "The serial registry contains conflicting registrations that require review.", _dedupe_ids(supporting), None

    if checks.duplicate_serial_ids:
        cited = set(decision.evidence_ids)
        flagged = cited.intersection(checks.duplicate_serial_ids)
        if (
            decision.verdict == "suspected_fraud"
            and decision.evidence_basis == "duplicate_serial_flag"
            and flagged
        ):
            return decision.verdict, decision.summary, _dedupe_ids(decision.evidence_ids), "duplicate_serial_flag"
        return (
            "inconclusive",
            "Identity flags mark a duplicate serial on this batch. Cite those records with "
            "evidence_basis duplicate_serial_flag. The batch cannot be cleared while that signal is unresolved.",
            _dedupe_ids([*decision.evidence_ids, *checks.duplicate_serial_ids]),
            None,
        )

    if checks.broken_seal_ids and decision.verdict in {"suspected_fraud", "no_fraud_detected"}:
        return (
            "inconclusive",
            "Seal integrity failures require human review. Treat as unresolved integrity risk, not a verified fraud basis.",
            _dedupe_ids([*decision.evidence_ids, *checks.broken_seal_ids]),
            None,
        )

    if checks.storage_excursion_ids and decision.verdict in {"suspected_fraud", "no_fraud_detected"}:
        return (
            "inconclusive",
            "Recorded temperatures exceed the storage band and require quality review, but do not independently establish deliberate fraud.",
            _dedupe_ids([*decision.evidence_ids, *checks.storage_excursion_ids]),
            None,
        )

    if checks.qr_failure_ids and decision.verdict in {"suspected_fraud", "no_fraud_detected"}:
        return (
            "inconclusive",
            "High QR failure rate requires review, but QR outcomes alone do not establish physical authenticity fraud.",
            _dedupe_ids([*decision.evidence_ids, *checks.qr_failure_ids]),
            None,
        )

    if not checks.complete_timeline or not checks.matching_registration:
        return (
            "inconclusive",
            "The reviewed records do not establish both a complete chronological lifecycle and a matching serial registration.",
            _dedupe_ids([*decision.evidence_ids, *_deterministic_signal_ids(checks)]),
            None,
        )

    # Missing inspections are not negative evidence — do not clear the batch.
    if decision.verdict == "no_fraud_detected" and not checks.clearance_checks_complete:
        missing = []
        if not checks.inspected_identity_flags:
            missing.append("identity_flags")
        if not checks.inspected_integrity_flags:
            missing.append("integrity_flags")
        if not checks.inspected_verification_flags:
            missing.append("verification_flags")
        if not checks.inspected_sensor_readings:
            missing.append("sensor_readings")
        return (
            "inconclusive",
            "Required identity, seal, verification, and sensor checks were not completed, so the batch cannot be cleared. "
            f"Missing inspections: {', '.join(missing)}.",
            _dedupe_ids([*decision.evidence_ids, *_deterministic_signal_ids(checks)]),
            None,
        )

    if checks.sensor_record_count == 0:
        return (
            "inconclusive",
            "Sensor readings were inspected but returned no records, so storage conditions cannot be verified for clearance.",
            _dedupe_ids([*decision.evidence_ids, *_deterministic_signal_ids(checks)]),
            None,
        )

    if decision.verdict == "suspected_fraud":
        if not checks.clearance_checks_complete:
            return (
                "inconclusive",
                "The cited records do not establish a verified fraud basis, and required identity/"
                "integrity/verification/sensor checks are incomplete.",
                _dedupe_ids([*decision.evidence_ids, *_deterministic_signal_ids(checks)]),
                None,
            )
        return (
            "no_fraud_detected",
            "The batch has complete chronological TRACE-X legs and a single matching serial registration. "
            "Repeated legs and changing sensor IDs are expected in these records. "
            "The cited records provide no verified fraud contradiction.",
            _dedupe_ids([*checks.timeline_ids, checks.matching_registration]),
            None,
        )
    return decision.verdict, decision.summary, _dedupe_ids(decision.evidence_ids), None


def apply_policy_verdict(
    decision: Decision, checks: EvidenceChecks,
) -> tuple[Verdict, str, list[str], str | None]:
    """Validate a role decision with the shared policy gate."""
    verdict, summary, evidence_ids, validated_basis = validate_verdict(decision, checks)
    fraud_type = None
    if verdict == "suspected_fraud":
        fraud_type = {
            "serial_registration_conflict": "duplicate_batch",
            "duplicate_serial_flag": "duplicate_serial",
        }.get(validated_basis)
    return verdict, summary, evidence_ids, fraud_type
